"""排帘规划器（app/scheduler.py）单元测试。

时刻统一用秒；09:00 = 32400。场景对应题面约束：
班首帘已开可立即合帘 / 开帘后至少间隔才能再合 / 次数照扣 /
覆盖余下全部直晒且剩余合帘总时长最短 / 排不出要说明冲突。
"""

import unittest

from app.scheduler import derive_curtain_state, plan_curtain

T0 = 32400.0  # 09:00:00
T_END = 37200.0  # 10:20:00


def at(minutes: float) -> float:
    """09:00 起算的分钟偏移 -> 秒。"""
    return T0 + minutes * 60.0


def plan(sun, **kw):
    args = dict(
        sun_intervals=sun,
        now=T0,
        t_end=T_END,
        closed_now=False,
        last_open_t=None,
        min_open=600.0,
        closes_remaining=3,
    )
    args.update(kw)
    return plan_curtain(**args)


class NoSunTest(unittest.TestCase):
    def test_open_curtain_no_action(self):
        r = plan([])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["actions"], [])
        self.assertEqual(r["closes_planned"], 0)
        self.assertEqual(r["total_closed_seconds"], 0.0)

    def test_closed_curtain_opens_immediately(self):
        r = plan([], closed_now=True)
        self.assertTrue(r["feasible"])
        self.assertEqual(len(r["actions"]), 1)
        self.assertEqual(r["actions"][0]["action"], "open")
        self.assertEqual(r["actions"][0]["t"], T0)
        self.assertEqual(r["closes_planned"], 0)


class BasicCoverTest(unittest.TestCase):
    def test_single_window_close_open(self):
        r = plan([(at(50), at(80))])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 1)
        self.assertEqual(r["closed_intervals"], [(at(50), at(80))])
        self.assertEqual(r["total_closed_seconds"], 1800.0)
        acts = [(a["t"], a["action"]) for a in r["actions"]]
        self.assertEqual(acts, [(at(50), "close"), (at(80), "open")])

    def test_immediate_close_at_shift_start(self):
        # 班首帘已开、可立即合帘：晒段从首测点开始 -> 首个动作即 now 合帘。
        r = plan([(T0, at(20))])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["actions"][0]["action"], "close")
        self.assertEqual(r["actions"][0]["t"], T0)

    def test_final_open_at_shift_end(self):
        r = plan([(at(50), T_END)])
        self.assertEqual(r["actions"][-1]["action"], "open")
        self.assertEqual(r["actions"][-1]["t"], T_END)

    def test_sun_clipped_to_now_and_t_end(self):
        # now=09:30：此前的晒段不再纳入；完全在末测点之后的也不计。
        r = plan([(at(-30), at(10)), (at(90), at(120))], now=at(30))
        self.assertTrue(r["feasible"])
        self.assertEqual(r["sun_intervals"], [])
        self.assertEqual(r["closes_planned"], 0)

    def test_sun_clipped_at_t_end_boundary(self):
        # 晒段越过末测点：只覆盖到末测点为止。
        r = plan([(at(70), at(120))], now=at(30))
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closed_intervals"], [(at(70), T_END)])
        self.assertEqual(r["total_closed_seconds"], T_END - at(70))

    def test_sun_span_now_mid_window(self):
        r = plan([(at(10), at(40))], now=at(20))
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closed_intervals"], [(at(20), at(40))])
        self.assertEqual(r["total_closed_seconds"], 1200.0)


class MinOpenMergeTest(unittest.TestCase):
    def test_split_when_gap_meets_min_open(self):
        # 间隔 30 分钟 ≥ 10 分钟：拆两段，总时长 = 两段之和。
        r = plan([(T0, at(20)), (at(50), at(80))])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 2)
        self.assertEqual(r["total_closed_seconds"], 1200.0 + 1800.0)
        self.assertEqual(r["closed_intervals"], [(T0, at(20)), (at(50), at(80))])

    def test_forced_merge_when_gap_below_min_open(self):
        # 间隔 5 分钟 < 10 分钟：开了来不及再合，必须并为一段。
        r = plan([(T0, at(10)), (at(15), at(80))])
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 1)
        self.assertEqual(r["closed_intervals"], [(T0, at(80))])
        self.assertEqual(r["total_closed_seconds"], 4800.0)

    def test_quota_merges_smallest_gap_first(self):
        # 三块，间隔 5 分钟与 45 分钟；只够 2 次 -> 合并 5 分钟的边界。
        sun = [(T0, at(10)), (at(15), at(20)), (at(65), at(80))]
        r = plan(sun, closes_remaining=2)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 2)
        self.assertEqual(r["closed_intervals"], [(T0, at(20)), (at(65), at(80))])
        self.assertEqual(r["total_closed_seconds"], 1200.0 + 900.0)

    def test_quota_one_merges_everything(self):
        r = plan([(T0, at(20)), (at(50), at(80))], closes_remaining=1)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 1)
        self.assertEqual(r["closed_intervals"], [(T0, at(80))])
        self.assertEqual(r["total_closed_seconds"], 4800.0)


