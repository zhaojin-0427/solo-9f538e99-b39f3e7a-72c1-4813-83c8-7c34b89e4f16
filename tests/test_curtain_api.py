"""值班排帘 API 端到端测试（Flask test_client + 独立临时 SQLite）。

流程：v1 登记“早晒位 P1”-> 校正 v2（A-01、P1 被晒）-> 生成排帘表 ->
按时序记实际开合 -> 续排照扣已用次数 -> 冲突（次数/开帘间隔）->
校正或新增开合记录后旧表标“待重排”-> 重建 app 后数据仍在。

注意：路由层通过 ``WALL_DB`` 环境变量定位 SQLite，本类在 setUpClass 里
指向自己的临时库（各测试类顺序执行，互不干扰）。
"""

import os
import tempfile
import unittest

from app import create_app  # noqa: E402

V2_CORRECTION = {
    "wall_width": 400,
    "wall_height": 260,
    "spot_width": 120,
    "spot_height": 80,
    "note": "排帘测试校正：光斑改向右下",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}

# v1 下全程不晒、v2 下 09:00–09:20 直晒的“早晒位”
P1_RECT = {"x": 10, "y": 60, "w": 60, "h": 50}


class CurtainApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="wall-curtain-test-")
        cls.db_path = os.path.join(cls._tmp, "curtain_test.db")
        os.environ["WALL_DB"] = cls.db_path
        cls.app = create_app(db_path=cls.db_path)
        cls.client = cls.app.test_client()

    def j(self, resp):
        return resp.get_json()

    # ---------------- 准备：v1 登记 P1，校正到 v2 ---------------- #

    def test_01_seed_state(self):
        s = self.j(self.client.get("/api/state"))["state"]
        self.assertEqual(s["version"], 1)
        # 初始无开合记录、无排帘表
        ev = self.j(self.client.get("/api/curtain/events"))
        self.assertEqual(ev["events"], [])
        sched = self.j(self.client.get("/api/schedule"))
        self.assertIsNone(sched["schedule"])

    def test_02_register_p1_and_correct_v2(self):
        r = self.client.post("/api/positions", json={"name": "早晒位 P1", **P1_RECT})
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        self.__class__.p1_id = self.j(r)["position"]["id"]

        r = self.client.post("/api/correct", json=V2_CORRECTION)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.j(r)["state"]["version"], 2)

        positions = self.j(self.client.get("/api/positions"))["positions"]
        by_name = {p["name"]: p for p in positions}
        self.assertTrue(by_name["挂位 A-01 · 右下"]["sunlit"])
        self.assertTrue(by_name["早晒位 P1"]["sunlit"])
        self.assertFalse(by_name["挂位 A-02 · 左上"]["sunlit"])
        self.__class__.a01_id = by_name["挂位 A-01 · 右下"]["id"]

    # ---------------- 开合记录校验 ---------------- #

    def test_03_event_validation(self):
        # 首条必须是合帘（班首帘已开）
        r = self.client.post("/api/curtain/events", json={"t": "09:05:00", "action": "open"})
        self.assertEqual(r.status_code, 409)
        # 非法 action
        r = self.client.post("/api/curtain/events", json={"t": "09:05:00", "action": "half"})
        self.assertEqual(r.status_code, 400)
        # 时刻超出本班区间
        r = self.client.post("/api/curtain/events", json={"t": "11:00:00", "action": "close"})
        self.assertEqual(r.status_code, 400)
        # 时刻不可解析
        r = self.client.post("/api/curtain/events", json={"t": "中午", "action": "close"})
        self.assertEqual(r.status_code, 400)
        # 上述全部失败后仍无记录
        ev = self.j(self.client.get("/api/curtain/events"))
        self.assertEqual(ev["events"], [])

    def test_04_record_events_in_order(self):
        r = self.client.post("/api/curtain/events", json={"t": "09:00:00", "action": "close"})
        self.assertEqual(r.status_code, 201)
        # 重复合帘 -> 409
        r = self.client.post("/api/curtain/events", json={"t": "09:05:00", "action": "close"})
        self.assertEqual(r.status_code, 409)
        # 开帘
        r = self.client.post("/api/curtain/events", json={"t": "09:20:00", "action": "open"})
        self.assertEqual(r.status_code, 201)
        # 时序倒退 -> 409
        r = self.client.post("/api/curtain/events", json={"t": "09:10:00", "action": "close"})
        self.assertEqual(r.status_code, 409)

        ev = self.j(self.client.get("/api/curtain/events?now=09:30:00"))
        self.assertEqual(len(ev["events"]), 2)
        d = ev["derived"]
        self.assertFalse(d["closed_now"])
        self.assertEqual(d["used_closes"], 1)
        self.assertEqual(d["last_open_label"], "09:20:00")

    # ---------------- 排帘 ---------------- #

    def test_05_schedule_validation(self):
        base = {"now": "09:00:00", "max_closes": 3, "min_open_seconds": 600}
        # 空选择
        r = self.client.post("/api/schedule", json={**base, "position_ids": []})
        self.assertEqual(r.status_code, 400)
        # 不存在的挂位
        r = self.client.post("/api/schedule", json={**base, "position_ids": [9999]})
        self.assertEqual(r.status_code, 404)
        # 当前时刻超出本班
        r = self.client.post(
            "/api/schedule",
            json={**base, "position_ids": [self.a01_id], "now": "08:00:00"},
        )
        self.assertEqual(r.status_code, 400)
        # 次数为负
        r = self.client.post(
            "/api/schedule",
            json={**base, "position_ids": [self.a01_id], "max_closes": -1},
        )
        self.assertEqual(r.status_code, 400)
        # 间隔为负
        r = self.client.post(
            "/api/schedule",
            json={**base, "position_ids": [self.a01_id], "min_open_seconds": -5},
        )
        self.assertEqual(r.status_code, 400)

    def test_06_generate_schedule_two_windows(self):
        # 09:00 已记「合帘」-> 排表时帘正合着：首段保持合帘不耗次数（续排照扣已用 1 次）。
        r = self.client.post(
            "/api/schedule",
            json={
                "position_ids": [self.a01_id, self.p1_id],
                "now": "09:00:00",
                "max_closes": 3,
                "min_open_seconds": 600,
            },
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        res = self.j(r)["result"]
        self.assertTrue(res["feasible"])
        self.assertEqual(res["assumed_state_at_now"], "closed")
        self.assertEqual(res["mode"], "continue")
        self.assertEqual(res["used_closes"], 1)
        self.assertEqual(res["closes_planned"], 1)
        self.assertEqual(res["closes_remaining_after"], 1)
        self.assertEqual(res["total_closed_seconds"], 3000.0)
        acts = [(a["t_label"], a["action"]) for a in res["actions"]]
        self.assertEqual(
            acts,
            [
                ("09:20:00", "open"),
                ("09:50:00", "close"),
                ("10:20:00", "open"),
            ],
        )
        ivs = [(iv["start_label"], iv["end_label"]) for iv in res["closed_intervals"]]
        self.assertEqual(ivs, [("09:00:00", "09:20:00"), ("09:50:00", "10:20:00")])
        covers = [iv["covers"] for iv in res["closed_intervals"]]
        self.assertEqual(covers, [["早晒位 P1"], ["挂位 A-01 · 右下"]])

        # 最新排帘表：依据未变，非待重排
        s = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertIsNotNone(s)
        self.assertFalse(s["stale"])
        self.assertEqual(s["meas_version"], 2)
        self.assertEqual(s["events_last_id"], 2)

    def test_07_reschedule_deducts_used_closes(self):
        # 续排：now=09:30，帘开（09:20 开），剩 2 次；只余 A-01 一段晒。
        r = self.client.post(
            "/api/schedule",
            json={
                "position_ids": [self.a01_id, self.p1_id],
                "now": "09:30:00",
                "max_closes": 3,
                "min_open_seconds": 600,
            },
        )
        self.assertEqual(r.status_code, 200)
        res = self.j(r)["result"]
        self.assertTrue(res["feasible"])
        self.assertEqual(res["used_closes"], 1)
        self.assertEqual(res["closes_planned"], 1)
        self.assertEqual(res["closes_remaining_after"], 1)
        acts = [(a["t_label"], a["action"]) for a in res["actions"]]
        self.assertEqual(acts, [("09:50:00", "close"), ("10:20:00", "open")])

    def test_08_conflict_quota_exhausted(self):
        r = self.client.post(
            "/api/schedule",
            json={
                "position_ids": [self.a01_id],
                "now": "09:30:00",
                "max_closes": 1,  # 已用 1 次 -> 剩余 0
                "min_open_seconds": 600,
            },
        )
        self.assertEqual(r.status_code, 409)
        body = self.j(r)
        self.assertEqual(body["code"], "SCHEDULE_CONFLICT")
        self.assertFalse(body["result"]["feasible"])
        self.assertIn("剩余合帘次数不足", body["result"]["conflicts"][0])

    def test_09_conflict_min_open(self):
        # 补记 09:40 合、09:45 开；09:45 续排：间隔 10 分钟 -> 最早 09:55 合，
        # 但 09:50 起有晒 -> 冲突。
        r = self.client.post("/api/curtain/events", json={"t": "09:40:00", "action": "close"})
        self.assertEqual(r.status_code, 201)
        r = self.client.post("/api/curtain/events", json={"t": "09:45:00", "action": "open"})
        self.assertEqual(r.status_code, 201)
        r = self.client.post(
            "/api/schedule",
            json={
                "position_ids": [self.a01_id],
                "now": "09:45:00",
                "max_closes": 5,
                "min_open_seconds": 600,
            },
        )
        self.assertEqual(r.status_code, 409)
        body = self.j(r)
        self.assertEqual(body["result"]["conflict_kind"], "min_open")
        self.assertIn("09:55:00", body["result"]["conflicts"][0])
        self.assertIn("09:50:00", body["result"]["conflicts"][0])

    # ---------------- 待重排 ---------------- #

    def test_10_stale_after_new_event(self):
        # test_09 生成的冲突表依据 events_last_id=4；再记一条 -> 待重排。
        before = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertFalse(before["stale"])
        r = self.client.post("/api/curtain/events", json={"t": "09:55:00", "action": "close"})
        self.assertEqual(r.status_code, 201)
        after = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertTrue(after["stale"])
        self.assertTrue(any("开合记录" in x for x in after["stale_reasons"]))

    def test_11_stale_after_correction(self):
        # 重新生成一份（依据 v2 + 最新记录），然后校正到 v3 -> 待重排。
        r = self.client.post(
            "/api/schedule",
            json={
                "position_ids": [self.a01_id],
                "now": "09:55:00",
                "max_closes": 5,
                "min_open_seconds": 600,
            },
        )
        self.assertEqual(r.status_code, 200)  # 帘已合（09:55），保持即可
        s = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertFalse(s["stale"])

        v3 = dict(V2_CORRECTION, note="v3 再校正")
        r = self.client.post("/api/correct", json=v3)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.j(r)["state"]["version"], 3)

        s = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertTrue(s["stale"])
        self.assertTrue(any("v2" in x and "v3" in x for x in s["stale_reasons"]))

    def test_12_clear_events_and_persistence(self):
        # 清空记录（换班/演示重置）
        r = self.client.delete("/api/curtain/events")
        self.assertEqual(r.status_code, 200)
        ev = self.j(self.client.get("/api/curtain/events"))
        self.assertEqual(ev["events"], [])
        # 清空后旧表依据不再一致 -> 待重排
        s = self.j(self.client.get("/api/schedule"))["schedule"]
        self.assertTrue(s["stale"])

        # 重建 app（模拟重启）：排帘表与实测版本仍在
        app2 = create_app(db_path=self.db_path)
        c2 = app2.test_client()
        s2 = c2.get("/api/schedule").get_json()["schedule"]
        self.assertIsNotNone(s2)
        self.assertEqual(s2["id"], s["id"])
        self.assertEqual(c2.get("/api/state").get_json()["state"]["version"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
