"""画像リクエスト予算ガード（日次 / 月次の 2 層）。

単位は Street View Static API の**画像リクエスト 1 枚**。
metadata probe は無料なので計数しない（呼び出し側が record を呼ばない）。

ローカルの計数は軟制限。真のハードストップは Google Console の quota。
上限はコードに持たず、config から引数で受け取る。
"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

try:  # ローカル CLI と UI の同時実行で台帳を壊さない（Windows では無効）
    import fcntl
except ImportError:  # pragma: no cover - macOS/Linux 前提
    fcntl = None  # type: ignore[assignment]

from streetview_route.domain.errors import BudgetExceeded, StorageError

STATE_VERSION = 1
DEFAULT_KINDS: tuple[str, ...] = ("image",)


@dataclass
class _KindState:
    day_used: int = 0
    month_used: int = 0


@dataclass
class _State:
    day_key: str = ""
    month_key: str = ""
    kinds: dict[str, _KindState] = field(default_factory=dict)


class BudgetGuard:
    """JSON 状態ファイルに日次・月次の使用枚数を永続化する。

    `check_and_raise()` は API を叩く直前に、`record()` は成功後に呼ぶ。
    kind は "image" のみ既定で許可する。probe を数えたくなったら kinds に足すが、
    現行契約では probe は無料なので数えない。
    """

    def __init__(
        self,
        state_path: str | Path,
        *,
        daily_limit: int,
        monthly_limit: int,
        kinds: Iterable[str] = DEFAULT_KINDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if daily_limit < 0 or monthly_limit < 0:
            raise ValueError("上限は 0 以上で渡す")
        self.state_path = Path(state_path)
        self.daily_limit = daily_limit
        self.monthly_limit = monthly_limit
        self.kinds = tuple(kinds)
        if not self.kinds:
            raise ValueError("kinds が空")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._state = _State()
        # 生成時も排他で読み直す（日跨ぎの roll と save が他プロセスの加算を
        # 上書きしないように）。
        with self._exclusive():
            pass

    # ---------------------------------------------------------------- 公開 API

    def check_and_raise(self, kind: str = "image", n: int = 1) -> None:
        """上限超過なら `BudgetExceeded`。超過しなければ何もしない。"""
        self._validate_kind(kind)
        if n < 1:
            raise ValueError("n は 1 以上")
        with self._exclusive():
            st = self._state.kinds.setdefault(kind, _KindState())
            if st.day_used + n > self.daily_limit:
                raise BudgetExceeded(
                    f"日次上限を超える: kind={kind} used={st.day_used} limit={self.daily_limit}",
                    kind=kind,
                    used=st.day_used,
                    limit=self.daily_limit,
                    window="day",
                )
            if st.month_used + n > self.monthly_limit:
                raise BudgetExceeded(
                    f"月次上限を超える: kind={kind} used={st.month_used} limit={self.monthly_limit}",
                    kind=kind,
                    used=st.month_used,
                    limit=self.monthly_limit,
                    window="month",
                )

    def record(self, kind: str = "image", n: int = 1) -> None:
        """成功した実使用を加算して永続化する。上限チェックはしない。"""
        self._validate_kind(kind)
        if n < 1:
            raise ValueError("n は 1 以上")
        with self._exclusive():
            st = self._state.kinds.setdefault(kind, _KindState())
            st.day_used += n
            st.month_used += n
            self._save_locked()

    def record_with_limit(self, kind: str = "image", n: int = 1) -> None:
        """上限を確かめながら加算する（check と record の間の競合を閉じる）。

        取得前の `check_and_raise` は早く失敗するための予備判定。実際の加算は
        ここで行い、他プロセス／他スレッドが先に使い切っていれば
        `BudgetExceeded` を上げる。保存側は例外時に画像を消す。
        """
        self._validate_kind(kind)
        if n < 1:
            raise ValueError("n は 1 以上")
        with self._exclusive():
            st = self._state.kinds.setdefault(kind, _KindState())
            if st.day_used + n > self.daily_limit:
                raise BudgetExceeded(
                    f"日次上限を超える: kind={kind} used={st.day_used} limit={self.daily_limit}",
                    kind=kind,
                    used=st.day_used,
                    limit=self.daily_limit,
                    window="day",
                )
            if st.month_used + n > self.monthly_limit:
                raise BudgetExceeded(
                    f"月次上限を超える: kind={kind} used={st.month_used} limit={self.monthly_limit}",
                    kind=kind,
                    used=st.month_used,
                    limit=self.monthly_limit,
                    window="month",
                )
            st.day_used += n
            st.month_used += n
            self._save_locked()

    def used(self, kind: str = "image") -> tuple[int, int]:
        """(month_used, day_used)。"""
        self._validate_kind(kind)
        with self._exclusive():
            st = self._state.kinds.get(kind, _KindState())
            return st.month_used, st.day_used

    def remaining(self, kind: str = "image") -> tuple[int, int]:
        """(month_remaining, day_remaining)。0 で下限を切る。"""
        month_used, day_used = self.used(kind)
        return (
            max(self.monthly_limit - month_used, 0),
            max(self.daily_limit - day_used, 0),
        )

    # ---------------------------------------------------------------- 永続化

    def _load(self) -> _State:
        if not self.state_path.exists():
            return _State()
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except OSError as e:
            raise StorageError(f"予算状態を読めない: {self.state_path}: {e}") from e
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise StorageError(f"予算状態が壊れている: {self.state_path}: {e}") from e
        if not isinstance(data, dict):
            raise StorageError(f"予算状態の形式が不正: {self.state_path}")
        if data.get("version") != STATE_VERSION:
            raise StorageError(
                f"予算状態の version が不一致: {data.get('version')!r} != {STATE_VERSION}"
            )
        kinds_raw = data.get("kinds", {})
        if not isinstance(kinds_raw, dict):
            raise StorageError(f"予算状態 kinds の形式が不正: {self.state_path}")
        kinds: dict[str, _KindState] = {}
        for name, value in kinds_raw.items():
            if not isinstance(value, dict):
                raise StorageError(f"予算状態 {name} の形式が不正")
            try:
                kinds[name] = _KindState(
                    day_used=int(value.get("day_used", 0)),
                    month_used=int(value.get("month_used", 0)),
                )
            except (TypeError, ValueError) as e:
                raise StorageError(f"予算状態 {name} の数値が不正: {e}") from e
        return _State(
            day_key=str(data.get("day_key", "")),
            month_key=str(data.get("month_key", "")),
            kinds=kinds,
        )

    def _save_locked(self) -> None:
        payload = {
            "version": STATE_VERSION,
            "day_key": self._state.day_key,
            "month_key": self._state.month_key,
            "kinds": {
                name: {"day_used": s.day_used, "month_used": s.month_used}
                for name, s in self._state.kinds.items()
            },
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except OSError as e:
            raise StorageError(f"予算状態を書けない: {self.state_path}: {e}") from e

    # ---------------------------------------------------------------- 期間跨ぎ

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock は tz-aware な datetime を返すこと")
        return now.astimezone(timezone.utc)

    def _roll_locked(self) -> None:
        now = self._now()
        day_key = now.strftime("%Y-%m-%d")
        month_key = now.strftime("%Y-%m")
        changed = False
        if self._state.month_key != month_key:
            # 月が変われば月次を落とす。日次は下の判定で独立に扱う
            for st in self._state.kinds.values():
                st.month_used = 0
            self._state.month_key = month_key
            changed = True
        if self._state.day_key != day_key:
            for st in self._state.kinds.values():
                st.day_used = 0
            self._state.day_key = day_key
            changed = True
        if changed:
            self._save_locked()

    # ---------------------------------------------------------------- 内部

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """スレッド／プロセス排他で、ディスクから読み直してから排他区間に入る。

        2 プロセス（CLI と UI）が同時に check しても、古いメモリ状態で通過しない。
        """
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"予算状態のディレクトリを作れない: {exc}") from exc
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        with self._lock:
            handle = None
            try:
                if fcntl is not None:
                    handle = lock_path.open("a+")
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                self._state = self._load()
                self._roll_locked()
                yield
            finally:
                if handle is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    handle.close()

    def _validate_kind(self, kind: str) -> None:
        if kind not in self.kinds:
            raise ValueError(f"未定義の kind: {kind!r}（許可: {self.kinds}）")
