"""パス解決の共有。CLI ごとに台帳・cache の解釈がずれるのを防ぐ。"""
from __future__ import annotations

from pathlib import Path

from streetview_route.infra.env import read_env
from streetview_route.settings import Settings


def repo_path(raw: str | Path) -> Path:
    """相対パスはリポジトリルート基準。絶対パスはそのまま。"""
    path = Path(raw)
    if path.is_absolute():
        return path
    return Settings.load().root / path


def budget_state_path(raw: str | Path) -> Path:
    """予算の台帳は 1 つ。`SVR_BUDGET_STATE` があれば最優先。

    run ディレクトリ（timestamp 付き）基準にすると台帳が増え、
    日/月の上限が毎回 0 から始まる（黙って課金が通る）。
    """
    override = read_env("SVR_BUDGET_STATE")
    if override is not None and str(override).strip():
        return Path(override)
    return repo_path(raw)


def cache_root(cfg: dict, out_dir: str | Path | None) -> Path:
    """cache の保存先。out_dir が指定されたらその下（テスト・run 単位）。"""
    section = cfg.get("cache")
    if not isinstance(section, dict) or "backend_local" not in section:
        from streetview_route.domain.errors import ConfigError

        raise ConfigError("config.yaml に cache.backend_local が無い")
    raw = section["backend_local"]
    if not isinstance(raw, str) or not raw.strip():
        from streetview_route.domain.errors import ConfigError

        raise ConfigError(f"config.yaml の cache.backend_local が文字列でない: {raw!r}")
    if out_dir is None:
        return repo_path(raw)
    return Path(out_dir) / ".cache"
