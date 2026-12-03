#!/usr/bin/env bash
# Python 3.12 で単一環境を作り pytest を実行
set -euo pipefail
cd "$(dirname "$0")/.."

UV=${UV:-uv}
PY=3.12

if command -v "$UV" >/dev/null 2>&1; then
  [ -d ".venv" ] || "$UV" venv --python "$PY" .venv
  "$UV" pip install --python .venv/bin/python -q pytest httpx pyyaml
else
  command -v python3.12 >/dev/null 2>&1 || { echo "エラー: Python 3.12 必須" >&2; exit 1; }
  [ -d ".venv" ] || python3.12 -m venv .venv
  .venv/bin/python -m pip install -q pytest httpx pyyaml
fi

export PYTHONPATH="$PWD"
.venv/bin/python -m pytest -q "$@"
