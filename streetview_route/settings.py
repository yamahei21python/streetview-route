"""実行環境の解決を 1 箇所に集める。

これまで `REPO_ROOT = Path(__file__).parent.parent` がスクリプトごとに散り、
`config.yaml` / `out/` / `budget_state.json` を暗黙に読んでいた。ここでは

- リポジトリルートの探索（pyproject.toml / .git を上へ辿る）
- 設定ファイル・出力先・予算台帳の既定値
- 環境変数による上書き（`SVR_CONFIG` / `SVR_OUT` / `SVR_BUDGET_STATE`）

だけを行う。値の検証は `streetview_route.config` の責務のまま。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from streetview_route.domain.errors import ConfigError

ENV_CONFIG = "SVR_CONFIG"
ENV_OUT = "SVR_OUT"
ENV_BUDGET_STATE = "SVR_BUDGET_STATE"

_MARKERS = ("pyproject.toml", ".git")


def find_project_root(start: Path | None = None) -> Path:
    """上へ辿ってリポジトリルートを探す。見つからなければカレント。"""
    current = (start or Path(__file__)).resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if any((candidate / marker).exists() for marker in _MARKERS):
            return candidate
    return Path.cwd()


def _resolve(raw: str | None, default: Path, *, root: Path) -> Path:
    if raw is None or not str(raw).strip():
        return default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else root / path


@dataclass(frozen=True)
class Settings:
    """1 プロセス分の実行設定。I/O を持たない値オブジェクト。"""

    root: Path
    config_path: Path
    out_root: Path
    budget_state: Path
    env: str = "local"

    @classmethod
    def load(
        cls,
        *,
        root: Path | None = None,
        config_path: str | Path | None = None,
        out_root: str | Path | None = None,
    ) -> "Settings":
        base = Path(root).resolve() if root is not None else find_project_root()
        resolved_config = (
            Path(config_path).expanduser()
            if config_path
            else _resolve(os.environ.get(ENV_CONFIG), base / "config.yaml", root=base)
        )
        resolved_out = (
            Path(out_root).expanduser()
            if out_root
            else _resolve(os.environ.get(ENV_OUT), base / "out", root=base)
        )
        budget_state = _resolve(
            os.environ.get(ENV_BUDGET_STATE), base / "budget_state.json", root=base
        )
        env = (os.environ.get("SVR_ENV") or "local").strip() or "local"
        return cls(
            root=base,
            config_path=resolved_config,
            out_root=resolved_out,
            budget_state=budget_state,
            env=env,
        )

    # ---------------------------------------------------------------- 派生

    def ci_dir(self) -> Path:
        return self.out_root / "ci"

    def bench_dir(self) -> Path:
        return self.out_root / "bench"

    def cache_dir(self) -> Path:
        return self.out_root / ".cache"

    def load_config(self) -> dict[str, Any]:
        """config.yaml を読み、mapping であることだけ確かめる。

        yaml は遅延 import。settings を import するだけのジョブ（GHA merge）には
        PyYAML を要求しない。
        """
        import yaml

        try:
            text = self.config_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"config.yaml を読めない: {self.config_path}") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(f"config.yaml の YAML が不正: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("config.yaml の最上位が mapping でない")
        return data


def default_settings() -> Settings:
    return Settings.load()
