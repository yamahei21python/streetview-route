"""CLI の入口。`python -m streetview_route <command>` / `streetview-route <command>`。

各コマンドの実体は `streetview_route.apps.cli.<name>`。ここは引数の振り分けだけ。
GHA はこの入口だけを呼ぶ（scripts/*.py は互換ラッパ）。
"""
from __future__ import annotations

import sys

USAGE = """usage: streetview-route <command> [options]

commands:
  plan      ルート取得 + probe + 見積（plan.json を書く）
  fetch     plan.json から画像を取得
  samples   GHA plan job（route と撮像点だけ）
  shard     GHA shard job（担当点の probe と画像取得）
  merge     GHA merge job（fragment を manifest に統合）
  bench-method    heading 方式の比較（開発用）
  bench-heading   Gemini heading の単体検証（開発用）
  bench-compare   heading の版間差（読み取り専用）
  road-cv         取得済み画像から道路幅・頭上障害物を推定
  road-calib      公表幅員（国土数値情報 N13）と突き合わせる
  road-verdict    車両寸法を当てて通行可否を出す
  road-audit-run  GHA: 既存runの道幅を後追い計算してR2へ
  verify-apis     GCP API の診断
"""


def _load(command: str):
    from importlib import import_module

    modules = {
        "plan": "streetview_route.apps.cli.plan",
        "fetch": "streetview_route.apps.cli.fetch",
        "samples": "streetview_route.apps.cli.samples",
        "shard": "streetview_route.apps.cli.shard",
        "merge": "streetview_route.apps.cli.merge",
        "bench-method": "streetview_route.apps.cli.bench.method",
        "bench-heading": "streetview_route.apps.cli.bench.heading",
        "bench-compare": "streetview_route.apps.cli.bench.compare",
        "road-cv": "streetview_route.apps.cli.road_cv",
        "road-calib": "streetview_route.apps.cli.road_calib",
        "road-verdict": "streetview_route.apps.cli.road_verdict",
        "road-audit-run": "streetview_route.apps.cli.road_audit_run",
        "verify-apis": "streetview_route.apps.cli.bench.verify_apis",
    }
    if command not in modules:
        raise SystemExit(USAGE)
    return import_module(modules[command])


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE, file=sys.stdout if args else sys.stderr)
        return 0 if args else 2
    command, rest = args[0], args[1:]
    module = _load(command)
    main_fn = getattr(module, "main")
    try:
        result = main_fn(rest)
    except TypeError:
        # env 駆動のジョブ（samples/shard/merge）は引数を取らない。
        if rest:
            raise
        result = main_fn()
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
