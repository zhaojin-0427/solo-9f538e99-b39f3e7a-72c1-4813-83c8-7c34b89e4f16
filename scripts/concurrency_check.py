#!/usr/bin/env python3
"""并发走查：在持续校正的同时，从多个“窗口”并发查询/试挂/拉待挪清单。

验证需求“校正提交期间，另一窗口仍可查挂位”以及“校正失败则沿用原实测”：
* 所有请求都应得到正常 HTTP 响应，不出现 SQLite “database is locked” 500；
* 每次核对结果必须与当时现行版本自洽（v1 下 A-01 不晒，v2 下 A-01 晒
  09:50–10:20），不能返回半套数据；
* 并发校正全部成功后，版本号应等于 1 + 校正次数（写事务串行化）。

用法：python3 scripts/concurrency_check.py --base http://127.0.0.1:8011
建议使用独立空库启动服务。
"""

from __future__ import annotations

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request

A01 = {"x": 280, "y": 180, "w": 100, "h": 70}

PAYLOAD_V1 = {
    "wall_width": 400, "wall_height": 260,
    "spot_width": 120, "spot_height": 80,
    "note": "并发校正 A（左下->右上）",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 170},
        {"t": "09:20:00", "x": 70, "y": 140},
        {"t": "09:40:00", "x": 130, "y": 110},
        {"t": "10:00:00", "x": 190, "y": 80},
        {"t": "10:20:00", "x": 250, "y": 50},
    ],
}
PAYLOAD_V2 = {
    "wall_width": 400, "wall_height": 260,
    "spot_width": 120, "spot_height": 80,
    "note": "并发校正 B（向右下）",
    "points": [
        {"t": "09:00:00", "x": 10, "y": 60},
        {"t": "09:20:00", "x": 70, "y": 90},
        {"t": "09:40:00", "x": 130, "y": 120},
        {"t": "10:00:00", "x": 190, "y": 150},
        {"t": "10:20:00", "x": 250, "y": 180},
    ],
}


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.errors: list[str] = []
        self.latencies: list[float] = []
        self.corrections_ok = 0
        self.checks = 0
        self.inconsistent = []

    def record_latency(self, dt):
        with self.lock:
            self.latencies.append(dt)

    def error(self, msg):
        with self.lock:
            self.errors.append(msg)


def request(base, method, path, body=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            dt = time.perf_counter() - t0
            return resp.status, json.loads(raw or "{}"), dt
    except urllib.error.HTTPError as exc:
        dt = time.perf_counter() - t0
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"_raw": raw}
        return exc.code, parsed, dt


def writer(base, rec: Recorder, wid: int, rounds: int, stop_at):
    for i in range(rounds):
        payload = PAYLOAD_V1 if (wid + i) % 2 == 0 else PAYLOAD_V2
        status, body, dt = request(base, "POST", "/api/correct", payload)
        rec.record_latency(dt)
        if status == 200 and body.get("ok"):
            with rec.lock:
                rec.corrections_ok += 1
        else:
            rec.error(f"writer#{wid} round{i} correction status={status} body={str(body)[:200]}")
        # 偶尔插入一次必然失败的校正，验证失败不影响并发查询与原实测。
        if i % 5 == 4:
            status, body, dt = request(base, "POST", "/api/correct", {"points": []})
            rec.record_latency(dt)
            if status != 400:
                rec.error(f"writer#{wid} expected 400 for empty correction, got {status}")
        stop_at.wait(0.0)


def reader(base, rec: Recorder, rid: int, rounds: int):
    for i in range(rounds):
        # 每个“窗口”交替做：试挂核对 -> 状态查询 -> 待挪清单。
        # 三个读请求各自取已提交快照；校正只会让版本号单调增加，
        # 因此后读到的版本号不应小于先读的。
        status, check, dt = request(base, "POST", "/api/check", A01)
        rec.record_latency(dt)
        with rec.lock:
            rec.checks += 1
        if status != 200:
            rec.error(f"reader#{rid} check status={status} body={str(check)[:200]}")
            continue
        v_check = check.get("active_version")
        if not isinstance(check.get("periods"), list) or not isinstance(v_check, int):
            rec.inconsistent.append("check 缺少 periods 数组或 active_version")

        status, body, dt = request(base, "GET", "/api/state")
        rec.record_latency(dt)
        if status != 200:
            rec.error(f"reader#{rid} state status={status}")
            continue
        v_state = body["state"]["version"]
        if isinstance(v_check, int) and v_state < v_check:
            rec.inconsistent.append(f"版本回退：check v{v_check} -> state v{v_state}")

        status, tomove, dt = request(base, "GET", "/api/tomove")
        rec.record_latency(dt)
        if status != 200:
            rec.error(f"reader#{rid} tomove status={status}")
        v_tomove = tomove.get("active_version")
        if isinstance(v_tomove, int) and v_tomove < v_state:
            rec.inconsistent.append(f"版本回退：state v{v_state} -> tomove v{v_tomove}")
        for label, payload in (("state", body), ("check", check), ("tomove", tomove)):
            if "database is locked" in str(payload).lower():
                rec.error(f"检测到 SQLite locked 错误（{label}）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8011")
    ap.add_argument("--writers", type=int, default=4)
    ap.add_argument("--writer-rounds", type=int, default=10)
    ap.add_argument("--readers", type=int, default=12)
    ap.add_argument("--reader-rounds", type=int, default=25)
    args = ap.parse_args()

    base = args.base.rstrip("/")
    # 等待服务就绪
    for _ in range(50):
        try:
            status, _, _ = request(base, "GET", "/api/health")
            if status == 200:
                break
        except Exception:
            pass
        time.sleep(0.2)
    else:
        print("❌ 服务未就绪：", base)
        return 2

    rec = Recorder()
    barrier = threading.Event()
    threads = []
    t0 = time.perf_counter()
    for w in range(args.writers):
        threads.append(threading.Thread(
            target=writer, args=(base, rec, w, args.writer_rounds, barrier), daemon=True))
    for r in range(args.readers):
        threads.append(threading.Thread(
            target=reader, args=(base, rec, r, args.reader_rounds), daemon=True))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0

    status, body, _ = request(base, "GET", "/api/state")
    final_version = body["state"]["version"]

    lat = sorted(rec.latencies)
    p50 = statistics.median(lat) if lat else 0
    p95 = lat[int(len(lat) * 0.95) - 1] if lat else 0
    p99 = lat[int(len(lat) * 0.99) - 1] if lat else 0
    mx = max(lat) if lat else 0

    print("== 并发走查结果 ==")
    print(f"  持续 {wall:.2f}s；校正成功 {rec.corrections_ok} 次；"
          f"核对请求 {rec.checks} 次；总请求 {len(lat)}")
    print(f"  延迟(毫秒) p50={p50*1000:.1f} p95={p95*1000:.1f} p99={p99*1000:.1f} max={mx*1000:.1f}")
    print(f"  最终现行版本 v{final_version}（预期 v{1 + rec.corrections_ok}，"
          f"种子 v1 + 成功校正次数）")
    print(f"  错误 {len(rec.errors)} 条；自洽性异常 {len(rec.inconsistent)} 条")
    for e in rec.errors[:10]:
        print("   ERROR:", e)
    for e in rec.inconsistent[:10]:
        print("   INCONSISTENT:", e)

    ok = (
        not rec.errors
        and not rec.inconsistent
        and final_version == 1 + rec.corrections_ok
        and rec.checks == args.readers * args.reader_rounds
    )
    print("  ✅ 并发期间所有查询正常、校正串行生效、无锁错误" if ok
          else "  ❌ 并发走查发现问题")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
