"""值班排帘的核心规划算法（不依赖 Flask，可独立测试）。

问题
----
给定所选挂位在 ``[now, t_end]`` 内余下的全部直晒时段，安排帘的合/开，使得：

* 所有剩余直晒时段都被“合帘”覆盖（纸本展品不挨晒）；
* 新发生的合帘次数不超过剩余额度（本班上限 − 已用次数）；
* 每次开帘后至少间隔 ``min_open`` 才能再次合帘；
  班首的初始开态除外——班从首测点开始、帘已开、可立即合帘；
* 在上述约束下**剩余合帘总时长最短**（没晒到时尽量留自然光）。

结构
----
先把直晒时段按 ``min_open`` 归并成“块”：块内相邻时段间隔 < min_open，
开了也来不及再合，必须留在同一段合帘里；块间间隔 ≥ min_open，可以拆分。
每多拆一处，合帘总时长就省下该间隔，但要多用一次合帘；次数不够时，
优先合并**间隔最小**的块间边界（贪心即最优：各边界省下的时长互相独立，
且段数越多总时长越短，所以段数取次数允许的最大值）。

当前帘已合时，首段可以“继续保持合帘”（不消耗次数，代价是首段从 now 算起），
也可以“先开帘透光、到点再合”（要求间隔 ≥ min_open，消耗 1 次）；两种方案
都算一遍，取总时长更短者（并列时取耗次数更少者）。
"""

from __future__ import annotations

from typing import Any, Sequence

from .geom import format_clock, format_duration, merge_intervals

# 时间比较容差（秒）：与 geom 的时段容差保持一致量级。
EPS = 1e-6


def _round_intervals(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(round(s, 6), round(e, 6)) for s, e in intervals]


