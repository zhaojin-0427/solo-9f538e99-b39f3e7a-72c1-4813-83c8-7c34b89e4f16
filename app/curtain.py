"""帘控排表核心引擎（不依赖 Flask / SQLite，可独立测试）。

业务模型
--------
* 展墙只有一套帘（窗帘），状态二值：**开帘**（自然光进入）/ **合帘**（遮挡直晒）。
* 要保护的是值班员在展墙页勾选的若干条**已登记挂位**；任一挂位处于直晒时，
  帘必须处于合帘状态。因此“必须遮挡的时间”是所选挂位直晒时段的**并集**
  （用 :func:`app.geom.merge_intervals` 合并相交/相接段）。
* 目标：在满足下列约束的前提下，让**剩余合帘总时长最短**——没晒到的时间尽量开帘。
* 约束：
  1. 本班合帘次数有上限 ``max_closes``；值班员已记录的实际合帘次数 ``used_closes``
     照扣，新排表只能再用 ``K = max_closes - used_closes`` 次；
  2. 一次开帘之后，至少经过 ``min_open_gap`` 秒才能再次合帘（开→合冷却）；
  3. 班从首测点 ``t_first`` 开始，初始帘已开，**第一次合帘可立即进行**，
     不受冷却约束（无任何实际记录时按此初始态处理）；
  4. 排表锚点为值班员填写的“当前时刻” ``now``：只安排 ``[now, t_last]`` 的剩余部分，
     之前的实际开合以事件记录为准。

求解方法
--------
把裁剪到剩余区间后的并集直晒段记为有序、互不相交的片段 ``P[0..m-1]``。
一个合帘块覆盖若干**连续**片段（块内始终合帘），块成本 = 块结束 - 块开始
（即该块的合帘时长）；把相邻片段拆成两个块，相比合并成一个块，可少合帘
“两段之间的间隙”这么久，但多消耗 1 次合帘，且拆分边界要求
``下一段起点 - 上一段终点 >= min_open_gap``。

对“已实际合帘（当前帘态为合）”的续排，最前面的片段可由**正在进行的实际合帘块**
免费延续覆盖（该次合帘已计入 used_closes），也可选择在 ``now`` 立即开帘采光。
对剩余片段做一个 ``O(K·m²)`` 的分组动态规划（记录父指针以重建动作序列），
枚举实际合帘前缀长度取全局最优；并用独立的 :func:`validate_plan` 复核覆盖、
次数与冷却约束。任何无法满足的情形都抛出 :class:`ScheduleConflict`，
携带结构化冲突原因供 API 转成 409 与页面提示。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from .geom import (
    TIME_EPS,
    format_clock,
    format_duration,
    merge_intervals,
)

#: 时间比较容差（秒），与 geom 的浮点噪声口径一致。
SCHED_EPS = 1e-6
#: 合帘次数的服务端硬上限（防止异常大参数导致 DP 膨胀）。
MAX_CLOSES_LIMIT = 500
#: 冷却时长上限（秒，7 天）。
MAX_GAP_SECONDS = 7 * 24 * 3600.0

OPEN = "open"
CLOSE = "close"

#: 推导得到的当前帘态（与事件动作 kind 区分：合帘后的状态是 closed）。
STATE_OPEN = "open"
STATE_CLOSED = "closed"

# 冲突代码（API/前端按 code 做差异化展示）。
CONF_BUDGET_EXCEEDED = "BUDGET_EXCEEDED"          # 已用次数超过本班上限
CONF_NO_CLOSE_BUDGET = "NO_CLOSE_BUDGET"          # 剩余次数为 0 但仍有直晒
CONF_COOLDOWN_FIRST_CLOSE = "COOLDOWN_FIRST_CLOSE"  # 最近开帘冷却内无法首次合帘
CONF_UNSOLVABLE = "UNSOLVABLE"                    # 兜底：DP 未找到可行分组


class ScheduleConflict(Exception):
    """排不出表：携带一条或多条结构化冲突原因。"""

    def __init__(self, conflicts: list[dict[str, Any]]):
        self.conflicts = conflicts
        messages = [c.get("message", "") for c in conflicts]
        super().__init__("；".join(m for m in messages if m))

    def to_body(self) -> dict[str, Any]:
        return {
            "code": "SCHEDULE_CONFLICT",
            "error": "排表冲突：" + "；".join(c.get("message", "") for c in self.conflicts),
            "conflicts": self.conflicts,
        }


# --------------------------------------------------------------------------- #
# 实际帘态推导
# --------------------------------------------------------------------------- #


@dataclass
class ActualState:
    """由实际开合记录按时序推导出的排表锚点状态。"""

    state: str = OPEN                 # ``open`` / ``closed``：当前（now 时刻）帘态
    used_closes: int = 0              # 记录中 close 事件条数（已用合帘次数）
    event_count: int = 0
    last_event_id: int | None = None
    last_open_t: float | None = None  # 最近一次实际开帘时刻
    last_close_t: float | None = None  # 最近一次实际合帘时刻

    @property
    def has_events(self) -> bool:
        return self.event_count > 0


def derive_actual(
    events: Sequence[dict[str, Any]], as_of: float | None = None
) -> ActualState:
    """按 ``(t, id)`` 时序扫描实际事件，推导排表锚点时刻的帘态与已用次数。

    * ``as_of`` 给定时（排表的“当前时刻”），只统计 ``t <= as_of`` 的记录——
      排表只应依据当前时刻之前已经发生的实际开合；晚于 ``now`` 的记录属于
      时间轴上的后续事实，不参与本次续排锚点（但仍保留在流水与依据指纹中）。
    * 事件允许重复记录同一动作（值班员补记/误记）：最后一个动作决定帘态，
      每条 ``close`` 都照扣一次合帘次数（题面“已用次数照扣”）。
    """
    st = ActualState()
    ordered = sorted(events, key=lambda e: (float(e["t"]), int(e.get("id") or 0)))
    if as_of is not None:
        ordered = [e for e in ordered if float(e["t"]) <= float(as_of) + SCHED_EPS]
    for e in ordered:
        kind = e["kind"]
        t = float(e["t"])
        st.event_count += 1
        st.last_event_id = int(e["id"]) if e.get("id") is not None else st.last_event_id
        if kind == CLOSE:
            st.state = STATE_CLOSED
            st.used_closes += 1
            st.last_close_t = t
        elif kind == OPEN:
            st.state = STATE_OPEN
            st.last_open_t = t
        else:  # 防御：持久层已 CHECK，正常不会到这里
            raise ValueError(f"未知帘控动作类型：{kind!r}")
    return st


def events_signature(events: Sequence[dict[str, Any]]) -> str:
    """开合记录的确定性指纹（用于“依据是否变化”核对）。"""
    import hashlib

    lines = [
        f"{int(e.get('id') or 0)}:{e['kind']}:{float(e['t']):.6f}"
        for e in sorted(events, key=lambda e: (float(e["t"]), int(e.get("id") or 0)))
    ]
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 时段工具
# --------------------------------------------------------------------------- #


def union_demand(period_lists: Sequence[Sequence[dict[str, Any]]]) -> list[tuple[float, float]]:
    """把多个挂位的直晒时段（geom.analyze 的 periods）取并集并合并。"""
    raw: list[tuple[float, float]] = []
    for periods in period_lists:
        for p in periods:
            raw.append((float(p["start"]), float(p["end"])))
    return merge_intervals(raw)


def clip_intervals(
    intervals: Sequence[tuple[float, float]], lo: float, hi: float
) -> list[tuple[float, float]]:
    """把时段裁剪到 ``[lo, hi]``，丢弃退化片段。"""
    out: list[tuple[float, float]] = []
    for a, b in intervals:
        s = max(float(a), lo)
        e = min(float(b), hi)
        if e - s > TIME_EPS:
            out.append((s, e))
    return out


def _iv_dict(a: float, b: float) -> dict[str, Any]:
    return {
        "start": round(a, 6),
        "end": round(b, 6),
        "start_label": format_clock(a),
        "end_label": format_clock(b),
        "duration": round(b - a, 6),
        "duration_label": format_duration(b - a),
    }


# --------------------------------------------------------------------------- #
# 分组动态规划
# --------------------------------------------------------------------------- #


def _best_partition(
    pieces: Sequence[tuple[float, float]],
    budget: int,
    gap: float,
    *,
    anchor_open: float | None,
    anchor_cooldown: bool,
    start: int = 0,
) -> tuple[float, list[tuple[int, int]]] | None:
    """把 ``pieces[start:]`` 分成至多 ``budget`` 个连续块，求最小合帘时长。

    每块 ``[i, j]``（片段下标闭区间）对应一次合帘：close 在 ``pieces[i][0]``，
    open 在 ``pieces[j][1]``，成本 ``pieces[j][1] - pieces[i][0]``。

    冷却：
    * 第一块若 ``anchor_cooldown``，其 close 时刻 ``pieces[start][0]`` 必须
      >= ``anchor_open + gap``；
    * 相邻两块的拆分边界（上一块在片段 j-1 结束、下一块从片段 j 开始）要求
      ``pieces[j][0] - pieces[j-1][1] >= gap``。

    返回 ``(最小成本, 块列表 [(i, j), ...])``；无解返回 None。
    """
    m = len(pieces)
    if start > m:
        return None
    suffix_len = m - start
    if suffix_len == 0:
        return 0.0, []
    budget = max(0, min(budget, suffix_len))
    if budget == 0:
        return None

    # dp[k][i] = 覆盖 pieces[start:i] 恰好 k 块的 (成本, 末块起点 j)。
    # i 为全局片段下标（exclusive 右端）。
    INF = float("inf")
    dp: list[list[tuple[float, int] | None]] = [
        [None] * (m + 1) for _ in range(budget + 1)
    ]
    dp[0][start] = (0.0, -1)

    for k in range(1, budget + 1):
        for i in range(start + 1, m + 1):
            best: tuple[float, int] | None = None
            # 末块覆盖 [j, i-1]
            for j in range(start, i):
                prev = dp[k - 1][j] if j >= start else None
                if prev is None:
                    continue
                # 冷却约束：末块与其前一块/外部锚点之间的开→合间隔。
                if j == start:
                    if anchor_cooldown:
                        if anchor_open is None:
                            continue
                        if pieces[j][0] - anchor_open < gap - SCHED_EPS:
                            continue
                else:
                    if pieces[j][0] - pieces[j - 1][1] < gap - SCHED_EPS:
                        continue
                cost = prev[0] + (pieces[i - 1][1] - pieces[j][0])
                if best is None or cost < best[0] - SCHED_EPS:
                    best = (cost, j)
            dp[k][i] = best

    # 在 k=1..budget 中选成本最小；同成本优先块数少（动作更少、更省次数）。
    chosen: tuple[float, int, int] | None = None  # (cost, k, i=m)
    for k in range(1, budget + 1):
        cell = dp[k][m]
        if cell is None:
            continue
        cost = cell[0]
        key = (round(cost, 6), k)
        if chosen is None or key < (round(chosen[0], 6), chosen[1]):
            chosen = (cost, k, m)
    if chosen is None:
        return None

    # 父指针重建。
    groups: list[tuple[int, int]] = []
    k = chosen[1]
    i = m
    while k > 0:
        cell = dp[k][i]
        assert cell is not None
        j = cell[1]
        groups.append((j, i - 1))
        i = j
        k -= 1
    groups.reverse()
    return chosen[0], groups


# --------------------------------------------------------------------------- #
# 主求解
# --------------------------------------------------------------------------- #


@dataclass
class PlanRequest:
    demand: list[tuple[float, float]]      # 所选挂位并集直晒（首末测点范围内）
    now: float
    t_first: float
    t_last: float
    max_closes: int
    min_open_gap: float
    actual: ActualState = field(default_factory=ActualState)
    position_names: Sequence[dict[str, Any]] = field(default_factory=list)
    protected_periods: Sequence[dict[str, Any]] = field(default_factory=list)
    # protected_periods: [{"id","name","periods":[...]}]


def _conflict(code: str, message: str, **details: Any) -> ScheduleConflict:
    return ScheduleConflict([{"code": code, "message": message, "details": details}])


def solve_schedule(req: PlanRequest) -> dict[str, Any]:
    """生成最优帘控排表；不可行时抛 :class:`ScheduleConflict`。"""
    now = float(req.now)
    t_first = float(req.t_first)
    t_last = float(req.t_last)
    gap = float(req.min_open_gap)
    max_closes = int(req.max_closes)
    actual = req.actual

    # ---- 参数级防御（路由层已校验，这里再兜底） ---------------------------
    if not (0 <= max_closes <= MAX_CLOSES_LIMIT):
        raise _conflict(
            "INVALID_PARAM",
            f"本班最多合帘次数须为 0–{MAX_CLOSES_LIMIT} 的整数，收到 {max_closes}。",
            max_closes=max_closes,
        )
    if not (0.0 <= gap <= MAX_GAP_SECONDS):
        raise _conflict(
            "INVALID_PARAM",
            f"开帘间隔须在 0–{MAX_GAP_SECONDS // 3600} 小时之间，收到 {gap} 秒。",
            min_open_gap=gap,
        )
    if now < t_first - SCHED_EPS or now > t_last + SCHED_EPS:
        raise _conflict(
            "INVALID_PARAM",
            f"当前时刻 {format_clock(now)} 不在测点区间 "
            f"{format_clock(t_first)}–{format_clock(t_last)} 内。",
            now=now, t_first=t_first, t_last=t_last,
        )

    if actual.used_closes > max_closes:
        raise _conflict(
            CONF_BUDGET_EXCEEDED,
            f"本班已记录实际合帘 {actual.used_closes} 次，超过最多 {max_closes} 次的上限"
            f"（超出 {actual.used_closes - max_closes} 次）；已用次数照扣后没有剩余次数，"
            "请核对实际开合记录或上调本班次数上限。",
            used_closes=actual.used_closes, max_closes=max_closes,
            exceeded=actual.used_closes - max_closes,
        )
    budget = max_closes - actual.used_closes

    # 剩余需要遮挡的直晒片段（裁剪到 [now, t_last]）。
    pieces = clip_intervals(req.demand, now, t_last)
    demand_echo = [_iv_dict(a, b) for a, b in pieces]
    demand_seconds = round(sum(b - a for a, b in pieces), 6)

    result: dict[str, Any] = {
        "feasible": True,
        "demand": demand_echo,
        "protected": list(req.protected_periods),
        "blocks": [],
        "actions": [],
        "derived": {
            "state": actual.state,
            "has_events": actual.has_events,
            "used_closes": actual.used_closes,
            "event_count": actual.event_count,
            "last_open_t": actual.last_open_t,
            "last_open_label": format_clock(actual.last_open_t) if actual.last_open_t is not None else None,
            "last_close_t": actual.last_close_t,
            "last_close_label": format_clock(actual.last_close_t) if actual.last_close_t is not None else None,
        },
        "params": {
            "now": round(now, 6),
            "now_label": format_clock(now),
            "max_closes": max_closes,
            "min_open_gap": gap,
            "min_open_gap_label": format_duration(gap) if gap > 0 else "0 秒（无冷却）",
        },
    }

    # ---- 没有剩余直晒：无需合帘，全部留自然光 -----------------------------
    if not pieces:
        result["summary"] = _summary(
            total_closed=0.0, planned_closes=0, budget=budget,
            demand_seconds=0.0, pieces=pieces, groups=[],
            extra=0.0,
        )
        result["message"] = (
            "当前时刻到末测点之间，所选挂位没有需要遮挡的直晒，无需合帘，"
            "帘保持开位以尽量保留自然光。"
        )
        return result

    m = len(pieces)

    # ================= 情形一：当前帘态为开（含无记录的初始开态） ==========
    if actual.state == OPEN:
        if budget == 0:
            raise _conflict(
                CONF_NO_CLOSE_BUDGET,
                f"本班合帘次数已用完：上限 {max_closes} 次，已记录实际合帘 "
                f"{actual.used_closes} 次；但当前时刻后所选挂位仍有 {m} 段直晒"
                f"（合计 {format_duration(demand_seconds)}），至少需要再合帘才能遮挡。"
                "请上调“本班最多合帘次数”，或核对/补记开合记录后续排。",
                max_closes=max_closes, used_closes=actual.used_closes,
                demand_count=m, demand_seconds=demand_seconds,
            )

        if actual.has_events and actual.last_open_t is not None:
            # 有实际开帘记录：第一次计划合帘受开→合冷却约束。
            anchor_open = actual.last_open_t
            anchor_cooldown = True
            if pieces[0][0] - anchor_open < gap - SCHED_EPS:
                earliest = anchor_open + gap
                raise _conflict(
                    CONF_COOLDOWN_FIRST_CLOSE,
                    f"最近一次实际开帘在 {format_clock(anchor_open)}，按“开帘后至少 "
                    f"{format_duration(gap)} 才能再合帘”，最早 {format_clock(earliest)} "
                    f"才允许再次合帘；但当前时刻 {format_clock(now)} 之后的剩余直晒从 "
                    f"{format_clock(pieces[0][0])} 就开始，冷却窗口内有 "
                    f"{format_duration(max(0.0, pieces[0][0] - anchor_open))} 的直晒无法遮挡。"
                    "冲突原因：开帘冷却约束与直晒起始时刻矛盾。可核对最近开帘记录、"
                    "调小最小间隔，或把当前时刻推进到冷却结束后再续排（冷却窗内已过的"
                    "直晒只能靠当时的实际开合记录说明）。",
                    last_open_t=round(anchor_open, 6),
                    earliest_close_t=round(earliest, 6),
                    demand_start_t=round(pieces[0][0], 6),
                    now_t=round(now, 6),
                    gap_required=gap,
                    shortfall_seconds=round(max(0.0, earliest - pieces[0][0]), 6),
                )
        else:
            # 班初始帘已开、可立即合帘：第一块不受冷却限制。
            anchor_open = None
            anchor_cooldown = False

        solved = _best_partition(
            pieces, budget, gap,
            anchor_open=anchor_open, anchor_cooldown=anchor_cooldown, start=0,
        )
        if solved is None:
            raise _conflict(
                CONF_UNSOLVABLE,
                "在给定合帘次数与开帘间隔约束下找不到可行分组（合并全部直晒段仍失败），"
                "请放宽次数或间隔后重试。",
                budget=budget, gap=gap,
            )
        cost, groups = solved
        blocks, actions = _build_open_case(pieces, groups)
        result["blocks"] = blocks
        result["actions"] = actions
        result["summary"] = _summary(
            total_closed=cost, planned_closes=len(groups), budget=budget,
            demand_seconds=demand_seconds, pieces=pieces, groups=groups,
        )
        _validate_or_raise(
            result, pieces, max_closes=max_closes, used_closes=actual.used_closes,
            gap=gap, mode=OPEN,
        )
        return result

    # ================= 情形二：当前帘态为合（有正在延续的实际合帘块） =====
    # 枚举“由当前实际合帘免费延续覆盖”的前 p 个片段；p=0 表示立即开帘采光。
    now_in_demand = any(a <= now + SCHED_EPS and b > now + SCHED_EPS for a, b in req.demand)
    candidates: list[tuple[float, int, int, float, list[tuple[int, int]], float]] = []
    # 元组：(总成本, 计划块数, p, 主动开帘时刻, 后缀分组, 主动块剩余成本)

    for p in range(0, m + 1):
        if now_in_demand and p == 0:
            continue  # 此刻正晒且帘已合，实际块至少要覆盖第 0 段
        if p == 0:
            active_open_t = now
            active_tail_cost = 0.0
        else:
            active_open_t = pieces[p - 1][1]
            active_tail_cost = max(0.0, active_open_t - now)

        suffix = _best_partition(
            pieces, budget, gap,
            anchor_open=active_open_t, anchor_cooldown=True, start=p,
        )
        if suffix is None:
            continue
        suffix_cost, suffix_groups = suffix
        total_cost = active_tail_cost + suffix_cost
        candidates.append(
            (total_cost, len(suffix_groups), p, active_open_t, suffix_groups, active_tail_cost)
        )

    if not candidates:
        raise _conflict(
            CONF_UNSOLVABLE,
            "当前帘态为合，但在开帘间隔约束下无法安排后续开合；"
            "可选择一直合帘到末测点（无需新增合帘）之外，请核对记录或放宽间隔。",
            budget=budget, gap=gap,
        )

    # 最优：剩余合帘总时长最小；同成本优先新增合帘少、实际块延续片段多（动作少）。
    candidates.sort(key=lambda c: (round(c[0], 6), c[1], -c[2]))
    total_cost, planned_count, p, active_open_t, suffix_groups, active_tail_cost = candidates[0]

    blocks: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    # 正在进行的实际合帘块（展示用真实合帘时刻；目标成本只计 now 之后的尾部）。
    active_close_t = actual.last_close_t if actual.last_close_t is not None else now
    blocks.append(
        {
            "source": "actual_active",
            "start": round(active_close_t, 6),
            "end": round(active_open_t, 6),
            "start_label": format_clock(active_close_t),
            "end_label": format_clock(active_open_t),
            "duration": round(max(0.0, active_open_t - active_close_t), 6),
            "duration_label": format_duration(max(0.0, active_open_t - active_close_t)),
            "remaining_seconds": round(active_tail_cost, 6),
            "remaining_label": format_duration(active_tail_cost),
            "consumes_close": False,
            "covers_pieces": list(range(p)),
        }
    )
    if active_open_t > now + SCHED_EPS:
        actions.append(
            _action(
                OPEN, active_open_t,
                reason=(
                    f"覆盖到第 {p} 段直晒结束（{format_clock(active_open_t)}）后开帘，恢复自然光"
                    if p > 0 else "当前无直晒，立即开帘采光"
                ),
                consumes_close=False,
            )
        )
    else:
        actions.append(
            _action(OPEN, now, reason="当前无需继续合帘，立即开帘留自然光", consumes_close=False)
        )

    # 后缀计划块。
    for gi, (i, j) in enumerate(suffix_groups):
        c_t = pieces[i][0]
        o_t = pieces[j][1]
        blocks.append(
            {
                "source": "planned",
                "start": round(c_t, 6),
                "end": round(o_t, 6),
                "start_label": format_clock(c_t),
                "end_label": format_clock(o_t),
                "duration": round(o_t - c_t, 6),
                "duration_label": format_duration(o_t - c_t),
                "remaining_seconds": round(o_t - c_t, 6),
                "remaining_label": format_duration(o_t - c_t),
                "consumes_close": True,
                "covers_pieces": list(range(i, j + 1)),
            }
        )
        actions.append(
            _action(CLOSE, c_t,
                    reason=f"第 {i + 1}–{j + 1} 段直晒开始/连续覆盖，合帘遮挡",
                    consumes_close=True)
        )
        actions.append(
            _action(OPEN, o_t,
                    reason=f"直晒结束（{format_clock(o_t)}），开帘恢复自然光",
                    consumes_close=False)
        )

    actions.sort(key=lambda a: (a["t"], 0 if a["type"] == CLOSE else 1))
    for idx, a in enumerate(actions, start=1):
        a["seq"] = idx

    result["blocks"] = blocks
    result["actions"] = actions
    result["active_prefix_pieces"] = p
    result["summary"] = _summary(
        total_closed=total_cost, planned_closes=planned_count, budget=budget,
        demand_seconds=demand_seconds, pieces=pieces,
        groups=suffix_groups, active_prefix=p, has_active_block=True,
    )
    _validate_or_raise(
        result, pieces, max_closes=max_closes, used_closes=actual.used_closes,
        gap=gap, mode="closed", active_p=p, active_open_t=active_open_t,
    )
    return result


def _build_open_case(
    pieces: Sequence[tuple[float, float]],
    groups: Sequence[tuple[int, int]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """OPEN 初始/续排态：每个分组都是一个全新的计划合帘块，生成块与动作序列。"""
    blocks: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    for gi, (i, j) in enumerate(groups):
        c_t = pieces[i][0]
        o_t = pieces[j][1]
        blocks.append(
            {
                "source": "planned",
                "start": round(c_t, 6),
                "end": round(o_t, 6),
                "start_label": format_clock(c_t),
                "end_label": format_clock(o_t),
                "duration": round(o_t - c_t, 6),
                "duration_label": format_duration(o_t - c_t),
                "remaining_seconds": round(o_t - c_t, 6),
                "remaining_label": format_duration(o_t - c_t),
                "consumes_close": True,
                "covers_pieces": list(range(i, j + 1)),
            }
        )
        actions.append(
            _action(
                CLOSE, c_t,
                reason=(
                    f"第 {i + 1}–{j + 1} 段直晒连续覆盖，合帘遮挡"
                    if i != j else f"第 {i + 1} 段直晒开始，合帘遮挡"
                ),
                consumes_close=True,
            )
        )
        actions.append(
            _action(OPEN, o_t, reason="直晒结束，开帘恢复自然光", consumes_close=False)
        )
    actions.sort(key=lambda a: (a["t"], 0 if a["type"] == CLOSE else 1))
    for idx, a in enumerate(actions, start=1):
        a["seq"] = idx
    return blocks, actions


# --------------------------------------------------------------------------- #
# 结果组装与独立复核
# --------------------------------------------------------------------------- #


def _action(kind: str, t: float, *, reason: str, consumes_close: bool) -> dict[str, Any]:
    return {
        "type": kind,
        "t": round(t, 6),
        "t_label": format_clock(t),
        "reason": reason,
        "consumes_close": consumes_close,
    }


def _summary(
    *,
    total_closed: float,
    planned_closes: int,
    budget: int,
    demand_seconds: float,
    pieces: Sequence[tuple[float, float]],
    groups: Sequence[tuple[int, int]],
    active_prefix: int = 0,
    has_active_block: bool = False,
    extra: float | None = None,
) -> dict[str, Any]:
    # 理想（无次数/冷却限制、每段单独开合）的合帘时长 = 直晒并集总时长。
    ideal = round(sum(b - a for a, b in pieces), 6)
    # 全程一块（连续合到末段结束）的合帘时长。
    continuous = round(pieces[-1][1] - pieces[0][0], 6) if pieces else 0.0
    if extra is None:
        extra = round(max(0.0, total_closed - ideal), 6)
    return {
        "planned_closes": planned_closes,
        "close_budget_remaining": budget,
        "total_closed_seconds": round(total_closed, 6),
        "total_closed_label": format_duration(total_closed),
        "demand_seconds": ideal,
        "demand_label": format_duration(ideal),
        "continuous_one_block_seconds": continuous,
        "continuous_one_block_label": format_duration(continuous),
        "forced_extra_closed_seconds": extra,
        "forced_extra_closed_label": format_duration(extra),
        "natural_light_saved_seconds": round(max(0.0, continuous - total_closed), 6),
        "natural_light_saved_label": format_duration(max(0.0, continuous - total_closed)),
        "demand_piece_count": len(pieces),
        "block_count": planned_closes + (1 if has_active_block else 0),
    }


def validate_plan(
    result: dict[str, Any],
    pieces: Sequence[tuple[float, float]],
    *,
    max_closes: int,
    used_closes: int,
    gap: float,
    mode: str,
    active_p: int = 0,
    active_open_t: float | None = None,
) -> list[str]:
    """独立复核生成结果：覆盖完整性、次数预算、开→合冷却。返回错误列表（空=通过）。"""
    errors: list[str] = []
    blocks = result.get("blocks", [])

    # 1) 覆盖：每个剩余直晒片段都必须被某个块的闭区间包含。
    cover_intervals: list[tuple[float, float]] = []
    for b in blocks:
        if b.get("source") == "actual_active":
            # 实际块从真实合帘时刻延续到计划开帘时刻。
            cover_intervals.append((float(b["start"]), float(b["end"])))
        else:
            cover_intervals.append((float(b["start"]), float(b["end"])))
    for idx, (s, e) in enumerate(pieces):
        if not any(cs - SCHED_EPS <= s and ce + SCHED_EPS >= e for cs, ce in cover_intervals):
            errors.append(f"直晒片段 {idx + 1} {format_clock(s)}–{format_clock(e)} 未被合帘块覆盖")

    # 2) 次数：计划新增 close 数 <= max_closes - used_closes。
    planned_close = sum(1 for a in result.get("actions", [])
                        if a["type"] == CLOSE and a.get("consumes_close"))
    if planned_close > max_closes - used_closes:
        errors.append(
            f"计划新增合帘 {planned_close} 次超过剩余预算 {max_closes - used_closes} 次"
        )

    # 3) 冷却：按时间排列所有“开→合”相邻转换（含实际最近开帘锚点）。
    transitions: list[tuple[float, float, str]] = []  # (open_t, close_t, 来源)
    if mode == OPEN:
        derived = result.get("derived", {})
        if derived.get("has_events") and derived.get("last_open_t") is not None:
            first_close = next((a["t"] for a in result["actions"] if a["type"] == CLOSE), None)
            if first_close is not None:
                transitions.append((float(derived["last_open_t"]), float(first_close), "实际开帘→首合"))
    else:
        # closed 模式：实际块的计划开帘 → 第一个后缀计划合帘。
        first_suffix_close = next(
            (a["t"] for a in result["actions"] if a["type"] == CLOSE and a.get("consumes_close")),
            None,
        )
        if active_open_t is not None and first_suffix_close is not None:
            transitions.append((float(active_open_t), float(first_suffix_close), "计划开帘→再合"))
    # 计划块之间的开→合。
    plan_blocks = [b for b in blocks if b.get("source") == "planned"]
    for prev, nxt in zip(plan_blocks, plan_blocks[1:]):
        transitions.append((float(prev["end"]), float(nxt["start"]), "计划块间"))
    # closed 模式下若有 active 块且其后第一个计划块，上面的 plan_blocks 相邻不含 active，
    # 已由 transitions 第一条覆盖；但若 active 后无后缀块则无约束。
    for o, c, src in transitions:
        if c - o < gap - SCHED_EPS:
            errors.append(
                f"冷却约束违反（{src}）：开帘 {format_clock(o)} 到合帘 {format_clock(c)} "
                f"仅 {c - o:.1f}s，要求 ≥ {gap:.0f}s"
            )
    return errors


def _validate_or_raise(*args: Any, **kwargs: Any) -> None:
    errors = validate_plan(*args, **kwargs)
    if errors:  # 引擎自身 bug 才会走到；作为断言式防护，避免错误排表入库。
        raise ScheduleConflict([
            {"code": CONF_UNSOLVABLE, "message": "排表结果未通过内部复核：" + "；".join(errors)}
        ])