class ClosedNowTest(unittest.TestCase):
    def test_continuation_when_first_block_too_soon(self):
        # 帘已合，首块 5 分钟后就到（< 10 分钟间隔）：只能保持合帘。
        r = plan([(at(5), at(80))], closed_now=True)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["mode"], "continue")
        self.assertEqual(r["closes_planned"], 0)
        self.assertEqual(r["closed_intervals"], [(T0, at(80))])
        self.assertEqual(r["total_closed_seconds"], 4800.0)

    def test_fresh_when_gap_allows_reopen(self):
        # 帘已合，首块 50 分钟后才来：先开帘透光，到点再合更优。
        r = plan([(at(50), at(80))], closed_now=True)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["mode"], "fresh")
        self.assertEqual(r["closes_planned"], 1)
        self.assertEqual(r["total_closed_seconds"], 1800.0)
        acts = [(a["t"], a["action"]) for a in r["actions"]]
        self.assertEqual(acts, [(T0, "open"), (at(50), "close"), (at(80), "open")])

    def test_continuation_when_quota_zero(self):
        # 次数用完但帘正合着：保持合帘即可覆盖，0 次新合帘。
        r = plan([(at(50), at(80))], closed_now=True, closes_remaining=0)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["mode"], "continue")
        self.assertEqual(r["closes_planned"], 0)
        self.assertEqual(r["total_closed_seconds"], at(80) - T0)

    def test_continuation_covers_sun_right_now(self):
        r = plan([(T0, at(20))], closed_now=True)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 0)
        self.assertEqual(r["closed_intervals"], [(T0, at(20))])


class ConflictTest(unittest.TestCase):
    def test_quota_exhausted_open_curtain(self):
        r = plan([(at(50), at(80))], closes_remaining=0)
        self.assertFalse(r["feasible"])
        self.assertEqual(r["conflict_kind"], "quota")
        self.assertIn("剩余合帘次数不足", r["conflicts"][0])

    def test_min_open_not_yet_met(self):
        # 09:30 才开帘，至少 10 分钟 -> 最早 09:40 合；但 09:38 起有晒。
        r = plan(
            [(at(38), at(80))],
            now=at(30),
            last_open_t=at(30),
            min_open=600.0,
        )
        self.assertFalse(r["feasible"])
        self.assertEqual(r["conflict_kind"], "min_open")
        self.assertIn("开帘后至少", r["conflicts"][0])
        self.assertIn("09:40:00", r["conflicts"][0])
        self.assertIn("09:38:00", r["conflicts"][0])

    def test_min_open_exactly_met_is_ok(self):
        r = plan(
            [(at(40), at(80))],
            now=at(30),
            last_open_t=at(30),
            min_open=600.0,
        )
        self.assertTrue(r["feasible"])
        self.assertEqual(r["closes_planned"], 1)

    def test_initial_open_exempt_from_min_open(self):
        # 班首初始开态（无开帘记录）：可立即合帘，不受间隔限制。
        r = plan([(T0, at(20))], last_open_t=None, min_open=3600.0)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["actions"][0]["t"], T0)


class DeriveStateTest(unittest.TestCase):
    def test_initial_state_open_exempt(self):
        st = derive_curtain_state([], T0)
        self.assertFalse(st["closed_now"])
        self.assertIsNone(st["last_open_t"])
        self.assertEqual(st["used_closes"], 0)

    def test_close_open_sequence(self):
        events = [
            {"t": T0, "action": "close"},
            {"t": at(20), "action": "open"},
            {"t": at(50), "action": "close"},
        ]
        st = derive_curtain_state(events, at(60))
        self.assertTrue(st["closed_now"])
        self.assertEqual(st["used_closes"], 2)
        self.assertEqual(st["last_open_t"], at(20))

        st2 = derive_curtain_state(events, at(30))
        self.assertFalse(st2["closed_now"])
        self.assertEqual(st2["last_open_t"], at(20))
        self.assertEqual(st2["used_closes"], 1)

    def test_future_events_ignored(self):
        events = [{"t": at(50), "action": "close"}]
        st = derive_curtain_state(events, at(30))
        self.assertFalse(st["closed_now"])
        self.assertEqual(st["used_closes"], 0)
        self.assertEqual(st["events_counted"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
