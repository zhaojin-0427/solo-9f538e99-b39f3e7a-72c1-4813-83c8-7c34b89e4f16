"""帘控排表 JSON API（值班员功能）。

端点
----
* ``GET  /api/curtain/overview``  开合记录 + 推导帘态 + 最新排表 + 依据核对
* ``POST /api/curtain/plans``     选挂位 + 当前时刻 + 次数上限 + 开帘间隔 -> 最优排表
* ``GET  /api/curtain/plans``     历史排表（摘要）
* ``POST /api/curtain/events``    记录一条实际开/合帘（时序流水）
* ``POST /api/curtain/verify-basis``  展示前核对实测版本与开合依据，变化则标待重排
* ``POST /api/curtain/reset``     开始新班：清空帘控记录与排表（实测/挂位不动）

排表为纯计算 + 持久化：不可行返回 409 ``SCHEDULE_CONFLICT`` 与结构化冲突明细，
不写排表行；参数错误返回 400。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from flask import Blueprint, jsonify, request

from . import curtain, db
from .geom import Rect, analyze, format_clock, parse_time, TimeParseError
from .routes import _active_context, _fail, _meas_points, _ok

logger = logging.getLogger("wallcurtain")
curtain_bp = Blueprint("curtain", __name__, url_prefix="/api/curtain")

MAX_POSITIONS = 200
TIME_RANGE_EPS = 1e-6


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #


def _event_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "kind_label": "合帘" if row["kind"] == curtain.CLOSE else "开帘",
        "t": row["t"],
        "t_label": row["t_label"] or format_clock(row["t"]),
        "note": row["note"] or "",
        "created_at": row["created_at"],
    }


def _derived_payload(actual: curtain.ActualState) -> dict[str, Any]:
    return {
        "state": actual.state,
        "state_label": "已合帘" if actual.state == curtain.STATE_CLOSED else "已开帘",
        "used_closes": actual.used_closes,
        "event_count": actual.event_count,
        "last_open_t": actual.last_open_t,
        "last_open_label": format_clock(actual.last_open_t) if actual.last_open_t is not None else None,
        "last_close_t": actual.last_close_t,
        "last_close_label": format_clock(actual.last_close_t) if actual.last_close_t is not None else None,
    }


def _basis_check(
    plan_row: dict[str, Any], current_version: int, current_sig: str
) -> dict[str, Any]:
    version_changed = int(plan_row["basis_version"]) != int(current_version)
    sig_changed = (plan_row.get("basis_events_sig") or "") != current_sig
    reasons: list[str] = []
    if version_changed:
        reasons.append(
            f"排表依据为实测 v{plan_row['basis_version']}，现行实测已是 v{current_version}"
        )
    if sig_changed:
        reasons.append("排表后开合记录已变化（有新的实际开/合帘记录）")
    return {
        "plan_id": plan_row["id"],
        "plan_version": int(plan_row["basis_version"]),
        "current_version": int(current_version),
        "version_changed": version_changed,
        "events_sig_match": not sig_changed,
        "events_signature_at_plan": plan_row.get("basis_events_sig") or "",
        "events_signature_now": current_sig,
        "changed": version_changed or sig_changed,
        "reasons": reasons,
    }


def _plan_payload(
    row: dict[str, Any], *, current_version: int | None = None, current_sig: str | None = None
) -> dict[str, Any]:
    try:
        result = json.loads(row["result_json"])
    except (TypeError, json.JSONDecodeError):
        result = None
    payload: dict[str, Any] = {
        "id": row["id"],
        "created_at": row["created_at"],
        "status": row["status"],
        "stale_reason": row["stale_reason"] or "",
        "params": {
            "now_t": row["now_t"],
            "now_label": row["now_label"],
            "max_closes": row["max_closes"],
            "min_open_gap": row["min_open_gap"],
            "position_ids": json.loads(row["position_ids"] or "[]"),
        },
        "basis_version": int(row["basis_version"]),
        "basis_events_sig": row.get("basis_events_sig") or "",
        "result": result,
    }
    if current_version is not None and current_sig is not None:
        payload["basis_check"] = _basis_check(row, current_version, current_sig)
    return payload


def _load_basis(conn, active) -> tuple[list[dict[str, Any]], curtain.ActualState, str, int]:
    events = db.list_curtain_events(conn)
    actual = curtain.derive_actual(events)
    sig = curtain.events_signature(events)
    return events, actual, sig, int(active["set"]["version"])


# --------------------------------------------------------------------------- #
# 总览
# --------------------------------------------------------------------------- #


@curtain_bp.get("/overview")
def overview():
    conn = db.connect()
    try:
        active = _active_context(conn)
        events, actual, sig, version = _load_basis(conn, active)
        latest_row = db.get_latest_curtain_plan(conn)
        latest = _plan_payload(
            latest_row, current_version=version, current_sig=sig
        ) if latest_row else None
        basis = latest["basis_check"] if latest else None
        return _ok(
            {
                "active_version": version,
                "range": {
                    "start": active["points"][0]["t"],
                    "end": active["points"][-1]["t"],
                    "start_label": active["points"][0]["t_label"] or format_clock(active["points"][0]["t"]),
                    "end_label": active["points"][-1]["t_label"] or format_clock(active["points"][-1]["t"]),
                },
                "events": [_event_payload(e) for e in events],
                "derived": _derived_payload(actual),
                "events_signature": sig,
                "latest_plan": latest,
                "basis_check": basis,
            }
        )
    finally:
        conn.close()


@curtain_bp.get("/plans")
def list_plans():
    conn = db.connect()
    try:
        rows = db.list_curtain_plans(conn)
        summary_by_id: dict[int, dict[str, Any] | None] = {}
        for r in conn.execute(
            "SELECT id, result_json FROM curtain_plans ORDER BY id DESC LIMIT 50"
        ).fetchall():
            try:
                res = json.loads(r["result_json"])
                summary_by_id[int(r["id"])] = (res or {}).get("summary")
            except (TypeError, json.JSONDecodeError):
                summary_by_id[int(r["id"])] = None
        items = []
        for r in rows:
            items.append(
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "now_label": r["now_label"],
                    "max_closes": r["max_closes"],
                    "min_open_gap": r["min_open_gap"],
                    "position_ids": json.loads(r["position_ids"] or "[]"),
                    "basis_version": r["basis_version"],
                    "status": r["status"],
                    "stale_reason": r["stale_reason"] or "",
                    "summary": summary_by_id.get(r["id"]),
                }
            )
        return _ok({"plans": items})
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 生成排表
# --------------------------------------------------------------------------- #


def _parse_plan_params(data: dict[str, Any], t_first: float, t_last: float):
    """校验排表参数，返回 (params_dict, position_ids, errors)。"""
    errors: list[str] = []

    raw_ids = data.get("position_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        errors.append("请至少选择一个要保护的已登记挂位")
        raw_ids = []
    ids: list[int] = []
    for x in raw_ids:
        if isinstance(x, bool) or not isinstance(x, int):
            errors.append("挂位选择 position_ids 必须是整数 id 数组")
            continue
        if x not in ids:
            ids.append(x)
    if len(ids) > MAX_POSITIONS:
        errors.append(f"一次最多选择 {MAX_POSITIONS} 个挂位")

    try:
        now = parse_time(data.get("now"))
    except TimeParseError as exc:
        now = None
        errors.append(f"当前时刻无效：{exc}")
    if now is not None and not (t_first - TIME_RANGE_EPS <= now <= t_last + TIME_RANGE_EPS):
        errors.append(
            f"当前时刻 {format_clock(now)} 必须在首末测点区间 "
            f"{format_clock(t_first)}–{format_clock(t_last)} 内（班从首测点排到末测点）"
        )

    mc = data.get("max_closes")
    if isinstance(mc, bool) or not isinstance(mc, int):
        errors.append("本班最多合帘次数 max_closes 必须是非负整数")
        max_closes = None
    else:
        max_closes = mc
        if max_closes < 0 or max_closes > curtain.MAX_CLOSES_LIMIT:
            errors.append(f"本班最多合帘次数须在 0–{curtain.MAX_CLOSES_LIMIT} 之间")

    gap_raw = data.get("min_open_gap", 0)
    if isinstance(gap_raw, bool) or not isinstance(gap_raw, (int, float)):
        errors.append("开帘后最小再合帘间隔 min_open_gap 必须是数字（秒）")
        gap = None
    else:
        gap = float(gap_raw)
        if not (gap == gap and abs(gap) != float("inf")) or gap < 0:
            errors.append("开帘间隔必须是不小于 0 的有限数字（秒）")
            gap = None
        elif gap > curtain.MAX_GAP_SECONDS:
            errors.append("开帘间隔不能超过 7 天（604800 秒）")
            gap = None

    params = {"now": now, "max_closes": max_closes, "min_open_gap": gap}
    return params, ids, errors


@curtain_bp.post("/plans")
def create_plan():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    conn = db.connect()
    try:
        active = _active_context(conn)
        version = int(active["set"]["version"])
        point_rows = active["points"]
        points = _meas_points(active)
        t_first = float(point_rows[0]["t"])
        t_last = float(point_rows[-1]["t"])
        spot_w = float(active["set"]["spot_width"])
        spot_h = float(active["set"]["spot_height"])

        params, ids, errors = _parse_plan_params(data, t_first, t_last)
        if errors:
            return _fail("排表参数校验未通过", status=400, errors=errors)

        all_positions = {p["id"]: p for p in db.list_positions(conn)}
        missing = [i for i in ids if i not in all_positions]
        if missing:
            return _fail(f"所选挂位不存在（id={missing}），请刷新挂位列表后重选", status=400)
        selected = [all_positions[i] for i in ids]

        events = db.list_curtain_events(conn)
        sig = curtain.events_signature(events)
        # 排表锚点只依据“当前时刻”之前的实际记录；完整流水仍进入依据指纹。
        actual = curtain.derive_actual(events, as_of=params["now"])

        # 每个所选挂位按现行实测复算直晒时段（权威几何），再取并集。
        protected: list[dict[str, Any]] = []
        period_lists: list[list[dict[str, Any]]] = []
        for pos in selected:
            rect = Rect(x=pos["x"], y=pos["y"], w=pos["w"], h=pos["h"])
            check = analyze(points, spot_w, spot_h, rect)
            protected.append(
                {
                    "id": pos["id"],
                    "name": pos["name"],
                    "x": pos["x"],
                    "y": pos["y"],
                    "w": pos["w"],
                    "h": pos["h"],
                    "meas_version": pos["meas_version"],
                    "sunlit": check["sunlit"],
                    "total_sun_seconds": check["total_sun_seconds"],
                    "total_sun_label": check["total_sun_label"],
                    "periods": check["periods"],
                }
            )
            period_lists.append(check["periods"])

        demand = curtain.union_demand(period_lists)
        req = curtain.PlanRequest(
            demand=demand,
            now=params["now"],
            t_first=t_first,
            t_last=t_last,
            max_closes=params["max_closes"],
            min_open_gap=params["min_open_gap"],
            actual=actual,
            protected_periods=protected,
        )
        try:
            result = curtain.solve_schedule(req)
        except curtain.ScheduleConflict as sc:
            logger.info("帘控排表冲突：%s", sc)
            return jsonify({"ok": False, **sc.to_body()}), 409

        result_json = json.dumps(result, ensure_ascii=False)
        plan_id = db.insert_curtain_plan(
            conn,
            now_t=params["now"],
            now_label=format_clock(params["now"]),
            max_closes=params["max_closes"],
            min_open_gap=params["min_open_gap"],
            position_ids=ids,
            basis_version=version,
            basis_events_sig=sig,
            result_json=result_json,
        )
        row = db.get_latest_curtain_plan(conn)
        payload = _plan_payload(row, current_version=version, current_sig=sig)
        logger.info(
            "帘控排表 #%s 已生成：v%s，挂位 %s，now=%s，上限 %s 次，间隔 %ss，"
            "计划合帘 %s 块，剩余合帘 %s",
            plan_id, version, ids, payload["params"]["now_label"],
            params["max_closes"], params["min_open_gap"],
            result["summary"]["planned_closes"], result["summary"]["total_closed_label"],
        )
        return _ok(
            {
                "message": result.get(
                    "message",
                    f"排表已生成：剩余合帘总时长 {result['summary']['total_closed_label']}，"
                    f"计划新增合帘 {result['summary']['planned_closes']} 次。",
                ),
                "plan": payload,
                "derived": _derived_payload(actual),
            },
            status=200,
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 实际开合记录
# --------------------------------------------------------------------------- #


@curtain_bp.post("/events")
def add_event():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    kind = data.get("kind")
    if kind not in (curtain.OPEN, curtain.CLOSE):
        return _fail("动作类型 kind 必须是 'open'（开帘）或 'close'（合帘）", status=400)
    try:
        t = parse_time(data.get("t"))
    except TimeParseError as exc:
        return _fail(f"开合时刻无效：{exc}", status=400)

    note = data.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        return _fail("备注 note 必须是字符串", status=400)
    note = note.strip()[:100]

    conn = db.connect()
    try:
        active = _active_context(conn)
        point_rows = active["points"]
        t_first = float(point_rows[0]["t"])
        t_last = float(point_rows[-1]["t"])
        if not (t_first - TIME_RANGE_EPS <= t <= t_last + TIME_RANGE_EPS):
            return _fail(
                f"开合时刻 {format_clock(t)} 必须在班次测点区间 "
                f"{format_clock(t_first)}–{format_clock(t_last)} 内",
                status=400,
            )

        event_id = db.insert_curtain_event(conn, kind, t, format_clock(t), note)
        row = conn.execute(
            "SELECT * FROM curtain_events WHERE id = ?", (event_id,)
        ).fetchone()
        # 依据变化：最新一张排表标记为待重排（续排以实际帘态/最近开帘时刻为准）。
        marked = db.mark_latest_curtain_plan_stale(
            conn,
            f"新增实际{'合帘' if kind == curtain.CLOSE else '开帘'}记录 "
            f"{format_clock(t)}（#{event_id}），旧表依据已变，待重排",
        )
        events = db.list_curtain_events(conn)
        actual = curtain.derive_actual(events)
        logger.info(
            "帘控实际记录 #%s %s @%s；推导帘态=%s，已用合帘 %s 次；旧表标 stale=%s",
            event_id, kind, format_clock(t), actual.state, actual.used_closes, marked,
        )
        return _ok(
            {
                "message": f"已记录实际{'合帘' if kind == curtain.CLOSE else '开帘'} "
                            f"（{format_clock(t)}）。",
                "event": _event_payload(dict(row)),
                "derived": _derived_payload(actual),
                "latest_plan_marked_stale": bool(marked),
            },
            status=201,
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 展示前依据核对
# --------------------------------------------------------------------------- #


@curtain_bp.post("/verify-basis")
def verify_basis():
    conn = db.connect()
    try:
        active = _active_context(conn)
        events, actual, sig, version = _load_basis(conn, active)
        row = db.get_latest_curtain_plan(conn)
        if row is None:
            return _ok(
                {
                    "plan": None,
                    "stale": False,
                    "changed": False,
                    "reasons": [],
                    "derived": _derived_payload(actual),
                    "message": "还没有排表，无需核对。",
                }
            )
        check = _basis_check(row, version, sig)
        if check["changed"]:
            db.set_curtain_plan_status(conn, row["id"], "stale", "；".join(check["reasons"]))
            row = db.get_latest_curtain_plan(conn)
            logger.info("展示前核对：排表 #%s 依据变化，标记待重排：%s", row["id"], check["reasons"])
        payload = _plan_payload(row, current_version=version, current_sig=sig)
        return _ok(
            {
                "plan": payload,
                "stale": payload["status"] == "stale",
                "changed": check["changed"],
                "reasons": check["reasons"],
                "basis_check": check,
                "derived": _derived_payload(actual),
                "message": (
                    "依据已变化，旧表已标记为「待重排」，请按实际帘态续排。"
                    if check["changed"] else
                    f"核对通过：排表依据现行实测 v{version}，开合记录与排表快照一致。"
                ),
            }
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 新班重置
# --------------------------------------------------------------------------- #


@curtain_bp.post("/reset")
def reset_shift():
    conn = db.connect()
    try:
        counts = db.reset_curtain_data(conn)
        logger.info("帘控新班重置：%s", counts)
        return _ok(
            {
                "message": f"已开始新班：清空开合记录 {counts['events_deleted']} 条、"
                           f"排表 {counts['plans_deleted']} 张；实测与挂位登记保留。",
                "reset": counts,
            }
        )
    finally:
        conn.close()
