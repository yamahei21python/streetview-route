"""R2 uploader（wrangler CLI 経由）のテスト。実通信・wrangler 起動なし。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from streetview_route.domain.errors import ConfigError, StorageError
from streetview_route.infra.r2 import R2Settings, R2Uploader, r2_from_config

CFG = {
    "storage": {
        "backend": "r2",
        "r2": {
            "bucket": "svr-route",
            "public_base": "https://pub-example.r2.dev/",
        },
    }
}


def _settings() -> R2Settings:
    return r2_from_config(CFG)


def test_r2_from_config_reads_bucket_and_base() -> None:
    settings = _settings()
    assert settings.bucket == "svr-route"
    assert settings.public_base == "https://pub-example.r2.dev"


@pytest.mark.parametrize(
    "cfg",
    [
        {},
        {"storage": {}},
        {"storage": {"r2": {"public_base": "https://x"}}},
        {"storage": {"r2": {"bucket": "b"}}},
        {"storage": {"r2": {"bucket": "", "public_base": "https://x"}}},
        {"storage": {"r2": {"bucket": "b", "public_base": "http://x"}}},
    ],
)
def test_r2_from_config_rejects_missing_or_invalid(cfg: dict) -> None:
    with pytest.raises(ConfigError):
        r2_from_config(cfg)


def test_key_and_url() -> None:
    uploader = R2Uploader(_settings(), runner=lambda cmd: None)  # type: ignore[arg-type]
    assert uploader.key("a/b", "images/0000.jpg") == "runs/a/b/images/0000.jpg"
    assert (
        uploader.url("runs/a/b/images/0000.jpg")
        == "https://pub-example.r2.dev/runs/a/b/images/0000.jpg"
    )
    with pytest.raises(ConfigError):
        uploader.key("../escape", "x.jpg")
    for bad in ("../x.jpg", "images/../../x.jpg", ""):
        with pytest.raises(ConfigError):
            uploader.key("a/b", bad)


def test_put_builds_wrangler_command(tmp_path: Path) -> None:
    path = tmp_path / "0000.jpg"
    path.write_bytes(b"jpeg")
    calls: list[list[str]] = []

    def runner(cmd: list[str]) -> subprocess.CompletedProcess:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    uploader = R2Uploader(_settings(), runner=runner, wrangler="/usr/bin/wrangler")
    url = uploader.put("runs/a/images/0000.jpg", path, "image/jpeg")

    assert url == "https://pub-example.r2.dev/runs/a/images/0000.jpg"
    cmd = calls[0]
    assert cmd[0] == "/usr/bin/wrangler"
    assert cmd[1:4] == ["r2", "object", "put"]
    assert cmd[4] == "svr-route/runs/a/images/0000.jpg"
    assert f"--file={path}" in cmd
    assert "--content-type=image/jpeg" in cmd
    assert "--remote" in cmd


def test_put_failure_includes_stderr_tail(tmp_path: Path) -> None:
    path = tmp_path / "0000.jpg"
    path.write_bytes(b"jpeg")

    def runner(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(cmd, 1, "", "boom: " + "x" * 1000)

    uploader = R2Uploader(_settings(), runner=runner)
    with pytest.raises(StorageError) as excinfo:
        uploader.put("runs/a/0000.jpg", path, "image/jpeg")
    message = str(excinfo.value)
    assert "exit=1" in message
    assert "boom" in message
    assert len(message) < 1200  # stderr は末尾だけ


def test_put_missing_file_raises(tmp_path: Path) -> None:
    uploader = R2Uploader(_settings(), runner=lambda cmd: None)  # type: ignore[arg-type]
    with pytest.raises(StorageError):
        uploader.put("runs/a/x.jpg", tmp_path / "nope.jpg", "image/jpeg")
