"""帘控排表引擎单元测试：状态推导、并集裁剪、DP 最优性（含暴力对照）、冲突。

不依赖 Flask / SQLite，可独立运行：
    python3 -m unittest tests.test_curtain -v
"""

import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.geom import Rect, sun_periods  # noqa: E402
from app.curtain import (  # noqa: E402
    STATE_CLOSED,
    STATE_OPEN,
    ActualState,
    PlanRequest,
    ScheduleConflict,
    clip_intervals,
    derive_actual,
    events_signature,
    solve_schedule,
    union_demand,
    validate_plan,
)

T0, T1 = 32400.0, 37200.0  # 09:00 – 10:20（与种子实测同时间轴）

# 帘控演示校正 V3：光斑两次扫过种子 A-01 区域，产生两段分离直晒。
V3_POINTS = [
    (32400.0, 60.0, 60.0),
    (33600.0, 200.0, 200.0),
    (34800.0, 60.0, 60.0),
    (36000.0, 200.0, 200.0),
    (37200.0, 300.0, 220.0),
]
A01 = Rect(280, 180, 100, 70)

V2_POINTS = [
    (32400.0, 10.0, 60.0),
    (33600.0, 70.0, 90.0),
    (34800.0, 130.0, 120.0),
    (36000.0, 190.0, 150.0),
    (37200.0, 250.0, 180.0),
]


def req(**over):
    base = dict(
        demand=[], now=T0, t_first=T0, t_last=T1,
        max_closes=3, min_open_gap=0.0, actual=ActualState(),
    )
    base.update(over)
    return PlanRequest(**base)


def conflict_codes(exc):
    return [c["code"] for c in exc.conflicts]


def brute_force_min_cost(pieces, budget, gap, anchor_open, anchor_cooldown):
    """枚举所有连续分组方案（含块数 <= budget），返回最小可行成本；无解 None。"""
    m = len(pieces)
    best = None
    # cuts: 在边界 i（片段 i-1 与 i 之间）是否拆分；cuts 元组长度 m-1
    for ncuts in range(0, min(budget - 1, m - 1) + 1):
        for cut_positions in itertools.combinations(range(1, m), ncuts):
            cuts = set(cut_positions)
            groups = []
            start = 0
            for i in range(1, m + 1):
                if i == m or i in cuts:
                    groups.append((start, i - 1))
                    start = i
            # 冷却校验
            ok = True
            if anchor_cooldown:
                if pieces[0][0] - anchor_open < gap - 1e-6:
                    ok = False
            for (i, j), (ni, nj) in zip(groups, groups[1:]):
                if pieces[ni][0] - pieces[j][1] < gap - 1e-6:
                    ok = False
            if not ok:
                continue
            cost = sum(pieces[j][1] - pieces[i][0] for i, j in groups)
            if best is None or cost < best - 1e-9:
                best = cost
    return best


class TestActualDerivation(unittest.TestCase):
    def test_empty_is_initial_open(self):
        st = derive_actual([])
        self.assertEqual(st.state, STATE_OPEN)
        self.assertEqual(st.used_closes, 0)
        self.assertFalse(st.has_events)
        self.assertIsNone(st.last_open_t)
        self.assertIsNone(st.last_close_t)

    def test_sequence_state_and_counts(self):
        events = [
            {"id": 1, "kind": "close", "t": 33000.0},
            {"id": 2, "kind": "open", "t": 33100.0},
            {"id": 3, "kind": "close", "t": 34000.0},
        ]
        st = derive_actual(events)
        self.assertEqual(st.state, STATE_CLOSED)
        self.assertEqual(st.used_closes, 2)
        self.assertEqual(st.last_open_t, 33100.0)
        self.assertEqual(st.last_close_t, 34000.0)
        self.assertEqual(st.event_count, 3)

    def test_out_of_order_ids_sorted_by_time(self):
        events = [
            {"id": 3, "kind": "close", "t": 35000.0},
            {"id": 1, "kind": "open", "t": 33000.0},
            {"id": 2, "kind": "close", "t": 34000.0},
        ]
        st = derive_actual(events)
        self.assertEqual(st.state, STATE_CLOSED)
        self.assertEqual(st.last_close_t, 35000.0)
        self.assertEqual(st.used_closes, 2)

    def test_signature_changes_with_records(self):
        e1 = [{"id": 1, "kind": "close", "t": 34000.0}]
        e2 = [{"id": 1, "kind": "close", "t": 34000.0}]
        e3 = e1 + [{"id": 2, "kind": "open", "t": 35000.0}]
        self.assertEqual(events_signature(e1), events_signature(e2))
        self.assertNotEqual(events_signature(e1), events_signature(e3))


