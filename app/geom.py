"""窗光直晒核对的核心几何与时间计算（不依赖 Flask，可独立测试）。

坐标约定
--------
* 展墙坐标系原点在墙面左上角，x 向右、y 向下，单位与录入一致（约定为 cm）。
* 矩形光斑尺寸固定为 ``spot_width × spot_height``，测点记录的是光斑**左上角**
  在该时刻的坐标 ``(x, y)``。
* 相邻测点之间光斑左上角按匀速直线移动（对时刻做线性插值）；只核对首末测点
  之间的闭区间 ``[t_first, t_last]``。

判定规则
--------
挂位矩形与光斑矩形在某时刻“直晒”当且仅当两者在 x、y 两个方向上都存在
**正长度**的交集（重叠面积 > 0）。仅仅边线重合 / 角点相触（擦边）不算直晒。

实现方式：把每一段相邻测点之间的四个“穿越余量”写成关于段内参数 u∈[0,1]
的线性函数 g(u)=a+b*u，直晒要求四个 g 同时严格为正；求出可行开区间后映射回
时刻，并把相邻段的时段合并。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

# 坐标容差（与录入单位相同，cm 量级）：用于剔除浮点噪声造成的 1e-12 级假重叠。
COORD_EPS = 1e-9
# 时段长度容差（秒）：小于该长度的片段视为退化。
TIME_EPS = 1e-9
# 相邻段端点合并容差（秒）：不同段对同一测点的浮点端点误差通常 < 1e-10。
MERGE_GAP = 1e-6

_CLOCK_RE = re.compile(
    r"^\s*(\d{1,3}):([0-5]?\d)(?::([0-5]?\d)(?:[.](\d{1,6}))?)?\s*$"
)


class TimeParseError(ValueError):
    """时刻字符串无法解析。"""


def parse_time(value: Any) -> float:
    """把时刻输入解析为“秒”（浮点）。

    支持：
    * 数字（int/float）：直接视为秒数（例如 32400 表示 09:00:00）；
    * 字符串 ``HH:MM``、``HH:MM:SS``、``HH:MM:SS.fff``；
    * 纯数字字符串：按秒数处理。
    """
    if isinstance(value, bool):  # bool 是 int 的子类，显式拒绝
        raise TimeParseError(f"非法时刻：{value!r}")
    if isinstance(value, (int, float)):
        v = float(value)
        if not math.isfinite(v):
            raise TimeParseError(f"非法时刻：{value!r}")
        return v
    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise TimeParseError("时刻为空")
        m = _CLOCK_RE.match(s)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2))
            second = int(m.group(3) or 0)
            frac = m.group(4)
            fraction = float(f"0.{frac}") if frac else 0.0
            return hour * 3600.0 + minute * 60.0 + second + fraction
        try:
            v = float(s)
        except ValueError as exc:
            raise TimeParseError(
                f"无法识别的时刻 {value!r}，支持 HH:MM 或 HH:MM:SS，或秒数"
            ) from exc
        if not math.isfinite(v):
            raise TimeParseError(f"非法时刻：{value!r}")
        return v
    raise TimeParseError(f"非法时刻类型：{type(value).__name__}")


def format_clock(t: float | None) -> str:
    """把秒数格式化为 ``HH:MM:SS``（小时不封顶，四舍五入到整秒）。"""
    if t is None or not math.isfinite(t):
        return ""
    total = int(math.floor(abs(t) + 0.5))
    sign = "-" if t < 0 else ""
    hour, rem = divmod(total, 3600)
    minute, second = divmod(rem, 60)
    return f"{sign}{hour:02d}:{minute:02d}:{second:02d}"


def format_duration(seconds: float) -> str:
    """把时长（秒）格式化为中文可读时长。"""
    if seconds is None or not math.isfinite(seconds) or seconds <= TIME_EPS:
        return "0 秒"
    total = int(math.floor(seconds + 0.5))
    if total < 60:
        return f"{total} 秒"
    minute, sec = divmod(total, 60)
    if minute < 60:
        return f"{minute} 分 {sec} 秒"
    hour, minute = divmod(minute, 60)
    return f"{hour} 小时 {minute} 分 {sec} 秒"


@dataclass(frozen=True)
class Rect:
    """轴对齐矩形（左上角 x,y，宽 w、高 h）。"""

    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h


def _segment_sun_interval(
    t0: float,
    x0: float,
    y0: float,
    t1: float,
    x1: float,
    y1: float,
    spot_w: float,
    spot_h: float,
    hang: Rect,
) -> tuple[float, float] | None:
    """计算单个相邻测点段内的直晒时间区间 ``(start_t, end_t)``。

    段内参数 u∈[0,1]，光斑左上角为 ``(x0+dx*u, y0+dy*u)``。
    返回的区间端点是正面积重叠的临界时刻（端点本身为擦边，不计入）。
    """
    dt = t1 - t0
    if dt <= 0:
        return None
    dx = x1 - x0
    dy = y1 - y0

    # 四个严格为正的穿越余量 g(u)=a+b*u：
    #   g1 = 挂位右边 - 光斑左边  （光斑左边必须在挂位右边左侧）
    #   g2 = 光斑右边 - 挂位左边
    #   g3 = 挂位下边 - 光斑上边
    #   g4 = 光斑下边 - 挂位上边
    gaps: Sequence[tuple[float, float]] = (
        (hang.right - x0, -dx),
        (x0 + spot_w - hang.x, dx),
        (hang.bottom - y0, -dy),
        (y0 + spot_h - hang.y, dy),
    )

    lo_u = 0.0
    hi_u = 1.0
    for a, b in gaps:
        if b == 0.0:
            # 该余量在整段恒定：非正（或恰好为 0 的纯擦边）则本段无直晒。
            if a <= COORD_EPS:
                return None
            continue
        root = -a / b
        if b > 0:
            # g 随 u 增大：要求 u > root
            if root > lo_u:
                lo_u = root
        else:
            # g 随 u 减小：要求 u < root
            if root < hi_u:
                hi_u = root

    if lo_u >= hi_u:
        return None

    # 用区间中点核验真实重叠面积为正，剔除浮点退化 / 零宽擦边。
    u_mid = (lo_u + hi_u) * 0.5
    sx = x0 + dx * u_mid
    sy = y0 + dy * u_mid
    overlap_x = min(sx + spot_w, hang.right) - max(sx, hang.x)
    overlap_y = min(sy + spot_h, hang.bottom) - max(sy, hang.y)
    if overlap_x <= COORD_EPS or overlap_y <= COORD_EPS:
        return None

    start_t = t0 + dt * lo_u
    end_t = t0 + dt * hi_u
    if end_t - start_t <= TIME_EPS:
        return None
    return start_t, end_t


def merge_intervals(
    intervals: Iterable[tuple[float, float]],
    merge_gap: float = MERGE_GAP,
) -> list[tuple[float, float]]:
    """合并相交或端点相接（含浮点容差）的时间区间，按起点排序。"""
    ordered = sorted(intervals, key=lambda iv: (iv[0], iv[1]))
    merged: list[list[float]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1] + merge_gap:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [(s, e) for s, e in merged]


def sun_periods(
    points: Sequence[tuple[float, float, float]],
    spot_w: float,
    spot_h: float,
    hang: Rect,
) -> list[dict[str, Any]]:
    """计算挂位在首末测点之间的全部直晒时段。

    Parameters
    ----------
    points:
        按时刻升序的测点列表，每项 ``(t_seconds, x, y)``，至少 2 项。
    spot_w/spot_h:
        矩形光斑宽高。
    hang:
        挂位矩形。

    Returns
    -------
    list[dict]
        每个时段含 ``start/end``（秒）、``start_label/end_label``、
        ``duration``（秒）、``duration_label``，已合并相邻段。
    """
    if len(points) < 2:
        return []
    raw: list[tuple[float, float]] = []
    for i in range(len(points) - 1):
        t0, x0, y0 = points[i]
        t1, x1, y1 = points[i + 1]
        seg = _segment_sun_interval(
            t0, x0, y0, t1, x1, y1, spot_w, spot_h, hang
        )
        if seg is not None:
            raw.append(seg)

    periods: list[dict[str, Any]] = []
    for start, end in merge_intervals(raw):
        duration = end - start
        periods.append(
            {
                "start": round(start, 6),
                "end": round(end, 6),
                "start_label": format_clock(start),
                "end_label": format_clock(end),
                "duration": round(duration, 6),
                "duration_label": format_duration(duration),
            }
        )
    return periods


def analyze(
    points: Sequence[tuple[float, float, float]],
    spot_w: float,
    spot_h: float,
    hang: Rect,
) -> dict[str, Any]:
    """返回完整核对结果（时段列表 + 总时长 + 是否直晒 + 核对范围）。"""
    periods = sun_periods(points, spot_w, spot_h, hang)
    total = round(sum(p["duration"] for p in periods), 6)
    t_first = points[0][0] if points else None
    t_last = points[-1][0] if points else None
    return {
        "periods": periods,
        "total_sun_seconds": total,
        "total_sun_label": format_duration(total),
        "sunlit": total > TIME_EPS,
        "range": {
            "start": t_first,
            "end": t_last,
            "start_label": format_clock(t_first),
            "end_label": format_clock(t_last),
        },
    }


def interpolate_spot(
    points: Sequence[tuple[float, float, float]], t: float
) -> tuple[float, float] | None:
    """按匀速模型求时刻 t 的光斑左上角坐标（供前端动画的服务端同款逻辑参考）。"""
    if not points:
        return None
    if t <= points[0][0]:
        return points[0][1], points[0][2]
    if t >= points[-1][0]:
        return points[-1][1], points[-1][2]
    for i in range(len(points) - 1):
        t0, x0, y0 = points[i]
        t1, x1, y1 = points[i + 1]
        if t0 <= t <= t1:
            u = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
            return x0 + (x1 - x0) * u, y0 + (y1 - y0) * u
    return None


def rect_overlap_positive(
    sx: float, sy: float, spot_w: float, spot_h: float, hang: Rect
) -> bool:
    """判断给定光斑左上角位置与挂位是否正面积相交（擦边返回 False）。"""
    ox = min(sx + spot_w, hang.right) - max(sx, hang.x)
    oy = min(sy + spot_h, hang.bottom) - max(sy, hang.y)
    return ox > COORD_EPS and oy > COORD_EPS
