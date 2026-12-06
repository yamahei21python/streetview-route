"""画像処理だけで道路幅・頭上障害物・クリアランスを推定する（試作）。

前提（現行の撮像条件）:
- 透視投影、pitch=0、画角既知（640x640 / fov90 → f=320px）
- カメラ高さは既知とみなす（既定 2.5m）。ここが唯一のスケール源。

原理:
- 地面平面の逆射影（IPM）で鳥瞰図を作る。幅は鳥瞰図の路端勾配から測る。
- 頭上構造物は「中央を含む長い水平エッジの帯」＋「両端の鉛直支持物」で探す。
  接地行が取れたときだけ、幾何式で clearance を出す。取れなければ unknown。
- 電線は地面に接しないため clearance を出さない。有無だけ記録する。

数値は推定。overlay を必ず出して人間が目視できる状態にする。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

# 画素→地面の逆射影で、地平線に近すぎる行は誤差が爆発する。
MIN_GROUND_DV_PX = 8.0

# 画像解析の判定閾値。試作時の数値を一箇所で管理。
ROAD_LOCAL_STD_MAX = 14.0
EDGE_GRADIENT_MIN = 18.0
OVERHEAD_EDGE_GRADIENT_MIN = 30.0
MODEL_COLOR_DISTANCE_MAX = 26.0
PAINT_TOP_HAT_MIN = 0.10
PAINT_BRIGHTNESS_MIN = 0.45
OVERHEAD_MAX_HEIGHT_RATIO = 0.45
WIRE_DARK_CONTRAST_MIN = 18.0
WIRE_MIN_RUN_PX = 26
MODEL_BRIDGE_PX = 8


@dataclass(frozen=True)
class Camera:
    """透視投影カメラ。pitch=0 前提。"""

    width: int = 640
    height: int = 640
    fov_deg: float = 90.0
    camera_height_m: float = 2.5

    @property
    def f(self) -> float:
        return (self.width / 2.0) / math.tan(math.radians(self.fov_deg) / 2.0)

    @property
    def cx(self) -> float:
        return (self.width - 1) / 2.0

    @property
    def cy(self) -> float:
        return (self.height - 1) / 2.0


@dataclass
class Bev:
    rgb: np.ndarray  # (H, W, 3) uint8
    xs: np.ndarray  # (W,) 横位置 m（左が負）
    zs: np.ndarray  # (H,) 前方距離 m（row0 が遠い）

    @property
    def res(self) -> float:
        return float(self.xs[1] - self.xs[0])


# ---------------------------------------------------------------- 投影


def pixel_to_ground(cam: Camera, u, v):
    """画素 → 地面 (X, Z) m。地平線以上は None 相当（nan）。"""
    u = np.asarray(u, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    dv = v - cam.cy
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(dv > MIN_GROUND_DV_PX, cam.f * cam.camera_height_m / dv, np.nan)
        x = (u - cam.cx) * z / cam.f
    return x, z


def ground_to_pixel(cam: Camera, x, z):
    """地面 (X, Z) m → 画素 (u, v)。"""
    x = np.asarray(x, dtype=np.float64)
    z = np.asarray(z, dtype=np.float64)
    u = cam.cx + cam.f * x / z
    v = cam.cy + cam.f * cam.camera_height_m / z
    return u, v


def clearance_m(cam: Camera, v_bottom: float, v_ground: float) -> float | None:
    """構造物下面の画素行と接地行から高さ m。f に依存しない。"""
    dg = v_ground - cam.cy
    if dg <= MIN_GROUND_DV_PX:
        return None
    value = cam.camera_height_m * (1.0 - (v_bottom - cam.cy) / dg)
    return float(value) if value > 0 else None


def to_bev(
    cam: Camera,
    rgb: np.ndarray,
    *,
    x_range_m: float = 12.0,
    z_near_m: float = 3.0,
    z_far_m: float = 25.0,
    res_m: float = 0.05,
) -> Bev:
    """地面平面を真上から見た画像（最も近傍で再標本化）。"""
    xs = np.arange(-x_range_m, x_range_m + 1e-9, res_m)
    zs = np.arange(z_far_m, z_near_m - 1e-9, -res_m)
    grid_x, grid_z = np.meshgrid(xs, zs)
    u = cam.cx + cam.f * grid_x / grid_z
    v = cam.cy + cam.f * cam.camera_height_m / grid_z
    ui = np.rint(u).astype(np.int64)
    vi = np.rint(v).astype(np.int64)
    valid = (ui >= 0) & (ui < cam.width) & (vi >= 0) & (vi < cam.height)
    out = np.zeros((len(zs), len(xs), 3), dtype=np.uint8)
    out[valid] = rgb[vi[valid], ui[valid]]
    return Bev(rgb=out, xs=xs, zs=zs)


# ---------------------------------------------------------------- 色・勾配


def luma(rgb: np.ndarray) -> np.ndarray:
    f = rgb.astype(np.float32)
    return 0.299 * f[..., 0] + 0.587 * f[..., 1] + 0.114 * f[..., 2]


def color_grad(rgb: np.ndarray, axis: int) -> np.ndarray:
    """チャネル毎の差分の最大値。輝度だけだと緑→灰のような変化を取りこぼす。

    central difference だと段差が半減するので、前進差分にして形状を保つ。
    """
    f = rgb.astype(np.float32)
    diff = np.abs(np.diff(f, axis=axis)).max(axis=-1)
    if axis == 1:
        return np.pad(diff, ((0, 0), (0, 1)), mode="edge")
    return np.pad(diff, ((0, 1), (0, 0)), mode="edge")


def _max1d(values: np.ndarray, radius: int = 1) -> np.ndarray:
    """窓内最大。平均だと 1px 幅の路端が薄まって消える。"""
    if radius <= 0 or values.size == 0:
        return values.astype(np.float32)
    padded = np.pad(values.astype(np.float32), radius, mode="edge")
    stacked = np.stack(
        [padded[offset : offset + values.size] for offset in range(2 * radius + 1)]
    )
    return stacked.max(axis=0)


def _max1d_vec(values: np.ndarray, radius: int = 1) -> np.ndarray:
    """_max1d を行方向に一括適用。"""
    if radius <= 0 or values.size == 0:
        return values.astype(np.float32)
    padded = np.pad(values.astype(np.float32), ((0, 0), (radius, radius)), mode="edge")
    stacked = np.stack(
        [padded[:, offset : offset + values.shape[1]] for offset in range(2 * radius + 1)]
    )
    return stacked.max(axis=0)


# ---------------------------------------------------------------- 幅


def local_std(gray: np.ndarray, radius: int = 2) -> np.ndarray:
    """局所標準偏差。道路面は滑らか、壁・植生はざらつく。"""
    pad = np.pad(gray.astype(np.float32), radius, mode="edge")
    window = np.lib.stride_tricks.sliding_window_view(pad, (2 * radius + 1,) * 2)
    return window.std(axis=(-1, -2))


def road_like(rgb: np.ndarray) -> np.ndarray:
    """路面らしさ。平滑さ＋緑でない＋暗すぎない。

    色相は当てにしない（晴天のアスファルトは青く転ぶ）。植生はざらつきで落とす。
    """
    gray = luma(rgb)
    smooth = local_std(gray, 2) < ROAD_LOCAL_STD_MAX
    f = rgb.astype(np.float32) / 255.0
    # アスファルトは無彩色か青転び。緑が最大成分なら植生とみなす（厳しめ）。
    green_dominant = (f[..., 1] - np.maximum(f[..., 0], f[..., 2])) < 0.01
    # 枯草・土は黄色い（B が極端に低い）。路肩の砂利もここで落ちる。
    not_yellow = (np.minimum(f[..., 0], f[..., 1]) - f[..., 2]) < 0.12
    bright = f.max(axis=-1) > 0.12
    return smooth & green_dominant & not_yellow & bright


def _min1d(values: np.ndarray, size: int = 9) -> np.ndarray:
    """横方向の最小値。白線のような細い明部を取り出す（top-hat）ために使う。"""
    pad = size // 2
    padded = np.pad(values.astype(np.float32), ((0, 0), (pad, pad)), mode="edge")
    stacked = np.stack(
        [padded[:, offset : offset + values.shape[1]] for offset in range(size)]
    )
    return stacked.min(axis=0)


def paint_mask(rgb: np.ndarray) -> np.ndarray:
    """白線。太い明部（肩・壁）を拾わないよう、細さ（top-hat）で切る。

    白線も空の映り込みで青く転ぶため、彩度は見ない。
    """
    f = rgb.astype(np.float32) / 255.0
    mx = f.max(axis=-1)
    local_min = _min1d(mx, 9)
    green_dominant = (f[..., 1] - np.maximum(f[..., 0], f[..., 2])) < 0.05
    return (
        green_dominant
        & (mx > PAINT_BRIGHTNESS_MIN)
        & ((mx - local_min) > PAINT_TOP_HAT_MIN)
    )


def _boundary(
    mask_row: np.ndarray,
    grad_row: np.ndarray,
    xs: np.ndarray,
    *,
    direction: int,
    start_m: float = 1.2,
    run: int = 6,
) -> float | None:
    """中心から外へ走査し、路面でなくなる最初の位置。勾配で 1px 以内に詰める。"""
    center = int(np.argmin(np.abs(xs)))
    if direction > 0:
        begin = int(np.searchsorted(xs, start_m))
        order = range(begin, len(xs) - run)
        lo_off, hi_off = -8, 2
    else:
        begin = int(np.searchsorted(xs, -start_m, side="right")) - 1
        order = range(begin, run, -1)
        lo_off, hi_off = -2, 8
    for index in order:
        window = mask_row[index : index + run] if direction > 0 else mask_row[
            index - run + 1 : index + 1
        ]
        if window.any():
            continue
        lo = max(0, index + lo_off)
        hi = min(len(xs), index + hi_off)
        if hi - lo < 2:
            return None
        best = lo + int(np.argmax(grad_row[lo:hi]))
        return float(xs[best])
    return None


def _edge_lines(
    gx: np.ndarray,
    surface: np.ndarray,
    paint: np.ndarray,
    xs: np.ndarray,
    zs: np.ndarray,
    rows: np.ndarray,
    *,
    x_limit_m: float,
) -> list[tuple[float, float]]:
    """BEV の強い縦エッジを直線として拾い、路内外のコントラストで選別する。"""
    mask = gx[rows] > EDGE_GRADIENT_MIN
    yy, xx = np.nonzero(mask)
    if yy.size < 120:
        return []
    row_z = zs[rows]
    z0 = float(np.median(row_z))
    z = row_z[yy]
    x = xs[xx]
    slopes = np.arange(-0.20, 0.2001, 0.01)
    centers = (xs[:-1] + xs[1:]) / 2.0
    acc = np.zeros((len(slopes), len(centers)), dtype=np.int32)
    for index, slope in enumerate(slopes):
        projected = x - slope * (z - z0)
        bins = np.clip(np.searchsorted(centers, projected), 0, len(centers) - 1)
        acc[index] += np.bincount(bins, minlength=len(centers))
    threshold = max(20.0, 0.25 * len(rows))
    peaks: list[tuple[float, float, int]] = []
    for index in range(len(slopes)):
        line = acc[index]
        for column in range(1, len(centers) - 1):
            if line[column] < threshold:
                continue
            if line[column] < line[column - 1] or line[column] < line[column + 1]:
                continue
            peaks.append((float(centers[column]), float(slopes[index]), int(line[column])))
    peaks.sort(key=lambda item: -item[2])

    accepted: list[tuple[float, float]] = []
    for x0, slope, _score in peaks:
        if abs(x0) > x_limit_m + 1.0:
            continue
        if any(abs(x0 - ax) < 0.6 and abs(slope - asl) < 0.04 for ax, asl in accepted):
            continue
        expected = x0 + slope * (row_z - z0)
        hits = 0
        for row_index, row in enumerate(rows):
            exp = expected[row_index]
            if not (-x_limit_m <= exp <= x_limit_m):
                continue
            column = int(np.searchsorted(xs, exp))
            if gx[row, max(0, column - 3) : column + 4].max() > EDGE_GRADIENT_MIN:
                hits += 1
        if hits / max(1, len(rows)) < 0.50:
            continue
        column = int(np.searchsorted(xs, x0))
        if x0 > 0:
            inner_lo, inner_hi = column - 18, column - 3
            outer_lo, outer_hi = column + 3, column + 18
        else:
            inner_lo, inner_hi = column + 3, column + 18
            outer_lo, outer_hi = column - 18, column - 3
        inner = surface[:, max(0, inner_lo) : inner_hi]
        outer = surface[:, max(0, outer_lo) : outer_hi]
        if inner.size == 0 or outer.size == 0:
            continue
        inside = float(inner.mean())
        outside = float(outer.mean())
        if inside < 0.55 or inside - outside < 0.35:
            continue
        accepted.append((x0, slope))
        if len(accepted) >= 8:
            break
    return accepted


def _lines_width(
    lines: list[tuple[float, float]],
    xs: np.ndarray,
    *,
    x_limit_m: float,
) -> dict | None:
    left = [line for line in lines if line[0] < 0]
    right = [line for line in lines if line[0] > 0]
    if not left or not right:
        return None
    lx, lslope = min(left, key=lambda line: line[0])
    rx, rslope = max(right, key=lambda line: line[0])
    if not 2.5 <= rx - lx <= 2 * x_limit_m:
        return None
    # 線は z で傾く。測る区間の中央で代表値を出し、両端の差を不確かさに足す。
    z0, z1 = 8.0, 18.0
    span = z1 - z0
    samples = []
    for z in np.arange(z0, z1 + 1e-9, 0.5):
        width = (rx + rslope * (z - 13.0)) - (lx + lslope * (z - 13.0))
        samples.append(width)
    arr = np.asarray(samples)
    median = float(np.median(arr))
    mad = float(np.median(np.abs(arr - median))) + abs(span * (rslope - lslope)) * 0.25
    return {
        "width_m": round(median + 0.1, 2),
        "mad_m": round(mad, 2),
        "rows": int(span * 2),
        "confidence": round(max(0.0, min(1.0, 0.95 - mad / 1.2)), 2),
        "method": "edge_lines",
        "left_m": round(lx, 2),
        "right_m": round(rx, 2),
        "wider_than_range": False,
        "samples": [],
    }


def width_class(width_m: float | None) -> str:
    """ざっくりした幅の級。トラック判定はこの級から始める。"""
    if width_m is None:
        return "unknown"
    if width_m < 3.5:
        return "narrow"      # 1 車線未満
    if width_m < 5.5:
        return "one_lane"    # 1 車線
    if width_m < 8.0:
        return "two_lane"    # 2 車線
    if width_m < 12.0:
        return "wide"        # 広い 2 車線
    return "very_wide"


def _seed_model(bev: Bev, *, z0: float = 7.0, half_m: float = 0.8) -> np.ndarray:
    rows = np.where((bev.zs >= z0 - 0.5) & (bev.zs <= z0 + 0.5))[0]
    cols = np.where(np.abs(bev.xs) <= half_m)[0]
    patch = bev.rgb[rows][:, cols].reshape(-1, 3).astype(np.float32)
    return np.median(patch, axis=0)


def _expand_row(
    row: np.ndarray,
    model: np.ndarray,
    *,
    threshold: float = MODEL_COLOR_DISTANCE_MAX,
    bridge_px: int = MODEL_BRIDGE_PX,
) -> tuple[int, int] | None:
    """シード色に近い区間を左右へ伸ばす。細い線（白線）だけ橋渡しする。"""
    length = len(row)
    center = length // 2
    colors = row.astype(np.float32)
    distance = np.abs(colors - model).max(axis=1)
    close = distance < threshold
    if not close[center]:
        near = np.where(close[max(0, center - 6) : center + 7])[0]
        if near.size == 0:
            return None
        center = max(0, center - 6) + int(near[near.size // 2])

    def _walk(direction: int) -> int:
        index = center
        while True:
            limit = (
                min(length, index + bridge_px + 1)
                if direction > 0
                else index - bridge_px
            )
            window = (
                range(index + 1, limit)
                if direction > 0
                else range(index - 1, max(-1, limit), -1)
            )
            jumped = False
            for nxt in window:
                if close[nxt]:
                    index = nxt
                    jumped = True
                    break
            if not jumped:
                return index
    left = _walk(-1)
    right = _walk(1)
    return left, right


def _model_width(
    bev: Bev,
    xs: np.ndarray,
    rows: np.ndarray,
    *,
    x_limit_m: float,
) -> dict:
    """路面の色モデルを基準に、左右へ区間を伸ばして幅を測る（試作）。

    壁や路肩は色が違うので、細い白線だけ橋渡しして止まる想定。
    """
    model = _seed_model(bev)
    widths: list[float] = []
    samples: list[dict] = []
    for row_index in rows:
        span = _expand_row(bev.rgb[row_index], model)
        if span is None:
            continue
        left, right = span
        left_x = float(xs[left])
        right_x = float(xs[right])
        if abs(left_x) >= x_limit_m or abs(right_x) >= x_limit_m:
            continue
        width = right_x - left_x
        if not 1.6 <= width <= 2 * x_limit_m:
            continue
        widths.append(width)
        samples.append(
            {
                "z_m": round(float(bev.zs[row_index]), 2),
                "width_m": round(width, 2),
                "left_m": round(left_x, 2),
                "right_m": round(right_x, 2),
            }
        )
    if not widths:
        return {"width_m": None, "mad_m": None, "rows": 0, "confidence": 0.0}
    arr = np.asarray(widths, dtype=np.float64)
    median = float(np.median(arr))
    mad = float(np.median(np.abs(arr - median)))
    coverage = len(widths) / max(1, len(rows))
    return {
        "width_m": round(median, 2),
        "mad_m": round(mad, 2),
        "rows": len(widths),
        "confidence": round(
            max(0.0, min(1.0, (1.0 - mad / 1.2) * min(1.0, coverage * 1.4))), 2
        ),
    }


def _surface_width(
    road: np.ndarray,
    gx: np.ndarray,
    xs: np.ndarray,
    zs: np.ndarray,
    rows: np.ndarray,
    *,
    x_limit_m: float,
    min_half_width_m: float,
) -> dict:
    """路面マスクの境界から測る。白線の無い狭隘路向け。"""
    widths: list[float] = []
    samples: list[dict] = []
    wide_flag = False
    for row in rows:
        left_x = _boundary(
            road[row], gx[row], xs, direction=-1, start_m=min_half_width_m
        )
        right_x = _boundary(
            road[row], gx[row], xs, direction=1, start_m=min_half_width_m
        )
        if left_x is None or right_x is None:
            continue
        if abs(left_x) >= x_limit_m or abs(right_x) >= x_limit_m:
            wide_flag = True
            continue
        lo = int(np.searchsorted(xs, left_x))
        hi = int(np.searchsorted(xs, right_x))
        if hi - lo < 4 or float(road[row, lo : hi + 1].mean()) < 0.70:
            continue
        width = right_x - left_x
        if not 1.6 <= width <= 2 * x_limit_m:
            continue
        widths.append(width)
        samples.append(
            {
                "z_m": round(float(zs[row]), 2),
                "width_m": round(width, 2),
                "left_m": round(left_x, 2),
                "right_m": round(right_x, 2),
            }
        )
    if not widths:
        return {
            "width_m": None,
            "mad_m": None,
            "confidence": 0.0,
            "wider_than_range": wide_flag,
            "samples": [],
        }
    arr = np.asarray(widths, dtype=np.float64)
    median = float(np.median(arr))
    mad = float(np.median(np.abs(arr - median)))
    coverage = len(widths) / max(1, len(rows))
    return {
        "width_m": round(median, 2),
        "mad_m": round(mad, 2),
        "rows": len(widths),
        "confidence": round(
            max(0.0, min(1.0, (1.0 - mad / 1.2) * min(1.0, coverage * 1.4))), 2
        ),
        "wider_than_range": wide_flag,
        "samples": samples,
    }


def estimate_width(
    bev: Bev,
    *,
    z_near_m: float = 8.0,
    z_far_m: float = 18.0,
    x_limit_m: float = 9.0,
    min_half_width_m: float = 1.2,
    use_lines: bool = True,
    prefer: str = "median",
) -> dict:
    """幅は 3 系統で測り、指定された優先方式または中央値を採る。

    1. model   — 路面の色モデルから左右へ伸ばす（既定）
    2. surface — 路面マスクの境界
    3. lines   — 外側線（白線）を直線として検出
    系統間の食い違いは spread と confidence に出す。
    """
    gx = _max1d_vec(color_grad(bev.rgb, axis=1), 1)
    surface = road_like(bev.rgb)
    paint = paint_mask(bev.rgb)
    # 白線は平滑でないので路面マスクから落ちる。境界判定のときだけ路面に戻す。
    road = surface | paint
    xs = bev.xs
    rows = np.where((bev.zs >= z_near_m) & (bev.zs <= z_far_m))[0]
    limit = float(x_limit_m)

    surface_result = _surface_width(
        road,
        gx,
        xs,
        bev.zs,
        rows,
        x_limit_m=limit,
        min_half_width_m=min_half_width_m,
    )
    model_result = _model_width(bev, xs, rows, x_limit_m=limit)
    line_result = None
    if use_lines:
        lines = _edge_lines(gx, surface, paint, xs, bev.zs, rows, x_limit_m=limit)
        line_result = _lines_width(lines, xs, x_limit_m=limit)

    methods = [
        ("surface", surface_result),
        ("model", model_result),
        ("edge_lines", line_result),
    ]
    available = [(name, item) for name, item in methods if item and item.get("width_m")]
    if not available:
        return {
            "width_m": None,
            "mad_m": None,
            "rows": 0,
            "confidence": 0.0,
            "method": "none",
            "wider_than_range": surface_result["wider_than_range"],
            "samples": [],
            "note": "路端を両側で検出できず",
        }

    numbers = sorted(float(item["width_m"]) for _name, item in available)
    by_name = {name: item for name, item in available}
    if prefer == "lines" and "edge_lines" in by_name:
        selected = by_name["edge_lines"]
    elif prefer == "mask":
        mask_widths = [
            float(by_name[name]["width_m"])
            for name in ("model", "surface")
            if name in by_name
        ]
        selected = (
            {"width_m": float(np.median(mask_widths))} if mask_widths else None
        )
    else:
        selected = None
    width_m = float(selected["width_m"]) if selected else float(np.median(numbers))
    spread = float(numbers[-1] - numbers[0])
    agreement = max(0.0, 1.0 - min(1.0, spread / max(1.0, width_m)))
    nearest_name, nearest = (
        next((pair for pair in available if pair[1] is selected), None)
        or min(available, key=lambda pair: abs(float(pair[1]["width_m"]) - width_m))
    )
    confidence = float(nearest["confidence"]) * (0.5 + 0.5 * agreement)
    mad = float(nearest.get("mad_m") or 0.0)
    # カメラ高さ h の仮定（≈15%）が最大の系統誤差。手法間の食い違いも足す。
    uncertainty = max(mad, 0.15 * width_m) + spread / 2.0
    return {
        "width_m": round(width_m, 2),
        "uncertainty_m": round(uncertainty, 2),
        "width_class": width_class(width_m),
        "mad_m": round(mad, 2),
        "rows": nearest.get("rows"),
        "confidence": round(max(0.0, min(1.0, confidence)), 2),
        "method": nearest_name,
        "spread_m": round(spread, 2),
        "surface_m": surface_result.get("width_m"),
        "model_m": model_result.get("width_m"),
        "lines_m": (line_result or {}).get("width_m"),
        "wider_than_range": surface_result["wider_than_range"],
        "samples": (surface_result.get("samples") or []),
    }


# ---------------------------------------------------------------- 頭上


def _runs(mask_row: np.ndarray, *, max_gap: int = 2) -> list[tuple[int, int]]:
    """True の連続区間。小さな穴は詰める。"""
    idx = np.where(mask_row)[0]
    if idx.size == 0:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = int(idx[0])
    for value in idx[1:]:
        value = int(value)
        if value - prev <= max_gap + 1:
            prev = value
            continue
        runs.append((start, prev))
        start = prev = value
    runs.append((start, prev))
    return runs


def detect_overhead(cam: Camera, rgb: np.ndarray, *, min_run_px: int = 55) -> dict:
    """水平エッジ帯＋鉛直支持物から頭上構造物を探す。"""
    abs_gx = color_grad(rgb, axis=1)
    abs_gy = color_grad(rgb, axis=0)
    width = cam.width
    center = int(round(cam.cx))
    v_min = int(0.03 * cam.height)
    v_max = int(min(cam.height - 8, cam.cy + 15))

    rows: list[dict] = []
    for v in range(v_min, v_max):
        strong = abs_gy[v] > OVERHEAD_EDGE_GRADIENT_MIN
        best: tuple[int, int] | None = None
        for c0, c1 in _runs(strong):
            if c0 <= center <= c1 and (c1 - c0) >= min_run_px:
                if best is None or (c1 - c0) > (best[1] - best[0]):
                    best = (c0, c1)
        if best is not None:
            rows.append({"v": v, "c0": best[0], "c1": best[1]})

    bands: list[dict] = []
    for row in rows:
        if bands:
            last = bands[-1]
            if row["v"] - last["v1"] <= 2 and _overlap(
                (last["c0"], last["c1"]), (row["c0"], row["c1"]), 0.5
            ):
                last["v1"] = row["v"]
                last["c0"] = min(last["c0"], row["c0"])
                last["c1"] = max(last["c1"], row["c1"])
                continue
        bands.append(
            {"v0": row["v"], "v1": row["v"], "c0": row["c0"], "c1": row["c1"]}
        )

    # 一様な構造物は「上面」と「下面」の 2 本のエッジに割れる。同じ支持幅なら 1 帯にする。
    merged: list[dict] = []
    for band in bands:
        if merged:
            last = merged[-1]
            if band["v0"] - last["v1"] <= 30 and _overlap(
                (last["c0"], last["c1"]), (band["c0"], band["c1"]), 0.7
            ):
                last["v1"] = band["v1"]
                last["c0"] = min(last["c0"], band["c0"])
                last["c1"] = max(last["c1"], band["c1"])
                continue
        merged.append(dict(band))

    found: list[dict] = []
    for band in merged:
        height_px = band["v1"] - band["v0"] + 1
        span_px = band["c1"] - band["c0"]
        if span_px < min_run_px or height_px > cam.height * OVERHEAD_MAX_HEIGHT_RATIO:
            continue
        # 地平線そのものは障害物ではない（遠すぎて clearance も測れない）。
        if abs((band["v0"] + band["v1"]) / 2 - cam.cy) <= 4:
            continue
        supports = _supports(abs_gx, band, cam)
        bottom = band["v1"]
        item = {
            "top_v": int(band["v0"]),
            "bottom_v": int(bottom),
            "left_u": int(band["c0"]),
            "right_u": int(band["c1"]),
            "height_px": int(height_px),
            "span_px": int(span_px),
            "support_left": supports["left"],
            "support_right": supports["right"],
            "ground_v": supports["ground_v"],
            "clearance_m": None,
            "kind": "unknown",
        }
        if supports["ground_v"] is not None and supports["left"] and supports["right"]:
            item["kind"] = "structure"
            item["clearance_m"] = clearance_m(cam, bottom, supports["ground_v"])
        elif height_px <= 4:
            item["kind"] = "wire_like"
        found.append(item)

    structures = [f for f in found if f["kind"] == "structure"]
    overlaps = [f for f in found if f["kind"] != "structure"]
    clearances = [f["clearance_m"] for f in structures if f["clearance_m"] is not None]
    return {
        "structures": structures,
        "unresolved": overlaps,
        "min_clearance_m": round(min(clearances), 2) if clearances else None,
        "obstacle_present": bool(structures) or bool(overlaps),
    }


def _max2d(values: np.ndarray, radius: int = 2) -> np.ndarray:
    pad = np.pad(values.astype(np.float32), radius, mode="edge")
    stacked = [
        pad[dy : dy + values.shape[0], dx : dx + values.shape[1]]
        for dy in range(2 * radius + 1)
        for dx in range(2 * radius + 1)
    ]
    return np.stack(stacked).max(axis=0)


def detect_wires(cam: Camera, rgb: np.ndarray) -> dict:
    """電線の有無だけ。地面に接しないので clearance は出さない。"""
    gray = luma(rgb)
    f = rgb.astype(np.float32) / 255.0
    rows = np.arange(cam.height)[:, None]
    sky = (
        (rows < cam.cy - 6)
        & (gray > 110)
        & (f[..., 2] >= f[..., 0])  # 空は青転び
    )
    local_max = _max2d(gray, 2)
    thin_dark = sky & ((local_max - gray) > WIRE_DARK_CONTRAST_MIN) & (gray < 165)
    horizontal = 0
    for row in range(cam.height):
        if not thin_dark[row].any():
            continue
        best = 0
        run = 0
        for value in thin_dark[row]:
            run = run + 1 if value else 0
            best = max(best, run)
        if best >= WIRE_MIN_RUN_PX:
            horizontal += 1
    ratio = float(thin_dark.sum()) / max(1, int(sky.sum()))
    return {
        "present": horizontal >= 3,
        "rows": horizontal,
        "pixel_ratio": round(ratio, 3),
        "clearance_m": None,
        "note": "電線は地面に接しないため高さは測れない",
    }


def _overlap(a: tuple[int, int], b: tuple[int, int], ratio: float) -> bool:
    lo = max(a[0], b[0])
    hi = min(a[1], b[1])
    if hi < lo:
        return False
    shorter = min(a[1] - a[0], b[1] - b[0]) + 1
    return (hi - lo + 1) >= shorter * ratio


def _supports(abs_gx: np.ndarray, band: dict, cam: Camera) -> dict:
    """帯の両端直下に鉛直エッジが伸びているか。接地行も返す。"""
    v_start = band["v1"] + 1
    v_end = int(cam.height * 0.88)
    if v_end - v_start < 10:
        return {"left": False, "right": False, "ground_v": None}

    def _probe(column: int, side: str) -> tuple[bool, int | None]:
        # 帯の端から支持物の鉛直エッジまで数 px ずれる。近傍で最良の列を探す。
        if side == "left":
            lo, hi = max(0, column - 10), min(cam.width, column + 3)
        else:
            lo, hi = max(0, column - 2), min(cam.width, column + 11)
        if hi - lo < 2:
            return False, None
        counts = (
            abs_gx[v_start:v_end, lo:hi] > OVERHEAD_EDGE_GRADIENT_MIN
        ).sum(axis=0)
        if int(counts.max()) < 12:
            return False, None
        best = lo + int(counts.argmax())
        strong_rows = np.where(
            abs_gx[v_start:v_end, best] > OVERHEAD_EDGE_GRADIENT_MIN
        )[0]
        continuous = strong_rows.size >= 0.25 * (v_end - v_start)
        ground = int(v_start + strong_rows.max())
        return continuous, ground

    left_ok, left_ground = _probe(band["c0"], "left")
    right_ok, right_ground = _probe(band["c1"], "right")
    grounds = [g for g in (left_ground, right_ground) if g is not None]
    return {
        "left": left_ok,
        "right": right_ok,
        "ground_v": max(grounds) if (left_ok and right_ok and grounds) else None,
    }


# ---------------------------------------------------------------- まとめ


def analyze(
    cam: Camera,
    rgb: np.ndarray,
    *,
    use_lines: bool = True,
    prefer: str = "median",
) -> dict:
    """1 枚分。数値は推定。根拠（samples/bands）も返す。"""
    bev = to_bev(cam, rgb)
    width = estimate_width(bev, use_lines=use_lines, prefer=prefer)
    overhead = detect_overhead(cam, rgb)
    overhead["wires"] = detect_wires(cam, rgb)
    if overhead["wires"]["present"] and overhead.get("min_clearance_m") is None:
        overhead["note"] = "頭上に細い線状物（電線）あり。高さ不明"
    return {
        "camera": {
            "width": cam.width,
            "height": cam.height,
            "fov_deg": cam.fov_deg,
            "camera_height_m": cam.camera_height_m,
            "focal_px": round(cam.f, 2),
        },
        "width": width,
        "overhead": overhead,
        "bev": bev,
    }
