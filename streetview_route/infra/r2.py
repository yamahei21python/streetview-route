"""Cloudflare R2 への upload（`wrangler` CLI 経由）。

S3 SigV4 を自前実装せず、導入済みの `wrangler` を subprocess で呼ぶ。
画像 1 枚 = 1 PUT なので、Pages の「サイト全体を再デプロイ」より追記に向く。

- bucket は public（r2.dev）。URL は `<public_base>/<key>`。
- key は `runs/<run>/<相対パス>`。run 名は out からの相対（衝突回避）。
- 失敗は `StorageError`。stderr の末尾だけ残す（secret は含まれない）。
"""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from streetview_route.domain.errors import ConfigError, StorageError

DEFAULT_WRANGLER = "wrangler"
DEFAULT_TIMEOUT_S = 180.0
STDERR_TAIL = 600

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class R2Settings:
    bucket: str
    public_base: str

    def __post_init__(self) -> None:
        if not self.bucket.strip():
            raise ConfigError("storage.r2.bucket が空")
        if not self.public_base.startswith("https://"):
            raise ConfigError(
                f"storage.r2.public_base は https:// で始まる必要がある: "
                f"{self.public_base!r}"
            )


def r2_from_config(cfg: dict) -> R2Settings:
    """config.yaml の storage.r2 を読む。無ければ ConfigError（暗黙の既定値なし）。"""
    storage = cfg.get("storage")
    if not isinstance(storage, dict):
        raise ConfigError("config.yaml に storage 節が無い（R2 を使うなら storage.r2）")
    section = storage.get("r2")
    if not isinstance(section, dict):
        raise ConfigError("config.yaml に storage.r2 が無い")
    bucket = section.get("bucket")
    public_base = section.get("public_base")
    if not isinstance(bucket, str) or not bucket.strip():
        raise ConfigError(f"storage.r2.bucket が文字列でない: {bucket!r}")
    if not isinstance(public_base, str) or not public_base.strip():
        raise ConfigError(
            f"storage.r2.public_base が文字列でない: {public_base!r}"
        )
    return R2Settings(bucket=bucket.strip(), public_base=public_base.strip().rstrip("/"))


def _default_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd), capture_output=True, text=True, timeout=timeout, check=False
    )


class R2Uploader:
    def __init__(
        self,
        settings: R2Settings,
        *,
        wrangler: str = DEFAULT_WRANGLER,
        runner: Runner | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.settings = settings
        self.wrangler = wrangler
        self._runner = runner
        self._timeout = float(timeout)
        if runner is None and shutil.which(wrangler) is None:
            raise ConfigError(
                f"`{wrangler}` が見つからない。Cloudflare R2 には wrangler が要る"
            )

    def url(self, key: str) -> str:
        return f"{self.settings.public_base}/{key.lstrip('/')}"

    def key(self, run: str, relative: str) -> str:
        run = run.strip("/")
        if not run or ".." in run.split("/"):
            raise ConfigError(f"run 名が不正: {run!r}")
        cleaned = relative.strip("/")
        if not cleaned or ".." in cleaned.split("/"):
            raise ConfigError(f"相対パスが不正: {relative!r}")
        return f"runs/{run}/{cleaned}"

    def put(self, key: str, path: Path, content_type: str) -> str:
        if not path.is_file():
            raise StorageError(f"upload するファイルが無い: {path}")
        target = f"{self.settings.bucket}/{key.lstrip('/')}"
        cmd = [
            self.wrangler,
            "r2",
            "object",
            "put",
            target,
            f"--file={path}",
            f"--content-type={content_type}",
            "--remote",
        ]
        try:
            if self._runner is not None:
                completed = self._runner(cmd)
            else:
                completed = _default_runner(cmd, self._timeout)
        except subprocess.TimeoutExpired as exc:
            raise StorageError(f"wrangler がタイムアウトした: {key}: {exc}") from exc
        except OSError as exc:
            raise StorageError(f"wrangler を起動できない: {exc}") from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            if len(detail) > STDERR_TAIL:
                # 先頭に原因、末尾にスタックの最後が来ることが多いので両方残す。
                detail = detail[:200] + " … " + detail[-(STDERR_TAIL - 205) :]
            raise StorageError(
                f"R2 への upload が失敗した: {key}: exit={completed.returncode}: {detail}"
            )
        return self.url(key)