class TestDemandHelpers(unittest.TestCase):
    def test_union_merges_overlapping_and_touching(self):
        demand = union_demand([
            [{"start": 100.0, "end": 200.0}],
            [{"start": 150.0, "end": 250.0}],
            [{"start": 250.0, "end": 300.0}],  # 端点相接
        ])
        self.assertEqual(demand, [(100.0, 300.0)])

    def test_clip(self):
        ivs = [(100.0, 200.0), (300.0, 400.0)]
        self.assertEqual(clip_intervals(ivs, 150.0, 350.0), [(150.0, 200.0), (300.0, 350.0)])
        # 完全在裁剪窗外的退化片段丢弃
        self.assertEqual(clip_intervals([(100.0, 110.0)], 120.0, 200.0), [])


class TestFreshOpenScheduling(unittest.TestCase):
    def test_no_demand_means_no_close(self):
        r = solve_schedule(req(demand=[]))
        self.assertTrue(r["feasible"])
        self.assertEqual(r["blocks"], [])
        self.assertEqual(r["actions"], [])
        self.assertEqual(r["summary"]["planned_closes"], 0)
        self.assertEqual(r["summary"]["total_closed_seconds"], 0)
        self.assertIn("无需合帘", r["message"])

    def test_single_window_exact_coverage(self):
        demand = [(35400.0, 37200.0)]  # v2 下 A-01 的 09:50–10:20
        r = solve_schedule(req(demand=demand, max_closes=1, min_open_gap=0))
        s = r["summary"]
        self.assertEqual(s["planned_closes"], 1)
        self.assertAlmostEqual(s["total_closed_seconds"], 1800.0, places=6)
        self.assertEqual(r["blocks"][0]["start_label"], "09:50:00")
        self.assertEqual(r["blocks"][0]["end_label"], "10:20:00")
        kinds = [a["type"] for a in r["actions"]]
        self.assertEqual(kinds, ["close", "open"])
        errors = validate_plan(
            r, demand, max_closes=1, used_closes=0, gap=0, mode=STATE_OPEN
        )
        self.assertEqual(errors, [])

    def test_three_windows_split_when_budget_allows(self):
        demand = [(33000.0, 33600.0), (34800.0, 35400.0), (36600.0, 37200.0)]
        r = solve_schedule(req(demand=demand, max_closes=3, min_open_gap=0))
        s = r["summary"]
        self.assertEqual(s["planned_closes"], 3)
        # 每段单独合帘：总时长 = 3*600 = 1800，无被迫多合。
        self.assertAlmostEqual(s["total_closed_seconds"], 1800.0, places=6)
        self.assertEqual(s["forced_extra_closed_seconds"], 0.0)
        self.assertEqual(len(r["actions"]), 6)
        self.assertEqual(sum(1 for a in r["actions"] if a["type"] == "close"), 3)
        errors = validate_plan(r, demand, max_closes=3, used_closes=0, gap=0, mode=STATE_OPEN)
        self.assertEqual(errors, [])

    def test_budget_two_picks_best_split_against_brute_force(self):
        demand = [(33000.0, 33600.0), (34800.0, 35400.0), (36000.0, 37200.0)]
        # 间隙分别为 1200s（W1->W2）与 600s（W2->W3）；K=2 只能拆一处，
        # 应在大间隙 1200 处拆分（去掉该段间隙的合帘），另一处 600 间隙仍需合帘。
        r = solve_schedule(req(demand=demand, max_closes=2, min_open_gap=0))
        self.assertEqual(r["summary"]["planned_closes"], 2)
        expected = brute_force_min_cost(demand, 2, 0, None, False)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], expected, places=6)
        # 最优成本 = 三块时长合计 2400 + 未拆分间隙 600 = 3000
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], 3000.0, places=6)
        # 拆分边界在 W1/W2 之间：第一个块只覆盖第 0 段，后两块合并
        self.assertEqual(r["blocks"][0]["covers_pieces"], [0])
        self.assertEqual(r["blocks"][1]["covers_pieces"], [1, 2])

    def test_budget_three_splits_all_against_brute_force(self):
        demand = [(33000.0, 33600.0), (34800.0, 35400.0), (36000.0, 37200.0)]
        r = solve_schedule(req(demand=demand, max_closes=3, min_open_gap=0))
        expected = brute_force_min_cost(demand, 3, 0, None, False)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], expected, places=6)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], 2400.0, places=6)

    def test_cooldown_forces_merge_at_short_gap(self):
        demand = [(33000.0, 33600.0), (33700.0, 34300.0)]  # 间隙仅 100s
        # gap=300 > 100：拆分会违反冷却，必须合并为一块。
        r = solve_schedule(req(demand=demand, max_closes=2, min_open_gap=300))
        self.assertEqual(r["summary"]["planned_closes"], 1)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], 1300.0, places=6)
        errors = validate_plan(r, demand, max_closes=2, used_closes=0, gap=300, mode=STATE_OPEN)
        self.assertEqual(errors, [])

    def test_cooldown_boundary_equal_gap_is_allowed(self):
        demand = [(33000.0, 33600.0), (33900.0, 34500.0)]  # 间隙 300 == gap
        r = solve_schedule(req(demand=demand, max_closes=2, min_open_gap=300))
        self.assertEqual(r["summary"]["planned_closes"], 2)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"], 1200.0, places=6)

    def test_zero_budget_with_demand_conflicts(self):
        with self.assertRaises(ScheduleConflict) as cm:
            solve_schedule(req(demand=[(35400.0, 37200.0)], max_closes=0))
        self.assertEqual(conflict_codes(cm.exception), ["NO_CLOSE_BUDGET"])

    def test_used_closes_deducted(self):
        # 已记录“合帘→开帘”一轮（used=1），当前帘态为开、最近开帘时刻 09:03:20。
        actual = derive_actual([
            {"id": 1, "kind": "close", "t": 32500.0},
            {"id": 2, "kind": "open", "t": 32600.0},
        ])
        demand = [(33000.0, 33600.0), (34800.0, 35400.0), (36600.0, 37200.0)]
        # 上限 4、已用 1 -> 剩余 3，可三段全拆。
        r = solve_schedule(req(
            demand=demand, now=32700.0, max_closes=4, min_open_gap=0, actual=actual))
        self.assertEqual(r["summary"]["close_budget_remaining"], 3)
        self.assertEqual(r["summary"]["planned_closes"], 3)
        # 上限 2、已用 1 -> 剩余 1，只能合并成一块（09:10–10:20 连续合帘 4200s）。
        r2 = solve_schedule(req(
            demand=demand, now=32700.0, max_closes=2, min_open_gap=0, actual=actual))
        self.assertEqual(r2["summary"]["planned_closes"], 1)
        self.assertAlmostEqual(r2["summary"]["total_closed_seconds"], 4200.0, places=6)

    def test_used_exceeds_max_conflict(self):
        actual = derive_actual([
            {"id": 1, "kind": "close", "t": 32500.0},
            {"id": 2, "kind": "close", "t": 33500.0},
            {"id": 3, "kind": "close", "t": 34500.0},
        ])
        with self.assertRaises(ScheduleConflict) as cm:
            solve_schedule(req(demand=[(35400.0, 37200.0)], max_closes=2, actual=actual))
        self.assertEqual(conflict_codes(cm.exception), ["BUDGET_EXCEEDED"])
        self.assertEqual(cm.exception.conflicts[0]["details"]["exceeded"], 1)

    def test_real_open_anchor_cooldown_conflict(self):
        # 09:30 合帘、09:48 开帘；09:50 续排，冷却要求 30 分钟 -> 最早 10:18 合帘，
        # 而 v2 A-01 直晒 09:50 开始。
        actual = derive_actual([
            {"id": 1, "kind": "close", "t": 34200.0},
            {"id": 2, "kind": "open", "t": 35280.0},
        ])
        demand = [(35400.0, 37200.0)]
        with self.assertRaises(ScheduleConflict) as cm:
            solve_schedule(req(
                demand=demand, now=35400.0, max_closes=3,
                min_open_gap=1800.0, actual=actual,
            ))
        self.assertEqual(conflict_codes(cm.exception), ["COOLDOWN_FIRST_CLOSE"])
        d = cm.exception.conflicts[0]["details"]
        self.assertAlmostEqual(d["earliest_close_t"], 37080.0, places=6)
        self.assertGreater(d["shortfall_seconds"], 0)

    def test_real_open_anchor_cooldown_satisfied(self):
        actual = derive_actual([{"id": 1, "kind": "open", "t": 32400.0}])  # 班初开帘记录
        demand = [(35400.0, 37200.0)]
        r = solve_schedule(req(demand=demand, now=32400.0, max_closes=2,
                                min_open_gap=300.0, actual=actual))
        self.assertEqual(r["summary"]["planned_closes"], 1)
        self.assertEqual(r["actions"][0]["t_label"], "09:50:00")


