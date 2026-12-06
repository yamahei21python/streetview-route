"""地理計算の純粋実装。ネットワーク・外部依存なし。

contracts: docs/CONTRACT.md の U-geo 節。
"""
from __future__ import annotations

import math
from bisect import bisect_right
from typing import Sequence

from streetview_route.domain.types import Point

EARTH_RADIUS_M = 6371008.8


def haversine_m(a: Point, b: Point) -> float:
    """2点間のhaversine距離。単位はメートル。"""
    lat1 = math.radians(a[0])
    lat2 = math.radians(b[0])
    dlat = lat2 - lat1
    dlng = math.radians(b[1] - a[1])
    h = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, h))))


class GeoMathImpl:
    """types.GeoMath の実装。状態を持たない。"""

    # ------------------------------------------------------------ polyline

    def decode_polyline(self, encoded: str) -> list[Point]:
        """Google encoded polyline を (lat, lng) 列へ復号する。"""
        points: list[Point] = []
        if not encoded:
            return points

        index = 0
        lat = 0
        lng = 0
        length = len(encoded)

        while index < length:
            lat_delta, index = self._decode_value(encoded, index)
            lng_delta, index = self._decode_value(encoded, index)
            lat += lat_delta
            lng += lng_delta
            points.append((lat / 1e5, lng / 1e5))

        return points

    @staticmethod
    def _decode_value(encoded: str, index: int) -> tuple[int, int]:
        """zigzag 復号 1 値。5 bit chunk、0x20 以上で継続。"""
        result = 0
        shift = 0
        length = len(encoded)

        while True:
            if index >= length:
                raise ValueError("polyline が途中で終了している")
            char_code = ord(encoded[index]) - 63
            # 有効範囲外の文字は黙って 0 にしない
            if char_code < 0:
                raise ValueError(f"polyline に不正文字: {encoded[index]!r} (index={index})")
            index += 1
            result |= (char_code & 0x1F) << shift
            shift += 5
            if char_code < 0x20:
                break

        # (value << 1) ^ -(value) の逆変換
        delta = ~(result >> 1) if result & 1 else result >> 1
        return delta, index

    # ------------------------------------------------------------ 距離

    def cumulative_distances(self, points: Sequence[Point]) -> list[float]:
        """先頭 0.0、len(points) と同長の沿い距離。"""
        cumulative: list[float] = []
        running = 0.0
        previous: Point | None = None

        for point in points:
            if previous is not None:
                running += self.distance_m(previous, point)
            cumulative.append(running)
            previous = point

        return cumulative

    def distance_m(self, a: Point, b: Point) -> float:
        """haversine。単位はメートル。"""
        return haversine_m(a, b)

    # ------------------------------------------------------------ 方位

    def bearing_deg(self, a: Point, b: Point) -> float:
        """真北基準 0..360 の方位。[0, 360) に正規化する。"""
        lat1 = math.radians(a[0])
        lat2 = math.radians(b[0])
        dlng = math.radians(b[1] - a[1])

        y = math.sin(dlng) * math.cos(lat2)
        x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlng)

        if x == 0.0 and y == 0.0:
            return 0.0

        deg = math.degrees(math.atan2(y, x))
        return (deg + 360.0) % 360.0

    # ------------------------------------------------------------ 補間

    def point_at_distance(
        self, points: Sequence[Point], cumulative: Sequence[float], distance_m: float
    ) -> tuple[Point, float]:
        """沿い距離上の点と進行方位。範囲外は端に clamp。"""
        pts = list(points)
        cum = list(cumulative)

        if len(pts) < 2:
            # 1 点だけでは heading が決まらない。0 に化かさない
            raise ValueError("point_at_distance には 2 点以上が必要")
        if len(cum) != len(pts):
            raise ValueError(
                f"cumulative の長さが points と不一致: {len(cum)} != {len(pts)}"
            )

        total = cum[-1]
        # 先頭の距離が 0 でない呼び方も受ける
        low = cum[0]

        if distance_m <= low:
            return pts[0], self._heading_at(pts, 0, forward=True)
        if distance_m >= total:
            return pts[-1], self._heading_at(pts, len(pts) - 2, forward=False)

        idx = bisect_right(cum, distance_m) - 1
        idx = min(max(idx, 0), len(pts) - 2)

        seg_start = cum[idx]
        seg_len = cum[idx + 1] - seg_start
        if seg_len <= 0.0:
            # 同一点の重複。補間は始点に寄せる
            return pts[idx], self._heading_at(pts, idx, forward=True)

        t = (distance_m - seg_start) / seg_len
        p0 = pts[idx]
        p1 = pts[idx + 1]
        interpolated: Point = (
            p0[0] + (p1[0] - p0[0]) * t,
            p0[1] + (p1[1] - p0[1]) * t,
        )
        return interpolated, self._heading_at(pts, idx, forward=True)

    def _heading_at(self, pts: Sequence[Point], index: int, *, forward: bool) -> float:
        """退化区間（長さ 0）なら隣の区間へずらして方位を取る。"""
        # forward=True なら index->index+1 を優先
        last = len(pts) - 2
        index = min(max(index, 0), last)

        order = [index]
        if forward:
            order.extend(range(index + 1, last + 1))
            order.extend(range(index - 1, -1, -1))
        else:
            order.extend(range(index - 1, -1, -1))
            order.extend(range(index + 1, last + 1))

        for i in order:
            if i < 0 or i > last:
                continue
            if self._same_point(pts[i], pts[i + 1]):
                continue
            return self.bearing_deg(pts[i], pts[i + 1])

        return 0.0

    @staticmethod
    def _same_point(a: Point, b: Point) -> bool:
        return a[0] == b[0] and a[1] == b[1]


