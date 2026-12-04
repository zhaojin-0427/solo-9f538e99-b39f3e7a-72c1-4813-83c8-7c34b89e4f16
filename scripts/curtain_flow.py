#!/usr/bin/env python3
"""值班排帘关键流程 HTTP 走查（对正在运行的服务执行，不依赖测试框架）。

用法：
    WALL_DB=/tmp/curtainflow/wall.db PORT=8014 python3 wsgi.py &
    python3 scripts/curtain_flow.py --base http://127.0.0.1:8014

覆盖：v1 登记早晒位 -> 校正 v2 两段晒 -> 生成排帘表（最短合帘）->
时序/交替/范围校验 -> 记实际开合 -> 续排照扣 -> 两类冲突 ->
校正/新增记录后旧表“待重排”-> 清空记录 -> 重启后数据仍在（由调用方重启后
加 --check-persist 复核）。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

V2 = {
    "wall_width": 400,
    "wall_height": 260,
    "spot_width": 120,
    "spot_height": 80,
    "note": "排帘走查 v2：光斑右下，A-01 与 P1 被晒",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}
P1 = {"name": "走查早晒位 P1", "x": 10, "y": 60, "w": 60, "h": 50}


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            except json.JSONDecodeError:
                return exc.code, {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8014")
    ap.add_argument(
        "--check-persist",
        action="store_true",
        help="只做持久化复核（重启后对同一数据库执行）",
    )
    args = ap.parse_args()
    c = Client(args.base)
    passed = failed = 0

    def step(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✅ {name}" + (f" — {detail}" if detail else ""))
        else:
            failed += 1
            print(f"  ❌ {name}" + (f" — {detail}" if detail else ""))

    if args.check_persist:
        print(f"== 排帘持久化复核：{args.base} ==")
        status, body = c.call("GET", "/api/schedule")
        s = body.get("schedule") or {}
        step("重启后最新排帘表仍在（v3 依据、保持合帘方案）",
             status == 200 and s.get("feasible") is True
             and s.get("meas_version") == 3
             and (s.get("result") or {}).get("mode") == "continue",
             f"#{s.get('id')} stale={s.get('stale')}")
        status, body = c.call("GET", "/api/curtain/events")
        step("重启后实际开合记录仍在（5 条）",
             status == 200 and len(body.get("events", [])) == 5,
             f"{len(body.get('events', []))} 条")
        print(f"\n== 结果：{passed} 通过 / {failed} 失败 ==")
        return 1 if failed else 0

    print(f"== 值班排帘走查：{args.base} ==")

    status, body = c.call("GET", "/api/state")
    step("种子现行实测 v1", status == 200 and body["state"]["version"] == 1)

    status, body = c.call("POST", "/api/positions", P1)
    p1_id = (body.get("position") or {}).get("id")
    step("v1 下登记早晒位 P1（全程不晒）", status == 201 and p1_id, body.get("message", ""))

    status, body = c.call("POST", "/api/correct", V2)
    step("校正切换 v2", status == 200 and body["state"]["version"] == 2)

    status, body = c.call("GET", "/api/positions")
    by_name = {p["name"]: p for p in body.get("positions", [])}
    a01 = by_name.get("挂位 A-01 · 右下", {})
    p1 = by_name.get("走查早晒位 P1", {})
    a01_id = a01.get("id")
    step("v2 下 A-01 晒 09:50–10:20、P1 晒 09:00–09:20",
         a01.get("sunlit") and p1.get("sunlit")
         and a01["periods"][0]["start_label"] == "09:50:00"
         and p1["periods"][0]["end_label"] == "09:20:00",
         f"A-01={[(x['start_label'], x['end_label']) for x in a01.get('periods', [])]} "
         f"P1={[(x['start_label'], x['end_label']) for x in p1.get('periods', [])]}")

    # ---- 排帘参数校验 ----
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [], "now": "09:00:00",
                           "max_closes": 3, "min_open_seconds": 600})
    step("未选挂位 -> 400", status == 400)
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "08:00:00",
                           "max_closes": 3, "min_open_seconds": 600})
    step("当前时刻早于首测点 -> 400", status == 400, "; ".join(body.get("errors", [])))
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "09:00:00",
                           "max_closes": -1, "min_open_seconds": 600})
    step("合帘次数为负 -> 400", status == 400)

    # ---- 生成排帘表 ----
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id, p1_id], "now": "09:00:00",
                           "max_closes": 3, "min_open_seconds": 600})
    res = body.get("result", {})
    acts = [(a["t_label"], a["action"]) for a in res.get("actions", [])]
    step("排帘表生成：2 段合帘共 50 分钟、新用 2 次",
         status == 200 and res.get("feasible")
         and res.get("closes_planned") == 2
         and res.get("total_closed_seconds") == 3000.0
         and acts == [("09:00:00", "close"), ("09:20:00", "open"),
                      ("09:50:00", "close"), ("10:20:00", "open")],
         f"{acts} 总时长={res.get('total_closed_label')}")
    covers = [iv.get("covers") for iv in res.get("closed_intervals", [])]
    step("合帘区间标注覆盖挂位（P1 / A-01）",
         covers == [["走查早晒位 P1"], ["挂位 A-01 · 右下"]], str(covers))

    status, body = c.call("GET", "/api/schedule")
    s = body.get("schedule") or {}
    step("最新排帘表依据未变（非待重排）",
         status == 200 and s.get("stale") is False and s.get("meas_version") == 2)

    # ---- 实际开合记录 ----
    status, body = c.call("POST", "/api/curtain/events", {"t": "09:05:00", "action": "open"})
    step("首条记开帘被拒（班首帘已开，须先记合帘）", status == 409, body.get("error", ""))
    status, body = c.call("POST", "/api/curtain/events", {"t": "09:00:00", "action": "close"})
    step("记 09:00 合帘", status == 201, body.get("message", ""))
    status, body = c.call("POST", "/api/curtain/events", {"t": "09:10:00", "action": "close"})
    step("重复合帘被拒（须交替）", status == 409, body.get("error", ""))
    status, body = c.call("POST", "/api/curtain/events", {"t": "09:20:00", "action": "open"})
    step("记 09:20 开帘", status == 201)
    status, body = c.call("POST", "/api/curtain/events", {"t": "09:15:00", "action": "close"})
    step("时序倒退被拒", status == 409, body.get("error", ""))
    status, body = c.call("POST", "/api/curtain/events", {"t": "11:00:00", "action": "close"})
    step("超出本班区间被拒", status == 400, body.get("error", ""))

    status, body = c.call("GET", "/api/curtain/events?now=09:30:00")
    d = body.get("derived", {})
    step("09:30 推导帘态：开帘中、最近开帘 09:20、已用 1 次",
         status == 200 and d.get("closed_now") is False
         and d.get("used_closes") == 1 and d.get("last_open_label") == "09:20:00",
         str(d))

    # ---- 续排照扣 ----
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id, p1_id], "now": "09:30:00",
                           "max_closes": 3, "min_open_seconds": 600})
    res = body.get("result", {})
    acts = [(a["t_label"], a["action"]) for a in res.get("actions", [])]
    step("续排：已用 1 次照扣，再排 1 次合帘（09:50–10:20）",
         status == 200 and res.get("feasible")
         and res.get("used_closes") == 1 and res.get("closes_planned") == 1
         and res.get("closes_remaining_after") == 1
         and acts == [("09:50:00", "close"), ("10:20:00", "open")],
         f"{acts} 剩余={res.get('closes_remaining_after')}")

    # ---- 冲突：次数用完 ----
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "09:30:00",
                           "max_closes": 1, "min_open_seconds": 600})
    step("冲突：上限 1 次已用完 -> 409 并说明",
         status == 409 and body.get("code") == "SCHEDULE_CONFLICT"
         and "剩余合帘次数不足" in (body.get("result", {}).get("conflicts") or [""])[0],
         (body.get("result", {}).get("conflicts") or [""])[0])

    # ---- 冲突：开帘间隔不够 ----
    c.call("POST", "/api/curtain/events", {"t": "09:40:00", "action": "close"})
    c.call("POST", "/api/curtain/events", {"t": "09:45:00", "action": "open"})
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "09:45:00",
                           "max_closes": 5, "min_open_seconds": 600})
    step("冲突：09:45 刚开帘，间隔 10 分钟，赶不上 09:50 的晒 -> 409",
         status == 409 and "09:55:00" in (body.get("result", {}).get("conflicts") or [""])[0],
         (body.get("result", {}).get("conflicts") or [""])[0])

    # ---- 待重排 ----
    # 先按当前依据生成一份可行表（min_open=0，绕开上面的间隔冲突场景）
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "09:45:00",
                           "max_closes": 5, "min_open_seconds": 0})
    res = body.get("result", {})
    step("按当前依据生成可行表（09:50 合、10:20 开）",
         status == 200 and res.get("feasible") and res.get("closes_planned") == 1)
    status, body = c.call("GET", "/api/schedule")
    s = body.get("schedule") or {}
    step("新表依据未变（非待重排）", s.get("stale") is False)

    c.call("POST", "/api/curtain/events", {"t": "09:50:00", "action": "close"})
    status, body = c.call("GET", "/api/schedule")
    s = body.get("schedule") or {}
    step("排表后新增开合记录 -> 旧表待重排",
         s.get("stale") and any("开合记录" in x for x in s.get("stale_reasons", [])),
         "; ".join(s.get("stale_reasons", [])))

    v3 = dict(V2, note="排帘走查 v3：同轨迹再校正")
    status, body = c.call("POST", "/api/correct", v3)
    step("校正 v3 生效", status == 200 and body["state"]["version"] == 3)
    status, body = c.call("GET", "/api/schedule")
    s = body.get("schedule") or {}
    step("校正后旧表待重排（实测 v2->v3 + 记录更新）",
         s.get("stale") and any("v2" in x and "v3" in x for x in s.get("stale_reasons", []))
         and any("开合记录" in x for x in s.get("stale_reasons", [])),
         "; ".join(s.get("stale_reasons", [])))

    # 依据 v3 + 实际帘态（09:50 已合）重排：保持合帘到末测点即可
    status, body = c.call("POST", "/api/schedule",
                          {"position_ids": [a01_id], "now": "09:55:00",
                           "max_closes": 5, "min_open_seconds": 600})
    res = body.get("result", {})
    step("按 v3 + 实际帘态（已合）重排：保持合帘到末测点，0 次新合帘",
         status == 200 and res.get("feasible") and res.get("closes_planned") == 0
         and res.get("mode") == "continue",
         f"mode={res.get('mode')} 总时长={res.get('total_closed_label')}")
    status, body = c.call("GET", "/api/schedule")
    s = body.get("schedule") or {}
    step("重排后新表依据最新（非待重排）",
         s.get("stale") is False and s.get("meas_version") == 3
         and s.get("events_last_id") == 5)

    print(f"\n== 结果：{passed} 通过 / {failed} 失败 ==")
    print("提示：重启服务后用 --check-persist 复核持久化。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