class TestClosedContinuation(unittest.TestCase):
    def test_closed_during_sun_opens_at_demand_end(self):
        # 10:00 续排：09:50 的实际合帘正在覆盖 09:50–10:20 的直晒。
        actual = derive_actual([{"id": 1, "kind": "close", "t": 35400.0}])
        demand = [(35400.0, 37200.0)]
        r = solve_schedule(req(
            demand=demand, now=36000.0, max_closes=3, min_open_gap=300.0, actual=actual
        ))
        self.assertEqual(r["derived"]["state"], STATE_CLOSED)
        self.assertEqual(r["summary"]["planned_closes"], 0)  # 不新增合帘
        active = r["blocks"][0]
        self.assertEqual(active["source"], "actual_active")
        self.assertAlmostEqual(active["remaining_seconds"], 1200.0, places=6)  # 10:00→10:20
        self.assertEqual(r["actions"][0]["type"], "open")
        self.assertEqual(r["actions"][0]["t_label"], "10:20:00")
        errors = validate_plan(
            r, [(36000.0, 37200.0)], max_closes=3, used_closes=1,
            gap=300, mode=STATE_CLOSED, active_p=1, active_open_t=37200.0,
        )
        self.assertEqual(errors, [])

    def test_closed_in_gap_can_open_now_and_reclose(self):
        # 09:30 帘已合但当前无晒；下一段直晒 09:54 开始，间隔充足 -> 立即开帘、到时再合。
        actual = derive_actual([{"id": 1, "kind": "close", "t": 34000.0}])
        demand = [(33257.142857, 33942.857143), (35657.142857, 37200.0)]
        r = solve_schedule(req(
            demand=demand, now=34200.0, max_closes=3, min_open_gap=0.0, actual=actual
        ))
        # 第一段（09:14–09:25）已过被裁剪；剩余只有第二段。
        self.assertEqual(len(r["demand"]), 1)
        self.assertEqual(r["actions"][0]["type"], "open")
        self.assertEqual(r["actions"][0]["t"], 34200.0)
        closes = [a for a in r["actions"] if a["type"] == "close"]
        self.assertEqual(len(closes), 1)
        self.assertAlmostEqual(closes[0]["t"], 35657.142857, delta=1e-3)

    def test_closed_always_has_stay_closed_fallback_with_zero_budget(self):
        # 已合帘且次数用尽：一直合到末段结束仍可行（不新增 close）。
        actual = derive_actual([
            {"id": 1, "kind": "close", "t": 35400.0},
            {"id": 2, "kind": "close", "t": 35500.0},
        ])
        demand = [(35400.0, 37200.0)]
        r = solve_schedule(req(
            demand=demand, now=36000.0, max_closes=2, min_open_gap=600.0, actual=actual
        ))
        self.assertEqual(r["summary"]["planned_closes"], 0)
        self.assertEqual(r["actions"][0]["type"], "open")
        self.assertEqual(r["actions"][0]["t"], 37200.0)


