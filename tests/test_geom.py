"""几何/时间引擎单元测试：匀速插值、时段解析、擦边排除、跨段合并。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.geom import (  # noqa: E402
    Rect,
    analyze,
    format_clock,
    format_duration,
    parse_time,
    sun_periods,
)

# 与 db.SEED_SET 相同的 v1 实测（全局匀速，每段位移一致）。
V1_POINTS = [
    (32400.0, 10.0, 170.0),   # 09:00:00
    (33600.0, 70.0, 140.0),   # 09:20:00
    (34800.0, 130.0, 110.0),  # 09:40:00
    (36000.0, 190.0, 80.0),   # 10:00:00
    (37200.0, 250.0, 50.0),   # 10:20:00
]
SPOT_W, SPOT_H = 120.0, 80.0

# 校正 v2：光斑整体改为向左下? 不——向右下扫过 A-01。
V2_POINTS = [
    (32400.0, 10.0, 60.0),
    (33600.0, 70.0, 90.0),
    (34800.0, 130.0, 120.0),
    (36000.0, 190.0, 150.0),
    (37200.0, 250.0, 180.0),
]

A01 = Rect(280, 180, 100, 70)   # 右下，v1 全程不晒
A02 = Rect(10, 10, 80, 50)      # 左上，v1/v2 均不晒
TRIAL_SUN = Rect(150, 120, 80, 60)  # v1 下 09:06:40–10:13:20 直晒


class TestTime(unittest.TestCase):
    def test_parse_clock_forms(self):
        self.assertEqual(parse_time("09:00"), 32400.0)
        self.assertEqual(parse_time("09:00:00"), 32400.0)
        self.assertAlmostEqual(parse_time("09:00:00.5"), 32400.5)
        self.assertEqual(parse_time(32400), 32400.0)
        self.assertEqual(parse_time("32400"), 32400.0)

    def test_format_clock(self):
        self.assertEqual(format_clock(32400), "09:00:00")
        self.assertEqual(format_clock(32800), "09:06:40")
        self.assertEqual(format_clock(36800), "10:13:20")
        self.assertEqual(format_duration(4000), "1 小时 6 分 40 秒")
        self.assertEqual(format_duration(1800), "30 分 0 秒")
        self.assertEqual(format_duration(660), "11 分 0 秒")
        self.assertEqual(format_duration(3661), "1 小时 1 分 1 秒")

    def test_bad_time(self):
        with self.assertRaises(ValueError):
            parse_time("昨天下午")
        with self.assertRaises(ValueError):
            parse_time("")
        with self.assertRaises(ValueError):
            parse_time(float("inf"))


class TestSeedScenarios(unittest.TestCase):
    def test_seed_positions_safe_under_v1(self):
        for rect in (A01, A02):
            result = analyze(V1_POINTS, SPOT_W, SPOT_H, rect)
            self.assertFalse(result["sunlit"], f"{rect} 不应在 v1 下晒到：{result['periods']}")
            self.assertEqual(result["periods"], [])

    def test_trial_rect_period_exact(self):
        result = analyze(V1_POINTS, SPOT_W, SPOT_H, TRIAL_SUN)
        self.assertTrue(result["sunlit"])
        self.assertEqual(len(result["periods"]), 1)
        p = result["periods"][0]
        self.assertAlmostEqual(p["start"], 32800.0, places=6)   # 09:06:40
        self.assertAlmostEqual(p["end"], 36800.0, places=6)     # 10:13:20
        self.assertEqual(p["start_label"], "09:06:40")
        self.assertEqual(p["end_label"], "10:13:20")
        self.assertAlmostEqual(p["duration"], 4000.0, places=6)
        self.assertAlmostEqual(result["total_sun_seconds"], 4000.0)

    def test_a01_becomes_sunlit_after_correction_v2(self):
        result = analyze(V2_POINTS, SPOT_W, SPOT_H, A01)
        self.assertTrue(result["sunlit"])
        self.assertEqual(len(result["periods"]), 1)
        p = result["periods"][0]
        self.assertAlmostEqual(p["start"], 35400.0, places=6)  # 09:50:00
        self.assertAlmostEqual(p["end"], 37200.0, places=6)   # 10:20:00（末测点）
        self.assertEqual(p["start_label"], "09:50:00")
        self.assertEqual(p["end_label"], "10:20:00")
        self.assertAlmostEqual(p["duration"], 1800.0, places=6)

    def test_a02_still_safe_under_v2_edge_touch(self):
        # v2 起点光斑上边 y=60 与 A02 下边 y=60 恰好相擦，之后完全离开 -> 不算。
        result = analyze(V2_POINTS, SPOT_W, SPOT_H, A02)
        self.assertFalse(result["sunlit"], result["periods"])


class TestEdgeGrazing(unittest.TestCase):
    def test_only_edge_touch_at_endpoint(self):
        # 光斑从 (0,0) 移到 (100,0)，100x100；挂位 [200,300]x[0,100]
        # 只在 t=10 时与光斑右边 x=200 相触（擦边），无正面积重叠。
        pts = [(0.0, 0.0, 0.0), (10.0, 100.0, 0.0)]
        hang = Rect(200, 0, 100, 100)
        self.assertEqual(sun_periods(pts, 100, 100, hang), [])

    def test_vertical_edge_always_touching(self):
        # 光斑 y 区间 [0,100]，挂位 y 区间 [100,200]，始终只共边 y=100。
        pts = [(0.0, 0.0, 0.0), (10.0, 50.0, 0.0)]
        hang = Rect(0, 100, 100, 100)
        self.assertEqual(sun_periods(pts, 100, 100, hang), [])

    def test_corner_touch_only(self):
        # 移动轨迹使两矩形仅在某时刻角点相遇。
        # 光斑左上 (0,0)->(100,100)，尺寸 100x100；挂位 (200,200,50,50)。
        # t=10 时光斑右下角 = (200,200) = 挂位左上角 -> 仅角点。
        pts = [(0.0, 0.0, 0.0), (10.0, 100.0, 100.0)]
        hang = Rect(200, 200, 50, 50)
        self.assertEqual(sun_periods(pts, 100, 100, hang), [])

    def test_overlap_after_touch_counts(self):
        # 挂位 [100,200]x[0,100]：t=0 时与光斑左边? 光斑 [0,100] 共边 x=100，
        # t>0 后光斑进入挂位 -> 应有从 t=0 起的一段（端点为擦边临界）。
        pts = [(0.0, 0.0, 0.0), (10.0, 100.0, 0.0)]
        hang = Rect(100, 0, 100, 100)
        periods = sun_periods(pts, 100, 100, hang)
        self.assertEqual(len(periods), 1)
        self.assertAlmostEqual(periods[0]["start"], 0.0, places=6)
        self.assertAlmostEqual(periods[0]["end"], 10.0, places=6)

    def test_full_span_overlap(self):
        pts = [(0.0, 10.0, 10.0), (100.0, 90.0, 90.0)]
        hang = Rect(0, 0, 200, 200)
        periods = sun_periods(pts, 60, 60, hang)
        self.assertEqual(len(periods), 1)
        self.assertAlmostEqual(periods[0]["start"], 0.0)
        self.assertAlmostEqual(periods[0]["end"], 100.0)

    def test_single_point_no_interval(self):
        self.assertEqual(sun_periods([(0.0, 0.0, 0.0)], 10, 10, Rect(0, 0, 5, 5)), [])

    def test_kink_merges_two_segments(self):
        # 两段在中间测点持续正重叠，时段应合并为连续一段。
        pts = [(0.0, 0.0, 0.0), (5.0, 20.0, 0.0), (10.0, 40.0, 0.0)]
        hang = Rect(0, 0, 60, 20)  # y 完全包含；x 全程重叠
        periods = sun_periods(pts, 30, 30, hang)
        self.assertEqual(len(periods), 1)
        self.assertAlmostEqual(periods[0]["start"], 0.0, places=6)
        self.assertAlmostEqual(periods[0]["end"], 10.0, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