def plan_curtain(
    *,
    sun_intervals: Sequence[tuple[float, float]],
    now: float,
    t_end: float,
    closed_now: bool,
    last_open_t: float | None,
    min_open: float,
    closes_remaining: int,
) -> dict[str, Any]:
    """生成剩余班次的排帘方案。

    Parameters
    ----------
    sun_intervals:
        所选挂位的全部直晒时段 ``(start, end)``（秒），可未合并、可超出
        ``[now, t_end]``，函数内会裁剪并合并。
    now / t_end:
        当前时刻与末测点时刻（秒），要求 ``now <= t_end``。
    closed_now:
        当前（now 时刻）帘是否处于合态（由实际开合记录推出）。
    last_open_t:
        最近一次实际开帘时刻；``None`` 表示自班首以来一直是初始开态
        （按题面“帘已开，可立即合帘”，不受 min_open 限制）。
    min_open:
        开帘后至少多少秒才能再合帘。
    closes_remaining:
        本班剩余合帘次数（上限 − 已用，调用方已 clamp 到 ≥ 0）。

    Returns
    -------
    dict
        ``feasible=True`` 时含 ``actions``（开合动作序列）、``closed_intervals``、
        ``total_closed_seconds``、``closes_planned`` 等；否则 ``conflicts``
        列出排不出的原因。
    """
    now = float(now)
    t_end = float(t_end)
    min_open = max(0.0, float(min_open))
    closes_remaining = max(0, int(closes_remaining))

    # 1) 裁剪到 [now, t_end] 并合并，得到“余下的所有直晒”。
    clipped = [
        (max(s, now), min(e, t_end))
        for s, e in sun_intervals
        if e > now + EPS and s < t_end - EPS
    ]
    merged = [(s, e) for s, e in merge_intervals(clipped) if e - s > EPS]

    base: dict[str, Any] = {
        "now": round(now, 6),
        "t_end": round(t_end, 6),
        "assumed_state_at_now": "closed" if closed_now else "open",
        "sun_intervals": _round_intervals(merged),
    }

    # 2) 没有剩余直晒：无需合帘；若帘正合着，立即开帘透光。
    if not merged:
        actions: list[dict[str, Any]] = []
        if closed_now:
            actions.append(
                {"t": round(now, 6), "action": "open", "note": "余下班次无直晒，立即开帘透光"}
            )
        return {
            **base,
            "feasible": True,
            "conflicts": [],
            "mode": "none",
            "actions": actions,
            "closed_intervals": [],
            "total_closed_seconds": 0.0,
            "closes_planned": 0,
            "blocks": [],
        }

    # 3) 按 min_open 归并成块：块内间隔 < min_open 的必须留在同一段合帘里。
    blocks = merge_intervals(merged, merge_gap=max(0.0, min_open - EPS))
    n = len(blocks)
    block_lens = [e - s for s, e in blocks]
    gaps = [blocks[i + 1][0] - blocks[i][1] for i in range(n - 1)]

    # 4) 当前为开态时，首次合帘不得早于“最近开帘 + min_open”。
    if not closed_now:
        earliest_close = now if last_open_t is None else max(now, last_open_t + min_open)
        if blocks[0][0] < earliest_close - EPS:
            conflict = (
                f"开帘后至少 {format_duration(min_open)} 才能再合帘："
                f"最近开帘于 {format_clock(last_open_t)}，"
                f"最早 {format_clock(earliest_close)} 才能合帘，"
                f"但 {format_clock(blocks[0][0])} 起有直晒无法覆盖"
            )
            return {
                **base,
                "feasible": False,
                "conflict_kind": "min_open",
                "conflicts": [conflict],
                "blocks": _round_intervals(blocks),
            }

    # 5) 候选方案：K 为合帘段数；段内合并最小的 n-K 个块间间隔。
    def closed_time_for(k: int) -> float:
        merge_count = n - k
        extra = sum(sorted(gaps)[:merge_count]) if merge_count > 0 else 0.0
        return sum(block_lens) + extra

    options: list[tuple[float, int, int, str]] = []  # (总时长, 新合帘次数, K, 模式)

    # 方案 A（仅当前已合）：保持合帘直到首段结束，首段不耗次数，
    # 代价是合帘从 now 算起（多合 blocks[0].start - now）。
    if closed_now:
        k = min(n, closes_remaining + 1)
        if k >= 1:
            ct = closed_time_for(k) + (blocks[0][0] - now)
            options.append((ct, k - 1, k, "continue"))

    # 方案 B：首段从 blocks[0].start 开始合（当前已合时需先开帘，
    # 要求 now 到首块起点够 min_open；当前为开态时第 4 步已校验最早可合时刻）。
    fresh_ok = True
    if closed_now and blocks[0][0] - now < min_open - EPS:
        fresh_ok = False
    if fresh_ok:
        k = min(n, closes_remaining)
        if k >= 1:
            options.append((closed_time_for(k), k, k, "fresh"))

    if not options:
        return {
            **base,
            "feasible": False,
            "conflict_kind": "quota",
            "conflicts": [
                f"剩余合帘次数不足：余下 {len(merged)} 段直晒至少需要 1 次合帘，"
                f"但本班剩余次数为 {closes_remaining}"
            ],
            "blocks": _round_intervals(blocks),
        }

    # 总时长最短优先，并列时耗次数少优先（给后续续排多留额度）。
    options.sort(key=lambda o: (round(o[0], 6), o[1]))
    best_time, best_closes, best_k, mode = options[0]

    # 6) 按选定的 K 切块：合并间隔最小的 n-K 个边界。
    merge_count = n - best_k
    keep_merged = set(sorted(range(n - 1), key=lambda i: gaps[i])[:merge_count])
    groups: list[tuple[float, float]] = []
    gs, ge = blocks[0]
    for i in range(n - 1):
        if i in keep_merged:
            ge = blocks[i + 1][1]
        else:
            groups.append((gs, ge))
            gs, ge = blocks[i + 1]
    groups.append((gs, ge))

    # 7) 生成合帘区间与开合动作序列。
    if mode == "continue":
        intervals = [(now, groups[0][1])] + groups[1:]
    else:
        intervals = list(groups)

    actions = []
    if mode == "fresh" and closed_now:
        actions.append(
            {
                "t": round(now, 6),
                "action": "open",
                "note": "立即开帘透光（满足开帘间隔后再合）",
            }
        )
    for idx, (cs, ce) in enumerate(intervals):
        if mode == "fresh" or idx > 0:
            actions.append(
                {
                    "t": round(cs, 6),
                    "action": "close",
                    "note": "立即合帘挡晒" if cs <= now + EPS else "合帘挡晒",
                }
            )
        is_last = idx == len(intervals) - 1
        note = "开帘透光"
        if is_last and ce >= t_end - EPS:
            note = "班末开帘（末测点）"
        elif is_last:
            note = "开帘透光（此后无直晒）"
        actions.append({"t": round(ce, 6), "action": "open", "note": note})

    return {
        **base,
        "feasible": True,
        "conflicts": [],
        "mode": mode,
        "actions": actions,
        "closed_intervals": _round_intervals(intervals),
        "total_closed_seconds": round(best_time, 6),
        "closes_planned": best_closes,
        "blocks": _round_intervals(blocks),
    }


def derive_curtain_state(
    events: Sequence[dict[str, Any]], now: float
) -> dict[str, Any]:
    """由实际开合记录推出 now 时刻的帘态。

    只统计 ``t <= now`` 的记录（晚于 now 的“未来”记录不参与，留作数据异常
    排查）。班首无记录时为初始开态（``last_open_t=None``，可立即合帘）。
    """
    closed = False
    last_open: float | None = None
    used_closes = 0
    counted = 0
    for e in events:
        if float(e["t"]) > now + EPS:
            continue
        counted += 1
        if e["action"] == "close":
            closed = True
            used_closes += 1
        else:
            closed = False
            last_open = float(e["t"])
    return {
        "closed_now": closed,
        "last_open_t": last_open,
        "used_closes": used_closes,
        "events_counted": counted,
    }
