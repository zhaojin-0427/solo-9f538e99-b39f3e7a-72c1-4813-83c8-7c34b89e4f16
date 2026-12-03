"""端到端 API 测试（Flask test_client + 临时 SQLite）。

覆盖关键业务流程：
健康检查 -> 现行实测 -> 试挂（晒/不晒/擦边）-> 登记闸门 ->
无效校正失败沿用原实测 -> 有效校正切换 -> 待挪清单按同一份现行实测派生 ->
重启式重建 app 后数据仍在。
"""

import json
import os
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="wall-api-test-")
os.environ["WALL_DB"] = os.path.join(_TMP, "api_test.db")

from app import create_app  # noqa: E402
from app import db  # noqa: E402

V2_CORRECTION = {
    "wall_width": 400,
    "wall_height": 260,
    "spot_width": 120,
    "spot_height": 80,
    "note": "测试校正：光斑改向右下",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}

SUN_RECT = {"x": 150, "y": 120, "w": 80, "h": 60}
SAFE_RECT_A01 = {"x": 280, "y": 180, "w": 100, "h": 70}
EDGE_RECT = {"x": 370, "y": 50, "w": 30, "h": 80}  # 仅在末测点与光斑共边


class ApiFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(db_path=os.environ["WALL_DB"])
        cls.client = cls.app.test_client()

    def j(self, resp):
        return resp.get_json()

    def test_01_health_and_seed_state(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.j(r)["ok"])

        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        s = self.j(r)["state"]
        self.assertEqual(s["version"], 1)
        self.assertEqual(len(s["points"]), 5)
        self.assertEqual(s["range"]["start_label"], "09:00:00")
        self.assertEqual(s["range"]["end_label"], "10:20:00")

        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("窗光直晒核对页", r.get_data(as_text=True))

        r = self.client.get("/static/app.js")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/static/styles.css")
        self.assertEqual(r.status_code, 200)

    def test_02_check_sun_periods(self):
        r = self.client.post("/api/check", json=SUN_RECT)
        self.assertEqual(r.status_code, 200)
        body = self.j(r)
        self.assertTrue(body["sunlit"])
        self.assertEqual(len(body["periods"]), 1)
        p = body["periods"][0]
        self.assertAlmostEqual(p["start"], 32800, delta=1e-6)
        self.assertAlmostEqual(p["end"], 36800, delta=1e-6)
        self.assertEqual(p["start_label"], "09:06:40")
        self.assertEqual(p["end_label"], "10:13:20")

    def test_03_check_safe_and_edge(self):
        r = self.client.post("/api/check", json=SAFE_RECT_A01)
        body = self.j(r)
        self.assertFalse(body["sunlit"])
        self.assertEqual(body["periods"], [])

        r = self.client.post("/api/check", json=EDGE_RECT)
        body = self.j(r)
        self.assertFalse(body["sunlit"], "擦边不应计为直晒：%s" % body["periods"])

    def test_04_rect_outside_wall_rejected(self):
        r = self.client.post("/api/check", json={"x": 390, "y": 0, "w": 50, "h": 50})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.j(r)["ok"])

    def test_05_register_sunlit_rejected_and_not_stored(self):
        r = self.client.post(
            "/api/positions", json={"name": "不该入库的晒位", **SUN_RECT}
        )
        self.assertEqual(r.status_code, 422)
        body = self.j(r)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "SUNLIT_REJECTED")
        self.assertTrue(body["sunlit"])

        r = self.client.get("/api/positions")
        names = [p["name"] for p in self.j(r)["positions"]]
        self.assertNotIn("不该入库的晒位", names)
        self.assertEqual(len(names), 2)  # 只有两条种子登记

    def test_06_register_safe_accepted(self):
        safe = {"x": 300, "y": 180, "w": 80, "h": 60}
        r = self.client.post(
            "/api/positions", json={"name": "测试安全位 T1", **safe}
        )
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        body = self.j(r)
        self.assertTrue(body["ok"])
        self.assertEqual(body["position"]["meas_version"], 1)

        r = self.client.get("/api/positions")
        self.assertEqual(len(self.j(r)["positions"]), 3)

    def test_07_invalid_correction_keeps_original(self):
        bad_payloads = [
            {"wall_width": 0, "wall_height": 260, "spot_width": 120,
             "spot_height": 80, "points": V2_CORRECTION["points"]},
            {"wall_width": 400, "wall_height": 260, "spot_width": 120,
             "spot_height": 80, "points": [
                 {"t": "09:00:00", "x": 1, "y": 1},
                 {"t": "09:00:00", "x": 2, "y": 2}]},  # 时刻重复
            {"wall_width": 400, "wall_height": 260, "spot_width": 120,
             "spot_height": 80, "points": [
                 {"t": "昨天", "x": 1, "y": 1},
                 {"t": "09:10:00", "x": 2, "y": 2}]},
            {"wall_width": 400, "wall_height": 260, "spot_width": 120,
             "spot_height": 80, "points": [{"t": "09:00:00", "x": 1, "y": 1}]},
        ]
        for payload in bad_payloads:
            r = self.client.post("/api/correct", json=payload)
            self.assertEqual(r.status_code, 400, payload)
            self.assertFalse(self.j(r)["ok"])

        # 现行版本仍是 v1，A-01 仍安全，待挪清单为空。
        s = self.j(self.client.get("/api/state"))["state"]
        self.assertEqual(s["version"], 1)
        r = self.client.get("/api/tomove")
        body = self.j(r)
        self.assertEqual(body["active_version"], 1)
        self.assertEqual(body["count"], 0)

    def test_08_valid_correction_switches_and_tomove_derived(self):
        r = self.client.post("/api/correct", json=V2_CORRECTION)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        s = self.j(r)["state"]
        self.assertEqual(s["version"], 2)

        r = self.client.get("/api/tomove")
        body = self.j(r)
        self.assertEqual(body["active_version"], 2)
        names = {it["name"]: it for it in body["items"]}
        self.assertIn("挂位 A-01 · 右下", names)
        self.assertNotIn("挂位 A-02 · 左上", names)
        a01 = names["挂位 A-01 · 右下"]
        self.assertEqual(len(a01["periods"]), 1)
        p = a01["periods"][0]
        self.assertAlmostEqual(p["start"], 35400, delta=1e-6)
        self.assertAlmostEqual(p["end"], 37200, delta=1e-6)
        self.assertEqual(p["start_label"], "09:50:00")
        self.assertEqual(p["end_label"], "10:20:00")

        # 测试安全位 T1 在 v2 下也被扫到 -> 同样进入待挪（原登记保留）。
        self.assertIn("测试安全位 T1", names)

        # 原登记一条不少。
        r = self.client.get("/api/positions")
        self.assertEqual(len(self.j(r)["positions"]), 3)
        for p_item in self.j(r)["positions"]:
            self.assertEqual(p_item["meas_version"], 1)  # 入账版本快照不变

    def test_09_failed_correction_after_v2_keeps_v2(self):
        r = self.client.post("/api/correct", json={"points": []})
        self.assertEqual(r.status_code, 400)
        s = self.j(self.client.get("/api/state"))["state"]
        self.assertEqual(s["version"], 2)

    def test_10_persistence_across_app_rebuild(self):
        # 用同一 DB 文件重建 app（模拟容器/进程重启），数据应保留。
        app2 = create_app(db_path=os.environ["WALL_DB"])
        c2 = app2.test_client()
        s = c2.get("/api/state").get_json()["state"]
        self.assertEqual(s["version"], 2)
        positions = c2.get("/api/positions").get_json()["positions"]
        self.assertEqual(len(positions), 3)
        tomove = c2.get("/api/tomove").get_json()
        self.assertEqual(tomove["count"], 2)  # A-01 + 测试安全位 T1


if __name__ == "__main__":
    unittest.main(verbosity=2)
