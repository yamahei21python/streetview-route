#!/usr/bin/env bash
# Pages Functions / viewer の pure JS テスト（node --test）。ネットワーク不要。
set -euo pipefail
cd "$(dirname "$0")/.."

command -v node >/dev/null 2>&1 || { echo "エラー: node が必要" >&2; exit 1; }
node --test "$PWD"/viewer/tests/*.test.mjs
