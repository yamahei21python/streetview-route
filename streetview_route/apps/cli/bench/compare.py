#!/usr/bin/env python3
"""heading の版間差を表形式で表示する（読み取り専用・ネットワーク禁止）。

`out/<slug>/<timestamp>/plan.json` を timestamp 昇順に読み、隣接する run 間で
同一 seq の heading 差（-180..180 に正規化）を出す。実 API には触れない。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys

from pathlib import Path

from streetview_route.settings import find_project_root

DEFAULT_GLOB = str(
    find_project_root() / "out" / "35-72766-139-76700-35-71997-139-76066" / "*" / "plan.json"
)


def load_headings(path: str) -> dict[int, float]:
    """plan.json から seq -> heading_deg を取り出す。

    読めない・型が違う・seq 重複は黙って上書きせず例外にする（診断ツールなので
    取り違えた比較結果を出さない）。
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    samples = data.get("samples")
    if not isinstance(samples, list):
        raise ValueError(f"samples が配列でない: {path}")
    out: dict[int, float] = {}
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError(f"sample が object でない: {path}")
        seq = int(sample["seq"])
        if seq in out:
            raise ValueError(f"seq が重複: {seq} ({path})")
        out[seq] = float(sample["heading_deg"])
    return out


def norm_delta(delta: float) -> float:
    """角度差を -180..180 に丸める。"""
    return (delta + 180.0) % 360.0 - 180.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="heading の版間差を表示（読み取り専用）")
    ap.add_argument("--glob", default=DEFAULT_GLOB, help="plan.json の glob")
    args = ap.parse_args(argv)

    paths = sorted(glob.glob(args.glob))  # ディレクトリ名 = timestamp 昇順
    if len(paths) < 2:
        print(f"比較対象が 2 件未満: {args.glob}", file=sys.stderr)
        return 1

    runs = []
    for path in paths:
        name = os.path.basename(os.path.dirname(path))
        try:
            runs.append((name, load_headings(path)))
        except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
            print(f"読めない plan.json: {path}: {exc}", file=sys.stderr)
            return 1

    for (name_a, a), (name_b, b) in zip(runs, runs[1:]):
        print(f"# {name_a} -> {name_b}")
        print(f"{'seq':>4} {'prev':>8} {'cur':>8} {'diff':>8}")
        for seq in sorted(set(a) & set(b)):
            print(f"{seq:>4} {a[seq]:8.1f} {b[seq]:8.1f} {norm_delta(b[seq] - a[seq]):8.1f}")
        missing = sorted(set(a) ^ set(b))
        if missing:
            print(f"  seq 欠落/追加: {missing}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