class TestRealGeometryScenarios(unittest.TestCase):
    def test_v3_two_windows_optimal_split(self):
        periods = sun_periods(V3_POINTS, 120.0, 80.0, A01)
        self.assertEqual(len(periods), 2)
        demand = union_demand([periods])
        self.assertAlmostEqual(demand[0][0], 33257.142857, delta=1e-3)
        self.assertAlmostEqual(demand[0][1], 33942.857143, delta=1e-3)
        self.assertAlmostEqual(demand[1][0], 35657.142857, delta=1e-3)
        self.assertEqual(demand[1][1], 37200.0)

        r = solve_schedule(req(demand=demand, now=T0, max_closes=3, min_open_gap=0))
        self.assertEqual(r["summary"]["planned_closes"], 2)
        self.assertAlmostEqual(r["summary"]["total_closed_seconds"],
                              (33942.857143 - 33257.142857) + (37200 - 35657.142857),
                              delta=1e-3)
        # 冷却 30 分钟 > 段间间隙约 28 分 34 秒 -> 被迫合并为一块。
        r2 = solve_schedule(req(demand=demand, now=T0, max_closes=3, min_open_gap=1800))
        self.assertEqual(r2["summary"]["planned_closes"], 1)
        self.assertAlmostEqual(r2["summary"]["total_closed_seconds"],
                               37200 - 33257.142857, delta=1e-3)

    def test_v2_a01_round_window(self):
        periods = sun_periods(V2_POINTS, 120.0, 80.0, A01)
        self.assertEqual(len(periods), 1)
        self.assertAlmostEqual(periods[0]["start"], 35400, delta=1e-6)
        self.assertAlmostEqual(periods[0]["end"], 37200, delta=1e-6)
        demand = union_demand([periods])
        r = solve_schedule(req(demand=demand, now=T0, max_closes=2, min_open_gap=300))
        self.assertEqual(r["actions"][0]["t_label"], "09:50:00")
        self.assertEqual(r["actions"][-1]["t_label"], "10:20:00")


