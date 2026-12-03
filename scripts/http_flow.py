#!/usr/bin/env python3
"""关键流程 HTTP 走查脚本（对正在运行的服务执行，不依赖测试框架）。

用法：
    WALL_DB=/tmp/wallflow/wall.db PORT=8010 python3 wsgi.py &
    python3 scripts/http_flow.py --base http://127.0.0.1:8010

覆盖：健康检查 / 首页与静态资源 / 现行实测种子 / 试挂（晒段精确值、安全位、
擦边）/ 超墙拒绝 / 晒位登记被 422 拒收且不入库 / 安全位登记成功 /
四类无效校正全部 400 且沿用 v1 / 有效校正切 v2 / 待挪清单按现行实测派生 /
失败校正后仍为 v2。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

SUN_RECT = {"x": 150, "y": 120, "w": 80, "h": 60}
A01 = {"x": 280, "y": 180, "w": 100, "h": 70}
EDGE_RECT = {"x": 370, "y": 50, "w": 30, "h": 80}
SAFE_NEW = {"x": 300, "y": 180, "w": 80, "h": 60}

V2 = {
    "wall_width": 400,
    "wall_height": 260,
    "spot_width": 120,
    "spot_height": 80,
    "note": "走查校正：光斑改向右下，应使 A-01 进入待挪",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}

BAD_CORRECTIONS = [
    ("宽高为 0", {"wall_width": 0, "wall_height": 260, "spot_width": 120,
                  "spot_height": 80, "points": V2["points"]}),
    ("时刻重复", {"wall_width": 400, "wall_height": 260, "spot_width": 120,
                  "spot_height": 80, "points": [
                      {"t": "09:00:00", "x": 1, "y": 1},
                      {"t": "09:00:00", "x": 2, "y": 2}]}),
    ("时刻不可解析", {"wall_width": 400, "wall_height": 260, "spot_width": 120,
                      "spot_height": 80, "points": [
                          {"t": "昨天", "x": 1, "y": 1},
                          {"t": "09:10:00", "x": 2, "y": 2}]}),
    ("测点不足", {"wall_width": 400, "wall_height": 260, "spot_width": 120,
                  "spot_height": 80, "points": [{"t": "09:00:00", "x": 1, "y": 1}]}),
]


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
    ap.add_argument("--base", default="http://127.0.0.1:8010")
    args = ap.parse_args()
    c = Client(args.base)
    passed = 0
    failed = 0

    def step(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✅ {name}" + (f" — {detail}" if detail else ""))
        else:
            failed += 1
            print(f"  ❌ {name}" + (f" — {detail}" if detail else ""))

    print(f"== 关键流程走查：{args.base} ==")

    status, body = c.call("GET", "/api/health")
    step("GET /api/health 200", status == 200 and body.get("ok"), f"status={status}")

    status, html = c.call("GET", "/", raw=True)
    step("首页 HTML 200 且含标题", status == 200 and "窗光直晒核对页" in html, f"status={status}")
    status, js = c.call("GET", "/static/app.js", raw=True)
    step("静态 app.js 可访问且含框选/核对逻辑",
         status == 200 and "runCheck" in js and "wallSvg" in js and "pointerdown" in js,
         f"{len(js)} bytes")
    status, css = c.call("GET", "/static/styles.css", raw=True)
    step("静态 styles.css 可访问", status == 200 and "wall-svg" in css, f"{len(css)} bytes")

    status, body = c.call("GET", "/api/state")
    s = body.get("state", {})
    step("种子现行实测为 v1、5 个测点、区间 09:00–10:20",
         status == 200 and s.get("version") == 1 and len(s.get("points", [])) == 5
         and s["range"]["start_label"] == "09:00:00"
         and s["range"]["end_label"] == "10:20:00",
         f"v{s.get('version')}, {len(s.get('points', []))} points")

    status, body = c.call("POST", "/api/check", SUN_RECT)
    p = body.get("periods", [{}])[0] if body.get("periods") else {}
    step("试挂晒位：1 段直晒 09:06:40–10:13:20（4000s）",
         status == 200 and body.get("sunlit") and len(body.get("periods", [])) == 1
         and abs(p.get("start", 0) - 32800) < 1e-6
         and abs(p.get("end", 0) - 36800) < 1e-6
         and p.get("start_label") == "09:06:40" and p.get("end_label") == "10:13:20",
         f"{p.get('start_label')}–{p.get('end_label')} / {p.get('duration_label')}")

    status, body = c.call("POST", "/api/check", A01)
    step("种子 A-01（右下）按 v1 全程不晒", status == 200 and not body.get("sunlit")
         and body.get("periods") == [])

    status, body = c.call("POST", "/api/check", EDGE_RECT)
    step("擦边情形（末测点共边）不计直晒", status == 200 and not body.get("sunlit"),
         f"periods={body.get('periods')}")

    status, body = c.call("POST", "/api/check", {"x": 390, "y": 0, "w": 50, "h": 50})
    step("挂位超出墙范围被 400 拒绝", status == 400 and not body.get("ok"), body.get("error", ""))

    status, body = c.call("POST", "/api/positions",
                          {"name": "走查应被拒收的晒位", **SUN_RECT})
    step("晒位登记返回 422 SUNLIT_REJECTED",
         status == 422 and body.get("code") == "SUNLIT_REJECTED", body.get("error", ""))

    status, body = c.call("GET", "/api/positions")
    names = [p["name"] for p in body.get("positions", [])]
    step("被拒晒位未入库（仍只有 2 条种子登记）", len(names) == 2
         and "走查应被拒收的晒位" not in names, str(names))

    status, body = c.call("POST", "/api/positions",
                          {"name": "走查安全位 T2", **SAFE_NEW})
    step("全程不晒位置登记成功 201",
         status == 201 and body.get("ok") and body["position"]["meas_version"] == 1,
         body.get("message", ""))

    for label, payload in BAD_CORRECTIONS:
        status, body = c.call("POST", "/api/correct", payload)
        step(f"无效校正被拒（{label}）-> 400", status == 400 and not body.get("ok"),
             "; ".join(body.get("errors", [])[:2]) or body.get("error", ""))

    status, body = c.call("GET", "/api/state")
    step("全部校正失败后现行实测仍为 v1", body["state"]["version"] == 1,
         f"version={body['state']['version']}")
    status, body = c.call("GET", "/api/tomove")
    step("v1 下待挪清单为空", status == 200 and body["count"] == 0, f"count={body.get('count')}")

    status, body = c.call("POST", "/api/correct", V2)
    step("有效校正提交成功并切换 v2", status == 200 and body.get("state", {}).get("version") == 2,
         body.get("message", ""))

    status, body = c.call("GET", "/api/tomove")
    items = {it["name"]: it for it in body.get("items", [])}
    a01 = items.get("挂位 A-01 · 右下", {})
    ps = a01.get("periods", [{}])
    p0 = ps[0] if ps else {}
    step("待挪清单按现行 v2 派生：A-01 在列且时段 09:50:00–10:20:00",
         body.get("active_version") == 2 and "挂位 A-01 · 右下" in items
         and "挂位 A-02 · 左上" not in items
         and len(ps) == 1 and p0.get("start_label") == "09:50:00"
         and p0.get("end_label") == "10:20:00"
         and abs(p0.get("duration", 0) - 1800) < 1e-6,
         f"A-01: {p0.get('start_label')}–{p0.get('end_label')} {p0.get('duration_label')}; "
         f"待挪 {body.get('count')} 条: {list(items)}")

    status, body = c.call("POST", "/api/check", A01)
    p = body.get("periods", [{}])[0] if body.get("periods") else {}
    step("同一份现行实测驱动试挂核对：A-01 现在晒 09:50–10:20",
         body.get("sunlit") and p.get("start_label") == "09:50:00"
         and p.get("end_label") == "10:20:00")

    status, body = c.call("GET", "/api/positions")
    pos = body.get("positions", [])
    step("原登记全部保留（3 条），入账版本快照仍为 v1",
         len(pos) == 3 and all(p["meas_version"] == 1 for p in pos),
         f"{[(p['id'], p['name'], p['meas_version'], p['sunlit']) for p in pos]}")

    status, body = c.call("POST", "/api/correct", {"points": []})
    step("v2 之后再提交空校正仍被拒", status == 400)
    status, body = c.call("GET", "/api/state")
    step("校正失败沿用原实测：版本仍为 v2", body["state"]["version"] == 2)

    print(f"\n== 结果：{passed} 通过 / {failed} 失败 ==")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
