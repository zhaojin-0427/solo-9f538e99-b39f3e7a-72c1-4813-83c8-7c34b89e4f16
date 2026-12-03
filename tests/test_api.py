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
from unittest import mock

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


# 帘控演示校正 V3：光斑两次扫过种子 A-01，产生两段分离直晒（约 09:14–09:26、09:54–10:20）。
CURTAIN_V3 = {
    "wall_width": 400,
    "wall_height": 260,
    "spot_width": 120,
    "spot_height": 80,
    "note": "帘控测试校正：两段分离直晒",
    "points": [
        {"t": "09:00:00", "x": 60, "y": 60},
        {"t": "09:20:00", "x": 200, "y": 200},
        {"t": "09:40:00", "x": 60, "y": 60},
        {"t": "10:00:00", "x": 200, "y": 200},
        {"t": "10:20:00", "x": 300, "y": 220},
    ],
}


class CurtainApiTest(unittest.TestCase):
    """帘控排表 API：独立临时库（patch db 路径，避免与 ApiFlowTest 共享状态）。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="wall-curtain-api-")
        cls.db_path = os.path.join(cls._tmp, "curtain_api.db")
        # 路由内 db.connect() 不传路径，按模块全局 get_db_path() 解析；patch 到独立库。
        cls._patcher = mock.patch("app.db.get_db_path", return_value=cls.db_path)
        cls._patcher.start()
        cls.app = create_app(db_path=cls.db_path)
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()

    def j(self, resp):
        return resp.get_json()

    def test_c01_overview_seed_empty(self):
        r = self.client.get("/api/curtain/overview")
        self.assertEqual(r.status_code, 200)
        b = self.j(r)
        self.assertTrue(b["ok"])
        self.assertEqual(b["active_version"], 1)
        self.assertIsNone(b["latest_plan"])
        self.assertEqual(b["events"], [])
        self.assertEqual(b["derived"]["state"], "open")
        self.assertEqual(b["derived"]["used_closes"], 0)
        self.assertEqual(b["range"]["start_label"], "09:00:00")

    def test_c02_plan_v1_no_demand(self):
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1, 2], "now": "09:00:00",
                  "max_closes": 3, "min_open_gap": 300},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        b = self.j(r)
        p = b["plan"]
        self.assertEqual(p["status"], "current")
        self.assertEqual(p["basis_version"], 1)
        self.assertEqual(p["result"]["summary"]["planned_closes"], 0)
        self.assertEqual(p["result"]["blocks"], [])
        self.assertIn("无需合帘", b["message"])
        r = self.client.get("/api/curtain/plans")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.j(r)["plans"]), 1)

    def test_c03_validation_errors(self):
        bad_payloads = [
            {"position_ids": [], "now": "09:00:00", "max_closes": 1, "min_open_gap": 0},
            {"position_ids": [999], "now": "09:00:00", "max_closes": 1, "min_open_gap": 0},
            {"position_ids": [1], "now": "12:00:00", "max_closes": 1, "min_open_gap": 0},
            {"position_ids": [1], "now": "09:00:00", "max_closes": -1, "min_open_gap": 0},
            {"position_ids": [1], "now": "09:00:00", "max_closes": 1.5, "min_open_gap": 0},
            {"position_ids": [1], "now": "昨天", "max_closes": 1, "min_open_gap": 0},
            {"position_ids": [1], "now": "09:00:00", "max_closes": 1, "min_open_gap": -5},
            {"position_ids": "1", "now": "09:00:00", "max_closes": 1, "min_open_gap": 0},
        ]
        for payload in bad_payloads:
            r = self.client.post("/api/curtain/plans", json=payload)
            self.assertEqual(r.status_code, 400, (payload, r.status_code, r.get_data(as_text=True)))
            self.assertFalse(self.j(r)["ok"])
        r = self.client.post("/api/curtain/plans", data="not-json",
                             content_type="text/plain")
        self.assertEqual(r.status_code, 400)

    def test_c04_correction_v2_marks_plan_stale(self):
        r = self.client.post("/api/correct", json=V2_CORRECTION)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.j(r)["state"]["version"], 2)
        r = self.client.get("/api/curtain/overview")
        b = self.j(r)
        self.assertEqual(b["active_version"], 2)
        lp = b["latest_plan"]  # c02 的 v1 空表
        self.assertEqual(lp["id"], 1)
        self.assertEqual(lp["status"], "stale")
        self.assertIn("v1", lp["stale_reason"])
        self.assertIn("v2", lp["stale_reason"])
        self.assertTrue(b["basis_check"]["changed"])
        self.assertTrue(any("v1" in x for x in b["basis_check"]["reasons"]))

    def test_c05_plan_v2_a01_single_window(self):
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:00:00",
                  "max_closes": 3, "min_open_gap": 300},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.j(r)["plan"]
        res = p["result"]
        s = res["summary"]
        self.assertEqual(p["basis_version"], 2)
        self.assertEqual(s["planned_closes"], 1)
        self.assertAlmostEqual(s["total_closed_seconds"], 1800.0, places=6)
        blk = res["blocks"][0]
        self.assertEqual(blk["source"], "planned")
        self.assertEqual(blk["start_label"], "09:50:00")
        self.assertEqual(blk["end_label"], "10:20:00")
        self.assertEqual([a["type"] for a in res["actions"]], ["close", "open"])
        self.assertEqual(res["protected"][0]["id"], 1)
        self.assertIn("A-01", res["protected"][0]["name"])
        self.assertAlmostEqual(res["protected"][0]["periods"][0]["start"], 35400, delta=1e-6)

    def test_c06_event_record_and_continuation(self):
        r = self.client.post(
            "/api/curtain/events",
            json={"kind": "close", "t": "09:50:00", "note": "按表实际合帘"},
        )
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        b = self.j(r)
        self.assertEqual(b["event"]["kind"], "close")
        self.assertEqual(b["event"]["t_label"], "09:50:00")
        self.assertEqual(b["derived"]["state"], "closed")
        self.assertEqual(b["derived"]["state_label"], "已合帘")
        self.assertEqual(b["derived"]["used_closes"], 1)
        self.assertTrue(b["latest_plan_marked_stale"])
        # 非法动作 / 越界时刻
        self.assertEqual(self.client.post(
            "/api/curtain/events", json={"kind": "wiggle", "t": "09:00"}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/curtain/events", json={"kind": "open", "t": "12:00:00"}).status_code, 400)
        # 10:00 续排：实际帘态为合、已用 1 次照扣；只需建议 10:20 开帘。
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "10:00:00",
                  "max_closes": 3, "min_open_gap": 300},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        res = self.j(r)["plan"]["result"]
        self.assertEqual(res["derived"]["state"], "closed")
        self.assertEqual(res["derived"]["used_closes"], 1)
        self.assertEqual(res["summary"]["planned_closes"], 0)
        self.assertAlmostEqual(res["summary"]["total_closed_seconds"], 1200.0, places=6)
        self.assertEqual(res["actions"][0]["type"], "open")
        self.assertEqual(res["actions"][0]["t_label"], "10:20:00")

    def test_c07_conflict_no_budget_and_cooldown(self):
        self.assertEqual(self.client.post("/api/curtain/reset").status_code, 200)
        # 无记录、次数上限 0、仍有直晒 -> NO_CLOSE_BUDGET（409）。
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:00:00",
                  "max_closes": 0, "min_open_gap": 0},
        )
        self.assertEqual(r.status_code, 409)
        b = self.j(r)
        self.assertEqual(b["code"], "SCHEDULE_CONFLICT")
        self.assertEqual(b["conflicts"][0]["code"], "NO_CLOSE_BUDGET")
        # 09:30 合帘、09:48 开帘；09:50 续排且冷却 30 分钟 -> 冷却冲突。
        self.assertEqual(self.client.post(
            "/api/curtain/events", json={"kind": "close", "t": "09:30:00"}).status_code, 201)
        self.assertEqual(self.client.post(
            "/api/curtain/events", json={"kind": "open", "t": "09:48:00"}).status_code, 201)
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:50:00",
                  "max_closes": 3, "min_open_gap": 1800},
        )
        self.assertEqual(r.status_code, 409)
        b = self.j(r)
        codes = [c["code"] for c in b["conflicts"]]
        self.assertIn("COOLDOWN_FIRST_CLOSE", codes)
        detail = b["conflicts"][0]["details"]
        self.assertAlmostEqual(detail["earliest_close_t"], 37080.0, places=6)
        self.assertGreater(detail["shortfall_seconds"], 0)

    def test_c08_verify_basis_v3_multiwindow_and_gap_merge(self):
        self.assertEqual(self.client.post("/api/curtain/reset").status_code, 200)
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:00:00",
                  "max_closes": 3, "min_open_gap": 0},
        )
        self.assertEqual(r.status_code, 200)
        # 依据一致 -> 核对通过。
        r = self.client.post("/api/curtain/verify-basis")
        b = self.j(r)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(b["changed"])
        self.assertIn("核对通过", b["message"])
        # 新增开合记录 -> 核对发现指纹变化并标记 stale。
        self.assertEqual(self.client.post(
            "/api/curtain/events", json={"kind": "close", "t": "09:50:00"}).status_code, 201)
        r = self.client.post("/api/curtain/verify-basis")
        b = self.j(r)
        self.assertTrue(b["changed"])
        self.assertTrue(b["stale"])
        ov = self.j(self.client.get("/api/curtain/overview"))
        self.assertEqual(ov["latest_plan"]["status"], "stale")
        # 校正到 V3（两段直晒）-> 旧表也被校正钩子标记。
        r = self.client.post("/api/correct", json=CURTAIN_V3)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.j(r)["state"]["version"], 3)
        # 无冷却、次数充足：两段分别合帘。
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:00:00",
                  "max_closes": 3, "min_open_gap": 0},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        res = self.j(r)["plan"]["result"]
        self.assertEqual(res["summary"]["planned_closes"], 2)
        close_labels = [a["t_label"] for a in res["actions"] if a["type"] == "close"]
        self.assertEqual(close_labels, ["09:14:17", "09:54:17"])
        # 冷却 30 分钟 > 段间间隙约 28 分 34 秒 -> 被迫合并为一块连续合帘。
        r = self.client.post(
            "/api/curtain/plans",
            json={"position_ids": [1], "now": "09:00:00",
                  "max_closes": 3, "min_open_gap": 1800},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        res = self.j(r)["plan"]["result"]
        self.assertEqual(res["summary"]["planned_closes"], 1)
        self.assertEqual(res["blocks"][0]["start_label"], "09:14:17")
        self.assertEqual(res["blocks"][0]["end_label"], "10:20:00")

    def test_c09_persistence_across_rebuild(self):
        app2 = create_app(db_path=self.db_path)
        c2 = app2.test_client()
        b = c2.get("/api/curtain/overview").get_json()
        self.assertEqual(b["active_version"], 3)
        self.assertGreaterEqual(len(b["events"]), 1)
        self.assertIsNotNone(b["latest_plan"])
        plans = c2.get("/api/curtain/plans").get_json()["plans"]
        self.assertGreaterEqual(len(plans), 3)
        self.assertTrue(all("summary" in p for p in plans))

    def test_c10_reset_clears_curtain_only(self):
        r = self.client.post("/api/curtain/reset")
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(self.j(r)["reset"]["plans_deleted"], 1)
        ov = self.j(self.client.get("/api/curtain/overview"))
        self.assertIsNone(ov["latest_plan"])
        self.assertEqual(ov["events"], [])
        # 实测版本与登记挂位保留（隔离库只有两条种子登记）。
        self.assertEqual(self.j(self.client.get("/api/state"))["state"]["version"], 3)
        positions = self.j(self.client.get("/api/positions"))["positions"]
        self.assertEqual(len(positions), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
