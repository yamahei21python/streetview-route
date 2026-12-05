"""見積 JSON（M1 の成果物）と人要約。

入力は `PlanResult` と単価 dict だけ。`streetview_route.config` にもネットワークにも依存しない。
単価が `None` の項目は金額を出さない（0.0 で埋めない）。ここで返す `image_url` は
取得前の計画 URL であり、取得は M3。したがって課金は発生しない。
金額は USD list price。無料上限は課金アカウント全プロジェクト合算なので断定しない。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from streetview_route.domain.types import PlanResult, SamplePoint

# config.yaml の pricing.* と同じキー名。改名すると見積の「単価不明」表示が崩れる
IMAGE_PRICE_KEY = "static_street_view_unit_usd"
ROUTE_PRICE_KEY = "compute_routes_unit_usd"
MAP_LOAD_PRICE_KEY = "map_load_unit_usd"
PRICE_KEYS: tuple[str, ...] = (IMAGE_PRICE_KEY, ROUTE_PRICE_KEY, MAP_LOAD_PRICE_KEY)

# config.yaml の pricing.free_month_caps.* と同じキー名
FREE_CAPS_KEY = "free_month_caps"
IMAGE_CAP_KEY = "static_street_view"
ROUTE_CAP_KEY = "compute_routes"
MAP_LOAD_CAP_KEY = "map_load"
FREE_CAP_KEYS: tuple[str, ...] = (IMAGE_CAP_KEY, ROUTE_CAP_KEY, MAP_LOAD_CAP_KEY)

# 無料上限の集計範囲。他プロジェクトの消費はこちらから見えないので断定しない
FREE_NOTE = (
    "無料上限は課金アカウントの全プロジェクト合算。"
    "他の消費はここでは見えない。請求は請求先通貨"
)

# PlanResult が持ち得る status。件数なので 0 を出してよい
STATUSES: tuple[str, ...] = ("pending", "ok", "hole", "duplicate", "failed")

# M1 は computeRoutes を 1 回だけ呼ぶ（画像 0 枚）。既定を 0 にすると
# 「未指定」と「cache hit」を区別できず、見積を過小に出す
ROUTE_CALLS = 1

NOTE = "これは取得前の計画 URL。取得していないため課金は発生しない"
ATTRIBUTION = "Google Maps"
ATTRIBUTION_NOTE = "Street View 画像を表示するときは「Google Maps」の帰属表示が必須"
UNKNOWN_PRICE_LABEL = "単価不明"


def _unit_price(pricing: Mapping[str, Any], key: str) -> float | None:
    """単価。未設定・None は None のまま返す（0.0 に化かさない）。"""
    if key not in pricing:
        return None
    value = pricing[key]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"pricing.{key} が数値でない: {value!r}")
    if value < 0:
        raise ValueError(f"pricing.{key} が負: {value!r}")
    return float(value)


def _non_negative_int(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path} が整数でない: {value!r}")
    if value < 0:
        raise ValueError(f"{path} が負: {value!r}")
    return value


def _opt_count(source: Mapping[str, Any], key: str) -> int | None:
    if key not in source or source[key] is None:
        return None
    return _non_negative_int(source[key], f"budget.{key}")


def _route_section(result: PlanResult) -> dict[str, Any]:
    route = result.route
    return {
        "travel_mode": route.travel_mode,
        "traffic_model": route.traffic_model,
        "total_distance_m": route.total_distance_m,
        "leg_count": len(route.legs),
    }


def _sample_row(sample: SamplePoint) -> dict[str, Any]:
    return {
        "seq": sample.index,
        "distance_m": sample.distance_m,
        "lat": sample.lat,
        "lng": sample.lng,
        "heading_deg": sample.heading_deg,
        "kind": sample.kind,
        "status": sample.status,
        "pano_id": sample.pano_id,
        "captured_date": sample.captured_date,
        "offset_m": sample.offset_m,
        "skip_reason": sample.skip_reason,
        "image_url": sample.image_url,
    }


def _counts(samples: list[SamplePoint]) -> dict[str, int]:
    counts = {name: 0 for name in STATUSES}
    for sample in samples:
        # 未知 status も隠さず数える（合計が samples と合わなくなるのを防ぐ）
        counts[sample.status] = counts.get(sample.status, 0) + 1
    return counts


def _hole_rows(samples: list[SamplePoint]) -> list[dict[str, Any]]:
    return [
        {
            "seq": sample.index,
            "distance_m": sample.distance_m,
            "reason": sample.skip_reason,
        }
        for sample in samples
        if sample.status == "hole"
    ]


def _dropped_section(result: PlanResult, counts: Mapping[str, int]) -> dict[str, int]:
    """理由別の件数。`by_max_images` は sampler の段階で落ちた残余。

    `dropped` は planner が「サンプル総数 - ok 数」で出す。duplicate/hole/failed を
    引いた残余が max_images 間引きなどサンプル生成前に落ちた分になる。
    sampler が internal に間引いた点は `samples` に現れないため、ここが 0 でも
    間引きが無かったとは限らない（理由は `warnings` にある）。
    残余が負なら `dropped` が内訳を下回っている＝入力を信用できないので落とす。
    """
    duplicate = counts.get("duplicate", 0)
    hole = counts.get("hole", 0)
    failed = counts.get("failed", 0)
    # M2 UI の手動除外。0 件ならキーを出さない（既存の dropped 形を変えない）
    excluded = counts.get("excluded", 0)
    known = duplicate + hole + failed + excluded
    residual = result.dropped - known
    if residual < 0:
        raise ValueError(
            f"dropped({result.dropped}) が内訳の合計({known})より小さい。"
            "dropped は サンプル総数 - ok 数 である必要がある"
        )
    section = {"duplicate": duplicate, "hole": hole, "by_max_images": residual}
    if excluded:
        section["excluded"] = excluded
    return section


def _free_caps(pricing: Mapping[str, Any]) -> dict[str, int | None]:
    """pricing.free_month_caps を読む。無いキーは None（0 で埋めない）。"""
    caps: dict[str, int | None] = {key: None for key in FREE_CAP_KEYS}
    if FREE_CAPS_KEY not in pricing:
        return caps
    raw = pricing[FREE_CAPS_KEY]
    if not isinstance(raw, Mapping):
        raise ValueError(f"pricing.{FREE_CAPS_KEY} が dict でない: {raw!r}")
    for key in FREE_CAP_KEYS:
        if key not in raw or raw[key] is None:
            continue
        caps[key] = _non_negative_int(
            raw[key], f"pricing.free_month_caps.{key}"
        )
    return caps


def _usage_count(usage: Mapping[str, Any], key: str) -> int | None:
    """累計使用量。無いキーは None（0 と区別する）。"""
    if key not in usage or usage[key] is None:
        return None
    return _non_negative_int(usage[key], f"usage.{key}")


def _fits_in_cap(used: int, added: int, cap: int) -> bool:
    return used + added <= cap


def _within_section(
    caps: Mapping[str, int | None],
    usage: Mapping[str, Any] | None,
    *,
    planned_images: int,
    route_calls: int,
) -> dict[str, bool] | None:
    """累計 + 今回分が無料上限に収まるか。判定できない項目は出さない。"""
    if usage is None:
        return None
    if not isinstance(usage, Mapping):
        raise ValueError("usage が dict でない")
    checks: dict[str, bool] = {}
    for usage_key, cap_key, added in (
        ("image", IMAGE_CAP_KEY, planned_images),
        ("route_call", ROUTE_CAP_KEY, route_calls),
    ):
        used = _usage_count(usage, usage_key)
        cap = caps.get(cap_key)
        if used is not None and cap is not None:
            checks[usage_key] = _fits_in_cap(used, added, cap)
    return checks or None


def _amount(count: int, unit: float | None) -> float | None:
    if unit is None:
        return None
    return round(count * unit, 6)


def _cost_section(
    *,
    estimated_images: int,
    pricing: Mapping[str, Any],
    route_calls: int,
    usage: Mapping[str, Any] | None,
    note: str = FREE_NOTE,
) -> dict[str, Any]:
    """金額（USD list price）と無料上限。単価 None は None のまま、キー名を unknown に列挙。"""
    prices = {key: _unit_price(pricing, key) for key in PRICE_KEYS}
    unknown = [key for key in PRICE_KEYS if prices[key] is None]
    image_cost = _amount(estimated_images, prices[IMAGE_PRICE_KEY])
    route_cost = _amount(route_calls, prices[ROUTE_PRICE_KEY])

    total: float | None = None
    if image_cost is not None and route_cost is not None:
        total = round(image_cost + route_cost, 6)

    caps = _free_caps(pricing)
    within = _within_section(
        caps,
        usage,
        planned_images=estimated_images,
        route_calls=route_calls,
    )

    section: dict[str, Any] = {
        "unit_usd": {
            "image": prices[IMAGE_PRICE_KEY],
            "route_call": prices[ROUTE_PRICE_KEY],
            "map_load": prices[MAP_LOAD_PRICE_KEY],
        },
        "this_plan_usd": {
            "image": image_cost,
            "route_call": route_cost,
            "total": total,
        },
        FREE_CAPS_KEY: caps,
        "unknown": unknown,
        "note": note,
    }
    if within is not None:
        section["within_free_cap"] = within
    return section


BUDGET_KEYS: tuple[str, ...] = (
    "images_per_day",
    "images_per_month",
    "used_day",
    "used_month",
    "remaining_day",
    "remaining_month",
)


def _budget_section(budget: Mapping[str, Any] | None) -> dict[str, Any]:
    """呼び出し側（U-cli）が整形済みの予算 dict をそのまま載せる。

    上限も使用量もこちらでは計算しない。無いキーは None のまま（0 で埋めない）。
    """
    if budget is None:
        return {key: None for key in BUDGET_KEYS}
    if not isinstance(budget, Mapping):
        raise ValueError("budget が dict でない")
    return {key: _opt_count(budget, key) for key in BUDGET_KEYS}


def build_estimate(
    result: PlanResult,
    pricing: Mapping[str, Any],
    budget: Mapping[str, Any] | None = None,
    *,
    usage: Mapping[str, Any] | None = None,
    route_calls: int = ROUTE_CALLS,
    attribution: str | None = None,
    attribution_note: str | None = None,
    attribution_for_sample: Callable[[SamplePoint], str | None] | None = None,
    cost_note: str | None = None,
) -> dict[str, Any]:
    """`PlanResult` と単価 dict から見積 dict を作る。

    `budget` は呼び出し側（U-cli）が `config.yaml` の `budget` 節と
    `BudgetGuard.used("image")` / `remaining("image")` を突き合わせて整形した dict。
    形は次の 6 キーで、欠けたキーは None のまま扱う（0 で埋めない）::

        budget = {
            "images_per_day": int | None,      # config.budget.images_per_day
            "images_per_month": int | None,    # config.budget.images_per_month
            "used_day": int | None,            # BudgetGuard.used()[1]
            "used_month": int | None,          # BudgetGuard.used()[0]
            "remaining_day": int | None,       # BudgetGuard.remaining()[1]
            "remaining_month": int | None,     # BudgetGuard.remaining()[0]
        }

    `usage` は呼び出し側が渡す**累計使用量**（今回分は含めない）::

        usage = {"image": int, "route_call": int, "map_load": int}

    無いキーは 0 で埋めず、その項目の判定を出さない。`usage=None` なら
    `within_free_cap` を出さない（`note` だけ）。`route_calls` は今回計画で
    computeRoutes を実際に叩いた回数（plan cache hit なら 0）。画像は取得しないので
    呼び出し側は今回分を usage["image"] に足さない。
    """
    samples = list(result.samples)
    counts = _counts(samples)
    ok_count = counts.get("ok", 0)
    if result.estimated_images != ok_count:
        raise ValueError(
            f"estimated_images({result.estimated_images}) と status=='ok' の件数({ok_count})"
            " が一致しない。取得対象枚数を二重の基準で出さない"
        )
    if not isinstance(pricing, Mapping):
        raise ValueError("pricing が dict でない")
    route_calls = _non_negative_int(route_calls, "route_calls")

    rows = [_sample_row(sample) for sample in samples]
    if attribution_for_sample is not None:
        for row, sample in zip(rows, samples):
            value = attribution_for_sample(sample)
            if value is not None:
                row["attribution"] = value

    return {
        "route": _route_section(result),
        "plan": {
            "estimated_images": result.estimated_images,
            "counts_by_status": counts,
            "rounds_used": result.rounds_used,
            # planner は再試行で間隔を詰めるが、最終間隔を PlanResult に持たない。
            # 計画の基準間隔を出す（実間隔は warnings に文章で残っている）
            "interval_m_used": result.density.interval_m,
        },
        "samples": rows,
        "holes": _hole_rows(samples),
        "dropped": _dropped_section(result, counts),
        "cost_estimate_usd": _cost_section(
            estimated_images=result.estimated_images,
            pricing=pricing,
            route_calls=route_calls,
            usage=usage,
            note=cost_note if cost_note is not None else FREE_NOTE,
        ),
        "budget": _budget_section(budget),
        "warnings": [str(w) for w in result.warnings],
        "attribution": attribution if attribution is not None else ATTRIBUTION,
        "attribution_note": (
            attribution_note if attribution_note is not None else ATTRIBUTION_NOTE
        ),
        "note": NOTE,
    }


def _money(value: Any) -> str:
    if value is None:
        return UNKNOWN_PRICE_LABEL
    return f"${float(value):.4f}"


def _num(value: Any, unit: str = "") -> str:
    if value is None:
        return "不明"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.1f}{unit}"
    return f"{int(value)}{unit}"


def _free_cap_text(cost: Mapping[str, Any]) -> str:
    """無料上限と、累計 + 今回分が内か外か。判定不能なら文字で出す。"""
    caps = cost.get(FREE_CAPS_KEY) or {}
    image_cap = caps.get(IMAGE_CAP_KEY)
    route_cap = caps.get(ROUTE_CAP_KEY)

    parts: list[str] = []
    if image_cap is not None:
        parts.append(f"画像 無料上限 {int(image_cap):,}/月")
    if route_cap is not None:
        parts.append(f"route 無料上限 {int(route_cap):,}/月")
    cap_text = " / ".join(parts) if parts else "無料上限 不明"

    within = cost.get("within_free_cap")
    if not isinstance(within, Mapping) or not within:
        judge = "累計不明"
    elif all(bool(value) for value in within.values()):
        judge = "累計で内"
    else:
        judge = "累計で外"
    return f"{cap_text}、{judge}"


def render_summary(estimate: Mapping[str, Any]) -> str:
    """人間が読む日本語 1 画面。不明値は「単価不明」「不明」と文字で出す。"""
    route = estimate.get("route") or {}
    plan = estimate.get("plan") or {}
    counts = plan.get("counts_by_status") or {}
    cost = estimate.get("cost_estimate_usd") or {}
    budget = estimate.get("budget") or {}
    holes = estimate.get("holes") or []
    dropped = estimate.get("dropped") or {}

    lines: list[str] = []
    lines.append("=== 撮像計画の見積（取得前。課金なし） ===")
    lines.append(
        "ルート: "
        f"{route.get('travel_mode') or '不明'} / {route.get('traffic_model') or '不明'} / "
        f"{_num(route.get('total_distance_m'), ' m')} / "
        f"{_num(route.get('leg_count'), ' leg')}"
    )
    lines.append(
        "撮像点: "
        f"{_num(plan.get('estimated_images'), ' 枚')}（取得対象）/ "
        f"全 {len(estimate.get('samples') or [])} 点"
    )
    interval = plan.get("interval_m_used")
    lines.append(
        f"間隔: {_num(interval, ' m')} 基準 / 穴埋め再試行 {_num(plan.get('rounds_used'), ' 回')}"
    )
    lines.append(
        "内訳: "
        f"ok={counts.get('ok', 0)} hole={counts.get('hole', 0)} "
        f"duplicate={counts.get('duplicate', 0)} failed={counts.get('failed', 0)} "
        f"pending={counts.get('pending', 0)}"
    )
    lines.append(f"穴: {len(holes)} 箇所")
    for hole in holes[:5]:
        reason = hole.get("reason") or "理由なし"
        lines.append(
            f"  seq={hole.get('seq')} {_num(hole.get('distance_m'), ' m')} {reason}"
        )
    if len(holes) > 5:
        lines.append(f"  ...ほか {len(holes) - 5} 箇所")

    lines.append(
        "間引き: "
        f"重複 {dropped.get('duplicate', 0)} / 穴 {dropped.get('hole', 0)} / "
        f"max_images {dropped.get('by_max_images', 0)}"
    )

    warnings = [str(w) for w in (estimate.get("warnings") or [])]
    if warnings:
        lines.append(f"警告: {len(warnings)} 件")
        for message in warnings[:5]:
            lines.append(f"  - {message}")
        if len(warnings) > 5:
            lines.append(f"  ...ほか {len(warnings) - 5} 件")
    else:
        lines.append("警告: なし")

    plan_cost = cost.get("this_plan_usd") or {}
    lines.append(
        "推定コスト: "
        f"画像 {_money(plan_cost.get('image'))} / "
        f"ルート {_money(plan_cost.get('route_call'))} / "
        f"合計 {_money(plan_cost.get('total'))}"
    )
    lines.append(
        f"list price 相当: {_money(plan_cost.get('total'))}（{_free_cap_text(cost)}）"
    )
    unknown = cost.get("unknown") or []
    if unknown:
        lines.append(f"  {UNKNOWN_PRICE_LABEL}: {', '.join(str(k) for k in unknown)}（0 円ではない）")

    day_used = budget.get("used_day")
    day_limit = budget.get("images_per_day")
    day_rest = budget.get("remaining_day")
    month_used = budget.get("used_month")
    month_limit = budget.get("images_per_month")
    month_rest = budget.get("remaining_month")
    lines.append(
        "予算(画像): "
        f"日 {_num(day_used)}/{_num(day_limit)} 残 {_num(day_rest)} / "
        f"月 {_num(month_used)}/{_num(month_limit)} 残 {_num(month_rest)}"
    )
    lines.append(f"帰属: {estimate.get('attribution') or ATTRIBUTION}（表示必須）")
    lines.append(f"注記: {estimate.get('note') or NOTE}")

    return "\n".join(lines)