class TestDpAgainstBruteForce(unittest.TestCase):
    """随机小实例：DP 结果成本必须等于暴力枚举最优，且结果通过复核。"""

    def _random_demand(self, rng):
        m = rng.randint(1, 4)
        t = 32600.0  # 首段起点不早于 09:03:20，保证 now >= T0
        out = []
        for _ in range(m):
            length = rng.choice([300.0, 600.0, 900.0])
            gap = rng.choice([0.0, 100.0, 300.0, 900.0, 1500.0])
            start = t + gap
            end = start + length
            out.append((start, end))
            t = end
        return out

    def test_many_random_instances(self):
        import random

        rng = random.Random(20261203)
        for case in range(300):
            demand = self._random_demand(rng)
            budget = rng.randint(1, 4)
            gap = rng.choice([0.0, 100.0, 300.0, 900.0])
            anchor_mode = rng.choice(["exempt", "open"])
            if anchor_mode == "open":
                anchor_open = demand[0][0] - rng.choice([0.0, 50.0, 300.0, 1000.0])
                anchor_cd = True
                actual = ActualState(state=STATE_OPEN, used_closes=0,
                                     event_count=1, last_open_t=anchor_open)
            else:
                anchor_open = None
                anchor_cd = False
                actual = ActualState()
            now = demand[0][0] - 100.0
            pieces = clip_intervals(demand, now, T1)
            expected = brute_force_min_cost(pieces, budget, gap, anchor_open, anchor_cd)
            if expected is None:
                # 暴力枚举无解（外部开帘冷却挡住首次合帘）-> 引擎必须抛冲突。
                with self.assertRaises(ScheduleConflict, msg=f"case {case}"):
                    solve_schedule(req(
                        demand=demand, now=now, max_closes=budget,
                        min_open_gap=gap, actual=actual,
                    ))
                continue
            r = solve_schedule(req(
                demand=demand, now=now, max_closes=budget,
                min_open_gap=gap, actual=actual,
            ))
            self.assertTrue(r["feasible"], case)
            self.assertAlmostEqual(r["summary"]["total_closed_seconds"], expected,
                                   places=4, msg=f"case {case}")
            errors = validate_plan(
                r, pieces, max_closes=budget, used_closes=actual.used_closes,
                gap=gap, mode=STATE_OPEN,
            )
            self.assertEqual(errors, [], f"case {case}: {errors}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