# ---------------------------------------------------------------- 線分・投影
# 局所平面近似。基準緯度を引数で受ける（呼び出し元によって基準が違うため）。


def _local_scales(origin_lat: float) -> tuple[float, float]:
    mx = math.cos(math.radians(origin_lat)) * math.pi / 180.0 * EARTH_RADIUS_M
    my = math.pi / 180.0 * EARTH_RADIUS_M
    return mx, my


def point_segment_distance_m(
    point: Point,
    a: Point,
    b: Point,
    *,
    origin_lat: float | None = None,
) -> float:
    """点と線分の距離（m）。origin_lat 省略時は点の緯度を基準にする。"""
    lat0 = point[0] if origin_lat is None else origin_lat
    mx, my = _local_scales(lat0)
    px, py = point[1] * mx, point[0] * my
    ax, ay = a[1] * mx, a[0] * my
    bx, by = b[1] * mx, b[0] * my
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def project_on_polyline(
    point: Point,
    points: Sequence[Point],
    *,
    cumulative: Sequence[float] | None = None,
    origin_lat: float | None = None,
) -> tuple[float, float]:
    """ポリラインへの投影。(ルートからの距離, 沿い距離) を返す。"""
    if len(points) < 2:
        return math.inf, 0.0
    if cumulative is None:
        cumulative = GeoMathImpl().cumulative_distances(points)
    lat0 = points[0][0] if origin_lat is None else origin_lat
    mx, my = _local_scales(lat0)
    px, py = point[1] * mx, point[0] * my
    best_distance = math.inf
    best_along = 0.0
    for i in range(len(points) - 1):
        ax, ay = points[i][1] * mx, points[i][0] * my
        bx, by = points[i + 1][1] * mx, points[i + 1][0] * my
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        if length2 <= 1e-9:
            distance = math.hypot(px - ax, py - ay)
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
            distance = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if distance < best_distance:
            best_distance = distance
            best_along = cumulative[i] + t * (cumulative[i + 1] - cumulative[i])
    return best_distance, best_along
