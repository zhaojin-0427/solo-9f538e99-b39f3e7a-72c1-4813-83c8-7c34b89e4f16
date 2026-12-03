#!/usr/bin/env python3
"""帘控排表关键流程 HTTP 走查（对正在运行的服务执行，不依赖测试框架）。

用法（先以全新库启动服务）：
    rm -rf /tmp/curtainflow && mkdir -p /tmp/curtainflow
    WALL_DB=/tmp/curtainflow/wall.db PORT=8020 python3 wsgi.py &
    python3 scripts/curtain_flow.py --base http://127.0.0.1:8020

覆盖：
  页面/静态资源含帘控面板 -> 空总览 -> v1 无晒无需合帘 -> v2 校正使 A-01 直晒 ->
  最优单块排表（09:50–10:20，30 分，1 次）-> 记录实际合帘 -> 10:00 续排按实际帘态
  只建议 10:20 开帘、已用次数照扣 -> 次数为 0 冲突 -> 开帘冷却冲突（含最早合帘时刻）->
  展示前核对依据（一致/变化标待重排）-> V3 双窗拆分最优 -> 冷却强制合并 -> 历史列表。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

V2 = {
    "wall_width": 400, "wall_height": 260, "spot_width": 120, "spot_height": 80,
    "note": "帘控走查校正 v2：光斑向右下",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}

V3 = {
    "wall_width": 400, "wall_height": 260, "spot_width": 120, "spot_height": 80,
    "note": "帘控走查校正 v3：两段分离直晒",
    "points": [
        {"t": "09:00:00", "x": 60, "y": 60},
        {"t": "09:20:00", "x": 200, "y": 200},
        {"t": "09:40:00", "x": 60, "y": 60},
        {"t": "10:00:00", "x": 200, "y": 200},
        {"t": "10:20:00", "x": 300, "y": 220},
    ],
}


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None, raw=False):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                text = resp.read().decode("utf-8")
                return resp.status, (text if raw else json.loads(text or "{}"))
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(text)
            except json.JSONDecodeError:
                return exc.code, {"_raw": text}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8020")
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

    print(f"== 帘控排表关键流程走查：{args.base} ==")

    status, body = c.call("GET", "/api/health")
    step("健康检查 200", status == 200 and body.get("ok"), f"status={status}")

    status, html = c.call("GET", "/", raw=True)
    step("首页含帘控排表面板与 curtain.js",
         status == 200 and "帘控排表" in html and "/static/curtain.js" in html
         and "curPlanBtn" in html, f"{len(html)} bytes")
    status, js = c.call("GET", "/static/curtain.js", raw=True)
    step("curtain.js 可访问且含排表/记录逻辑",
         status == 200 and "createCurtainPlan" in js and "curtainTimelineSvg" in js,
         f"{len(js)} bytes")
    status, css = c.call("GET", "/static/styles.css", raw=True)
    step("styles.css 含帘控样式", status == 200 and "cur-timeline" in css)

    status, body = c.call("GET", "/api/state")
    step("种子现行实测 v1、区间 09:00–10:20",
         body["state"]["version"] == 1
         and body["state"]["range"]["start_label"] == "09:00:00"
         and body["state"]["range"]["end_label"] == "10:20:00")

    status, body = c.call("GET", "/api/curtain/overview")
    step("初始帘控总览：无排表、无记录、帘态开、已用 0",
         status == 200 and body["latest_plan"] is None and body["events"] == []
         and body["derived"]["state"] == "open" and body["derived"]["used_closes"] == 0)

    # 1) v1 下种子挂位全程不晒 -> 空表（无需合帘）
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1, 2], "now": "09:00:00",
                           "max_closes": 3, "min_open_gap": 300})
    step("v1 选 A-01/A-02 排表：可行且 0 次合帘（无直晒）",
         status == 200 and body["plan"]["result"]["summary"]["planned_closes"] == 0
         and body["plan"]["result"]["blocks"] == []
         and "无需合帘" in body["message"], body.get("message", "")[:60])

    # 2) 校正到 v2 -> 旧表自动标待重排
    status, body = c.call("POST", "/api/correct", V2)
    step("提交 v2 校正成功", status == 200 and body["state"]["version"] == 2)
    status, ov = c.call("GET", "/api/curtain/overview")
    lp = ov["latest_plan"]
    step("校正后旧表 #1 自动标记 stale（依据 v1→v2）",
         lp["id"] == 1 and lp["status"] == "stale"
         and ov["basis_check"]["changed"] and "v1" in ov["basis_check"]["reasons"][0],
         lp.get("stale_reason", "")[:70])

    # 3) v2 + A-01 -> 最优单块 09:50–10:20
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:00:00",
                           "max_closes": 3, "min_open_gap": 300})
    p = body.get("plan", {})
    res = p.get("result", {})
    s = res.get("summary", {})
    acts = res.get("actions", [])
    step("v2 选 A-01 排表：1 个计划合帘块、剩余合帘 30 分（1800s）",
         status == 200 and s.get("planned_closes") == 1
         and abs(s.get("total_closed_seconds", 0) - 1800) < 1e-6
         and res["blocks"][0]["start_label"] == "09:50:00"
         and res["blocks"][0]["end_label"] == "10:20:00",
         f"{s.get('total_closed_label')}, closes={s.get('planned_closes')}")
    step("动作序列为 09:50 合帘 / 10:20 开帘",
         [(a["type"], a["t_label"]) for a in acts] ==
         [("close", "09:50:00"), ("open", "10:20:00")],
         str([(a["type"], a["t_label"]) for a in acts]))
    step("排表持久化且 basis_version=2、状态 current",
         p.get("status") == "current" and p.get("basis_version") == 2 and p.get("id") == 2)

    # 4) 记录实际合帘 09:50
    status, body = c.call("POST", "/api/curtain/events",
                          {"kind": "close", "t": "09:50:00", "note": "走查实际合帘"})
    step("记录实际合帘 201，推导帘态=已合、已用 1 次、旧表标 stale",
         status == 201 and body["derived"]["state"] == "closed"
         and body["derived"]["used_closes"] == 1
         and body["latest_plan_marked_stale"] is True,
         body.get("message", ""))

    # 5) 10:00 续排：按实际帘态，不新增合帘，建议 10:20 开帘，剩余 20 分
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "10:00:00",
                           "max_closes": 3, "min_open_gap": 300})
    res = body.get("plan", {}).get("result", {})
    s = res.get("summary", {})
    acts = res.get("actions", [])
    step("10:00 续排：实际已合、已用次数照扣、新增合帘 0、剩余 20 分",
         status == 200 and res["derived"]["state"] == "closed"
         and res["derived"]["used_closes"] == 1
         and s.get("planned_closes") == 0
         and abs(s.get("total_closed_seconds", 0) - 1200) < 1e-6,
         f"rem={s.get('total_closed_label')}, new={s.get('planned_closes')}")
    step("续排首动作是 10:20 开帘（覆盖到直晒结束）",
         acts and acts[0]["type"] == "open" and acts[0]["t_label"] == "10:20:00",
         str([(a["type"], a["t_label"]) for a in acts]))

    # 6) 新班重置后：次数 0 冲突
    status, body = c.call("POST", "/api/curtain/reset")
    step("开始新班重置帘控数据（实测/挂位保留）",
         status == 200 and body["reset"]["events_deleted"] >= 1
         and body["reset"]["plans_deleted"] >= 1, body.get("message", ""))
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:00:00",
                           "max_closes": 0, "min_open_gap": 0})
    codes = [x["code"] for x in body.get("conflicts", [])]
    step("上限 0 且有直晒 -> 409 NO_CLOSE_BUDGET 并说明冲突",
         status == 409 and body.get("code") == "SCHEDULE_CONFLICT"
         and "NO_CLOSE_BUDGET" in codes, str(codes))

    # 7) 冷却冲突：09:30 合、09:48 开；09:50 续排，间隔 30 分
    c.call("POST", "/api/curtain/events", {"kind": "close", "t": "09:30:00"})
    c.call("POST", "/api/curtain/events", {"kind": "open", "t": "09:48:00"})
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:50:00",
                           "max_closes": 3, "min_open_gap": 1800})
    conf = body.get("conflicts", [])
    cd = next((x for x in conf if x["code"] == "COOLDOWN_FIRST_CLOSE"), None)
    step("开帘冷却不足 -> 409 COOLDOWN_FIRST_CLOSE，给出最早合帘 10:18",
         status == 409 and cd is not None
         and abs(cd["details"]["earliest_close_t"] - 37080) < 1e-6
         and cd["details"]["shortfall_seconds"] > 0,
         cd["message"][:80] if cd else str(codes))

    # 8) 展示前核对依据：成功排一张表 -> 核对一致；记一条记录 -> 核对发现变化并标 stale
    c.call("POST", "/api/curtain/reset")
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:00:00",
                           "max_closes": 3, "min_open_gap": 0})
    plan_id = body["plan"]["id"]
    status, body = c.call("POST", "/api/curtain/verify-basis")
    step("依据核对：排表刚生成、实测 v2 与记录指纹一致 -> 核对通过",
         status == 200 and body["changed"] is False and "核对通过" in body["message"])
    c.call("POST", "/api/curtain/events", {"kind": "close", "t": "09:50:00"})
    status, body = c.call("POST", "/api/curtain/verify-basis")
    step("记录新开合后核对 -> 依据变化、旧表标待重排",
         status == 200 and body["changed"] is True and body["stale"] is True
         and any("开合记录" in r for r in body["reasons"]), body["message"][:80])

    # 9) 校正 V3 双窗 -> 拆分最优 / 冷却合并
    status, body = c.call("POST", "/api/correct", V3)
    step("提交 V3 双窗校正成功（v3）", status == 200 and body["state"]["version"] == 3)
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:00:00",
                           "max_closes": 3, "min_open_gap": 0})
    res = body["plan"]["result"]
    close_labels = [a["t_label"] for a in res["actions"] if a["type"] == "close"]
    step("V3 无冷却、3 次额度：两段分别合帘 09:14:17 / 09:54:17（最短 37 分 9 秒）",
         status == 200 and res["summary"]["planned_closes"] == 2
         and close_labels == ["09:14:17", "09:54:17"]
         and abs(res["summary"]["total_closed_seconds"] - 2228.571429) < 0.01,
         f"closes={close_labels}, total={res['summary']['total_closed_label']}")
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "09:00:00",
                           "max_closes": 3, "min_open_gap": 1800})
    res = body["plan"]["result"]
    step("V3 间隔 30 分 > 段间间隙 28 分 34 秒 -> 冷却强制合并为一块 09:14:17–10:20",
         status == 200 and res["summary"]["planned_closes"] == 1
         and res["blocks"][0]["start_label"] == "09:14:17"
         and res["blocks"][0]["end_label"] == "10:20:00"
         and res["summary"]["forced_extra_closed_seconds"] > 1700,
         f"extra={res['summary']['forced_extra_closed_label']}")

    # 10) 历史列表
    status, body = c.call("GET", "/api/curtain/plans")
    plans = body.get("plans", [])
    step("排表历史返回多条且带摘要",
         status == 200 and len(plans) >= 3 and all(p.get("summary") for p in plans),
         f"{len(plans)} 张：{[(p['id'], p['status']) for p in plans[:5]]}")

    # 11) 参数校验
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [999], "now": "09:00:00",
                           "max_closes": 1, "min_open_gap": 0})
    step("不存在的挂位 id -> 400", status == 400)
    status, body = c.call("POST", "/api/curtain/plans",
                          {"position_ids": [1], "now": "12:00:00",
                           "max_closes": 1, "min_open_gap": 0})
    step("当前时刻超出测点区间 -> 400", status == 400)

    print(f"\n== 结果：{passed} 通过 / {failed} 失败 ==")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
