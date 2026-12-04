"""HTTP 路由：单面展墙核对页 + JSON API。"""

from __future__ import annotations

import json
import math
import logging
from typing import Any

from flask import Blueprint, jsonify, render_template, request

from . import db, scheduler
from .geom import (
    Rect,
    analyze,
    format_clock,
    format_duration,
    parse_time,
    TimeParseError,
)

logger = logging.getLogger("wallcheck")
bp = Blueprint("wall", __name__)

MAX_POINTS = 500
MAX_NAME_LEN = 40
MAX_SCHEDULE_POSITIONS = 200
NUM_LIMIT = 1_000_000.0
BOUND_EPS = 1e-6
TIME_EPS = 1e-6


# --------------------------------------------------------------------------- #
# 辅助函数
# --------------------------------------------------------------------------- #


def _ok(payload: dict[str, Any], status: int = 200):
    return jsonify({"ok": True, **payload}), status


def _fail(message: str, status: int = 400, errors: list[str] | None = None):
    body: dict[str, Any] = {"ok": False, "error": message}
    if errors:
        body["errors"] = errors
    return jsonify(body), status


def _finite_number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} 必须是有限数字")
    if positive and v <= 0:
        raise ValueError(f"{name} 必须大于 0")
    if abs(v) > NUM_LIMIT:
        raise ValueError(f"{name} 超出允许范围（绝对值 ≤ {NUM_LIMIT:g}）")
    return v


def _rect_from_body(data: dict[str, Any]) -> Rect:
    """从请求体解析挂位矩形，兼容 width/height 别名。"""
    try:
        x = _finite_number(data.get("x"), "x")
        y = _finite_number(data.get("y"), "y")
        w = _finite_number(
            data.get("w", data.get("width")), "w", positive=True
        )
        h = _finite_number(
            data.get("h", data.get("height")), "h", positive=True
        )
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return Rect(x=x, y=y, w=w, h=h)


def _validate_rect_in_wall(rect: Rect, wall_w: float, wall_h: float) -> None:
    """挂位必须完整落在展墙范围内（允许 1e-6 的浮点误差）。"""
    if rect.x < -BOUND_EPS or rect.y < -BOUND_EPS:
        raise ValueError("挂位左上角不能超出展墙左上边界")
    if rect.right > wall_w + BOUND_EPS:
        raise ValueError(f"挂位右边界 x={rect.right:.3f} 超出墙宽 {wall_w:g}")
    if rect.bottom > wall_h + BOUND_EPS:
        raise ValueError(f"挂位下边界 y={rect.bottom:.3f} 超出墙高 {wall_h:g}")


def _active_context(conn) -> dict[str, Any]:
    active = db.get_active_set(conn)
    if active is None:
        raise RuntimeError("数据库中没有现行实测，请先提交校正/录入")
    return active


def _meas_points(active: dict[str, Any]) -> list[tuple[float, float, float]]:
    return [
        (float(p["t"]), float(p["x"]), float(p["y"]))
        for p in active["points"]
    ]


def _state_payload(active: dict[str, Any]) -> dict[str, Any]:
    s = active["set"]
    pts = active["points"]
    return {
        "version": s["version"],
        "set_id": s["id"],
        "note": s["note"],
        "created_at": s["created_at"],
        "wall_width": s["wall_width"],
        "wall_height": s["wall_height"],
        "spot_width": s["spot_width"],
        "spot_height": s["spot_height"],
        "points": [
            {
                "seq": p["seq"],
                "t": p["t"],
                "t_label": p["t_label"] or format_clock(p["t"]),
                "x": p["x"],
                "y": p["y"],
            }
            for p in pts
        ],
        "range": {
            "start": pts[0]["t"] if pts else None,
            "end": pts[-1]["t"] if pts else None,
            "start_label": (pts[0]["t_label"] or format_clock(pts[0]["t"])) if pts else "",
            "end_label": (pts[-1]["t_label"] or format_clock(pts[-1]["t"])) if pts else "",
        },
    }


def _position_check(conn, pos: dict[str, Any], active: dict[str, Any]) -> dict[str, Any]:
    rect = Rect(x=pos["x"], y=pos["y"], w=pos["w"], h=pos["h"])
    result = analyze(
        _meas_points(active),
        float(active["set"]["spot_width"]),
        float(active["set"]["spot_height"]),
        rect,
    )
    return result


def _position_payload(pos: dict[str, Any], check: dict[str, Any], active_version: int) -> dict[str, Any]:
    return {
        "id": pos["id"],
        "name": pos["name"],
        "x": pos["x"],
        "y": pos["y"],
        "w": pos["w"],
        "h": pos["h"],
        "meas_version": pos["meas_version"],
        "created_at": pos["created_at"],
        "active_version": active_version,
        "sunlit": check["sunlit"],
        "total_sun_seconds": check["total_sun_seconds"],
        "total_sun_label": check["total_sun_label"],
        "periods": check["periods"],
    }


def _parse_correction(data: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """校验校正载荷。返回 (度量字段, 测点列表, 错误列表)。"""
    errors: list[str] = []

    def num(field: str, *, positive: bool = False) -> float | None:
        try:
            return _finite_number(data.get(field), field, positive=positive)
        except ValueError as exc:
            errors.append(str(exc))
            return None

    wall_w = num("wall_width", positive=True)
    wall_h = num("wall_height", positive=True)
    spot_w = num("spot_width", positive=True)
    spot_h = num("spot_height", positive=True)

    note = data.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        errors.append("备注 note 必须是字符串")
        note = ""
    note = note.strip()[:200]

    raw_points = data.get("points")
    parsed: list[dict[str, Any]] = []
    if not isinstance(raw_points, list):
        errors.append("points 必须是测点数组")
        raw_points = []
    elif len(raw_points) < 2:
        errors.append("至少需要 2 个测点（才能确定首末核对区间与移动段）")
    elif len(raw_points) > MAX_POINTS:
        errors.append(f"测点数量不能超过 {MAX_POINTS} 个")

    seen_t: set[float] = set()
    for idx, item in enumerate(raw_points):
        label = f"第 {idx + 1} 个测点"
        if not isinstance(item, dict):
            errors.append(f"{label} 必须是对象 {{t, x, y}}")
            continue
        try:
            t = parse_time(item.get("t", item.get("time")))
        except TimeParseError as exc:
            errors.append(f"{label}时刻无效：{exc}")
            continue
        if t in seen_t:
            errors.append(f"{label}时刻 {format_clock(t)} 与其他测点重复，时刻必须严格递增")
            continue
        seen_t.add(t)
        try:
            x = _finite_number(item.get("x"), f"{label} x")
            y = _finite_number(item.get("y"), f"{label} y")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        parsed.append(
            {
                "t": t,
                "t_label": format_clock(t),
                "x": x,
                "y": y,
            }
        )

    # 以录入顺序为准要求严格递增；若顺序乱了给出明确错误（不静默重排，
    # 因为“相邻测点”的衔接关系由录入顺序决定）。
    ordered = sorted(parsed, key=lambda p: p["t"])
    if len(parsed) >= 2 and [p["t"] for p in parsed] != [p["t"] for p in ordered]:
        errors.append("测点时刻必须按录入顺序严格递增（请按时间先后排列各行）")

    fields = {
        "wall_width": wall_w if wall_w is not None else 0.0,
        "wall_height": wall_h if wall_h is not None else 0.0,
        "spot_width": spot_w if spot_w is not None else 0.0,
        "spot_height": spot_h if spot_h is not None else 0.0,
        "note": note,
    }
    return fields, parsed, errors


# --------------------------------------------------------------------------- #
# 页面
# --------------------------------------------------------------------------- #


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/health")
def health():
    try:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return _ok({"service": "wall-suncheck", "db": "ok"})
    except Exception as exc:  # pragma: no cover - 环境问题
        logger.exception("health check failed")
        return _fail(f"数据库不可用：{exc}", status=503)


# --------------------------------------------------------------------------- #
# 现行实测
# --------------------------------------------------------------------------- #


@bp.get("/api/state")
def get_state():
    conn = db.connect()
    try:
        active = _active_context(conn)
        return _ok({"state": _state_payload(active)})
    finally:
        conn.close()


@bp.post("/api/correct")
def correct():
    """提交校正实测：整组校验 + 单事务原子切换；失败沿用原实测。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    fields, points, errors = _parse_correction(data)
    if errors:
        logger.info("校正被拒绝（校验失败，沿用原实测）：%s", "; ".join(errors))
        return _fail("校正数据校验未通过，未改动现行实测", status=400, errors=errors)

    conn = db.connect()
    try:
        active_before = db.get_active_set(conn)
        version_before = active_before["set"]["version"] if active_before else None
        try:
            db.insert_correction(conn, fields, points)
        except Exception as exc:
            logger.exception("校正事务失败，沿用原实测")
            return _fail(
                f"校正提交失败：{exc}。已沿用原实测（v{version_before}）",
                status=500,
            )
        active_after = db.get_active_set(conn)
        logger.info(
            "校正生效：v%s -> v%s，测点 %d 个",
            version_before,
            active_after["set"]["version"],
            len(points),
        )
        return _ok(
            {
                "message": f"校正已生效，现行实测切换为 v{active_after['set']['version']}；历史实测集保留。",
                "state": _state_payload(active_after),
            }
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 试挂核对
# --------------------------------------------------------------------------- #


@bp.post("/api/check")
def check_rect():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)
    try:
        rect = _rect_from_body(data)
    except ValueError as exc:
        return _fail(str(exc), status=400)

    conn = db.connect()
    try:
        active = _active_context(conn)
        try:
            _validate_rect_in_wall(
                rect,
                float(active["set"]["wall_width"]),
                float(active["set"]["wall_height"]),
            )
        except ValueError as exc:
            return _fail(str(exc), status=400)
        result = analyze(
            _meas_points(active),
            float(active["set"]["spot_width"]),
            float(active["set"]["spot_height"]),
            rect,
        )
        return _ok(
            {
                "rect": rect.__dict__,
                "active_version": active["set"]["version"],
                "wall": {
                    "width": active["set"]["wall_width"],
                    "height": active["set"]["wall_height"],
                },
                **result,
            }
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 登记挂位（只收按入账时现行实测全程不晒的位置）
# --------------------------------------------------------------------------- #


@bp.post("/api/positions")
def register_position():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    name = data.get("name")
    if not isinstance(name, str):
        return _fail("挂位名称 name 必须是字符串", status=400)
    name = name.strip()
    if not name:
        return _fail("请填写挂位名称", status=400)
    if len(name) > MAX_NAME_LEN:
        return _fail(f"挂位名称不能超过 {MAX_NAME_LEN} 个字符", status=400)

    try:
        rect = _rect_from_body(data)
    except ValueError as exc:
        return _fail(str(exc), status=400)

    conn = db.connect()
    try:
        active = _active_context(conn)
        try:
            _validate_rect_in_wall(
                rect,
                float(active["set"]["wall_width"]),
                float(active["set"]["wall_height"]),
            )
        except ValueError as exc:
            return _fail(str(exc), status=400)

        check = _position_check(conn, {"x": rect.x, "y": rect.y, "w": rect.w, "h": rect.h}, active)
        if check["sunlit"]:
            # 登记闸门：入账时的现行实测下存在任何直晒时段 -> 拒收，不写库。
            return (
                jsonify(
                    {
                        "ok": False,
                        "code": "SUNLIT_REJECTED",
                        "error": (
                            f"按入账时现行实测 v{active['set']['version']}，"
                            f"该挂位在核对区间内存在 {len(check['periods'])} 段直晒"
                            f"（合计 {check['total_sun_label']}），不能登记。"
                        ),
                        "active_version": active["set"]["version"],
                        "rect": rect.__dict__,
                        **check,
                    }
                ),
                422,
            )

        try:
            pos_id = db.insert_position(
                conn,
                name=name,
                rect={"x": rect.x, "y": rect.y, "w": rect.w, "h": rect.h},
                meas_version=int(active["set"]["version"]),
            )
        except Exception as exc:
            logger.exception("登记写入失败")
            return _fail(f"登记失败：{exc}", status=500)

        pos = {
            "id": pos_id,
            "name": name,
            "x": rect.x,
            "y": rect.y,
            "w": rect.w,
            "h": rect.h,
            "meas_version": int(active["set"]["version"]),
            "created_at": None,
        }
        logger.info("登记挂位 #%s %s（实测 v%s，全程不晒）", pos_id, name, active["set"]["version"])
        return _ok(
            {
                "message": f"挂位「{name}」已登记（依据实测 v{active['set']['version']}，全程不晒）。",
                "position": _position_payload(pos, check, int(active["set"]["version"])),
            },
            status=201,
        )
    finally:
        conn.close()


@bp.get("/api/positions")
def list_positions():
    conn = db.connect()
    try:
        active = _active_context(conn)
        version = int(active["set"]["version"])
        items = []
        for pos in db.list_positions(conn):
            check = _position_check(conn, pos, active)
            items.append(_position_payload(pos, check, version))
        items.sort(key=lambda p: p["id"])
        return _ok({"active_version": version, "positions": items})
    finally:
        conn.close()


@bp.get("/api/tomove")
def tomove_list():
    """待挪清单：按同一份现行实测，从原登记中算出需要挪的位置与直晒时段。

    原登记记录不删除、不修改；校正只会改变“现行实测”，清单实时派生。
    """
    conn = db.connect()
    try:
        active = _active_context(conn)
        version = int(active["set"]["version"])
        items = []
        for pos in db.list_positions(conn):
            check = _position_check(conn, pos, active)
            if check["sunlit"]:
                items.append(_position_payload(pos, check, version))
        return _ok(
            {
                "active_version": version,
                "active_created_at": active["set"]["created_at"],
                "count": len(items),
                "items": items,
                "note": "清单按当前现行实测实时计算；原登记全部保留，未做删除或改写。",
            }
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 值班排帘：实际开合记录 + 排帘表
# --------------------------------------------------------------------------- #


def _event_payload(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": e["id"],
        "t": e["t"],
        "t_label": format_clock(e["t"]),
        "action": e["action"],
        "action_label": "合帘" if e["action"] == "close" else "开帘",
        "created_at": e["created_at"],
    }


def _shift_range(active: dict[str, Any]) -> tuple[float, float]:
    pts = active["points"]
    return float(pts[0]["t"]), float(pts[-1]["t"])


def _derived_state_payload(events: list[dict[str, Any]], now: float) -> dict[str, Any]:
    st = scheduler.derive_curtain_state(events, now)
    return {
        "now": round(now, 6),
        "now_label": format_clock(now),
        "closed_now": st["closed_now"],
        "state_label": "合帘中" if st["closed_now"] else "开帘中",
        "last_open_t": st["last_open_t"],
        "last_open_label": format_clock(st["last_open_t"]) if st["last_open_t"] is not None else "（班首初始开态）",
        "used_closes": st["used_closes"],
        "events_counted": st["events_counted"],
    }


def _parse_now_in_shift(
    data: dict[str, Any], t_first: float, t_end: float, errors: list[str]
) -> float | None:
    try:
        now = parse_time(data.get("now"))
    except TimeParseError as exc:
        errors.append(f"当前时刻无效：{exc}")
        return None
    if now < t_first - TIME_EPS or now > t_end + TIME_EPS:
        errors.append(
            f"当前时刻 {format_clock(now)} 不在本班区间 "
            f"{format_clock(t_first)}–{format_clock(t_end)} 内"
        )
        return None
    return min(max(now, t_first), t_end)


@bp.get("/api/curtain/events")
def list_curtain_events():
    """实际开合记录列表；带 ``?now=`` 时一并给出该时刻的推导帘态。"""
    conn = db.connect()
    try:
        active = _active_context(conn)
        t_first, t_end = _shift_range(active)
        events = db.list_events(conn)
        payload: dict[str, Any] = {
            "events": [_event_payload(e) for e in events],
            "range": {
                "start": t_first,
                "end": t_end,
                "start_label": format_clock(t_first),
                "end_label": format_clock(t_end),
            },
            "used_closes_total": sum(1 for e in events if e["action"] == "close"),
        }
        now_arg = request.args.get("now")
        if now_arg:
            try:
                now = parse_time(now_arg)
            except TimeParseError as exc:
                return _fail(f"now 参数无效：{exc}", status=400)
            payload["derived"] = _derived_state_payload(events, now)
        return _ok(payload)
    finally:
        conn.close()


@bp.post("/api/curtain/events")
def record_curtain_event():
    """按时序登记一条实际开合。首条须为合帘（班首帘已开），之后开/合交替。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    action = data.get("action")
    if action not in ("open", "close"):
        return _fail("action 必须是 open（开帘）或 close（合帘）", status=400)
    try:
        t = parse_time(data.get("t", data.get("time")))
    except TimeParseError as exc:
        return _fail(f"时刻无效：{exc}", status=400)

    conn = db.connect()
    try:
        active = _active_context(conn)
        t_first, t_end = _shift_range(active)
        if t < t_first - TIME_EPS or t > t_end + TIME_EPS:
            return _fail(
                f"开合时刻 {format_clock(t)} 不在本班区间 "
                f"{format_clock(t_first)}–{format_clock(t_end)} 内",
                status=400,
            )
        t = min(max(t, t_first), t_end)

        try:
            event_id = db.append_event_checked(conn, t, action)
        except ValueError as exc:
            # 交替/时序校验在写事务内完成，双击与并发也不会写坏记录
            return _fail(str(exc), status=409)
        except Exception as exc:
            logger.exception("开合记录写入失败")
            return _fail(f"开合记录写入失败：{exc}", status=500)
        logger.info("记录实际%s @ %s（#%s）", "合帘" if action == "close" else "开帘", format_clock(t), event_id)
        return _ok(
            {
                "message": f"已记录：{format_clock(t)} {'合帘' if action == 'close' else '开帘'}。",
                "event": _event_payload(
                    {"id": event_id, "t": t, "action": action, "created_at": None}
                ),
                "events": [_event_payload(e) for e in db.list_events(conn)],
            },
            status=201,
        )
    finally:
        conn.close()


@bp.delete("/api/curtain/events")
def clear_curtain_events():
    """清空全部实际开合记录（换班/演示重置）。已有排帘表会因依据变化转为待重排。"""
    conn = db.connect()
    try:
        removed = db.clear_events(conn)
        logger.info("清空实际开合记录 %d 条", removed)
        return _ok({"message": f"已清空 {removed} 条实际开合记录。", "removed": removed})
    finally:
        conn.close()


def _parse_schedule_request(
    data: dict[str, Any],
) -> tuple[list[int], int | None, float | None, list[str]]:
    errors: list[str] = []

    raw_ids = data.get("position_ids")
    ids: list[int] = []
    if not isinstance(raw_ids, list) or not raw_ids:
        errors.append("请选择至少一个要保护的已登记挂位（position_ids）")
    else:
        bad = False
        for item in raw_ids:
            if isinstance(item, bool) or not isinstance(item, int):
                errors.append("position_ids 必须是已登记挂位 id 的整数数组")
                bad = True
                break
            ids.append(int(item))
        if not bad:
            ids = sorted(set(ids))
            if len(ids) > MAX_SCHEDULE_POSITIONS:
                errors.append(f"一次排帘的挂位数量不能超过 {MAX_SCHEDULE_POSITIONS} 个")

    mc = data.get("max_closes")
    max_closes: int | None = None
    if isinstance(mc, bool):
        errors.append("本班最多合帘次数 max_closes 必须是 ≥ 0 的整数")
    elif isinstance(mc, int):
        max_closes = mc
    elif isinstance(mc, float) and mc.is_integer():
        max_closes = int(mc)
    else:
        errors.append("本班最多合帘次数 max_closes 必须是 ≥ 0 的整数")
    if max_closes is not None and max_closes < 0:
        errors.append("本班最多合帘次数 max_closes 必须 ≥ 0")
        max_closes = None

    min_open: float | None = None
    try:
        min_open = _finite_number(data.get("min_open_seconds"), "min_open_seconds")
        if min_open < 0:
            raise ValueError("开帘后至少间隔 min_open_seconds 必须 ≥ 0")
    except ValueError as exc:
        errors.append(str(exc))
        min_open = None

    return ids, max_closes, min_open, errors


def _interval_payload(start: float, end: float, covers: list[str]) -> dict[str, Any]:
    return {
        "start": round(start, 6),
        "end": round(end, 6),
        "start_label": format_clock(start),
        "end_label": format_clock(end),
        "duration": round(end - start, 6),
        "duration_label": format_duration(end - start),
        "covers": covers,
    }


@bp.post("/api/schedule")
def make_schedule():
    """生成排帘表：覆盖所选挂位余下的所有直晒，剩余合帘总时长最短。

    排不出时返回 409 与冲突说明（同样存档，便于展示前核对）。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _fail("请求体必须是 JSON 对象", status=400)

    ids, max_closes, min_open, errors = _parse_schedule_request(data)
    if errors:
        return _fail("排帘参数校验未通过", status=400, errors=errors)

    conn = db.connect()
    try:
        active = _active_context(conn)
        t_first, t_end = _shift_range(active)
        now_errors: list[str] = []
        now = _parse_now_in_shift(data, t_first, t_end, now_errors)
        if now_errors:
            return _fail("排帘参数校验未通过", status=400, errors=now_errors)

        all_positions = {p["id"]: p for p in db.list_positions(conn)}
        missing = [i for i in ids if i not in all_positions]
        if missing:
            return _fail(f"挂位不存在或已不在登记中：id {missing}", status=404)
        selected = [all_positions[i] for i in ids]

        # 各挂位按现行实测的直晒时段 -> 并集（只覆盖所选挂位）。
        per_position = []
        for pos in selected:
            check = _position_check(conn, pos, active)
            per_position.append(
                {"id": pos["id"], "name": pos["name"], "periods": check["periods"]}
            )
        sun = [
            (p["start"], p["end"]) for pp in per_position for p in pp["periods"]
        ]

        events = db.list_events(conn)
        state = scheduler.derive_curtain_state(events, now)
        used = state["used_closes"]
        remaining = max(0, max_closes - used)

        plan = scheduler.plan_curtain(
            sun_intervals=sun,
            now=now,
            t_end=t_end,
            closed_now=state["closed_now"],
            last_open_t=state["last_open_t"],
            min_open=min_open,
            closes_remaining=remaining,
        )

        # 丰富结果：动作加时刻标签；合帘区间标注覆盖哪些挂位。
        def covers_of(cs: float, ce: float) -> list[str]:
            names = []
            for pp in per_position:
                if any(
                    p["start"] < ce - TIME_EPS and p["end"] > cs + TIME_EPS
                    for p in pp["periods"]
                ):
                    names.append(pp["name"])
            return names

        result: dict[str, Any] = {
            **plan,
            "meas_version": int(active["set"]["version"]),
            "now_label": format_clock(now),
            "t_end_label": format_clock(t_end),
            "range": {
                "start": t_first,
                "end": t_end,
                "start_label": format_clock(t_first),
                "end_label": format_clock(t_end),
            },
            "actions": [
                {**a, "t_label": format_clock(a["t"])} for a in plan.get("actions", [])
            ],
            "closed_intervals": [
                _interval_payload(cs, ce, covers_of(cs, ce))
                for cs, ce in plan.get("closed_intervals", [])
            ],
            "total_closed_label": format_duration(plan.get("total_closed_seconds", 0.0)),
            "sun_intervals": [
                {
                    "start": s,
                    "end": e,
                    "start_label": format_clock(s),
                    "end_label": format_clock(e),
                    "duration_label": format_duration(e - s),
                }
                for s, e in plan.get("sun_intervals", [])
            ],
            "positions": [
                {"id": pp["id"], "name": pp["name"], "periods": pp["periods"]}
                for pp in per_position
            ],
            "max_closes": max_closes,
            "used_closes": used,
            "closes_remaining_before": remaining,
            "closes_remaining_after": remaining - plan.get("closes_planned", 0),
            "min_open_seconds": min_open,
            "min_open_label": format_duration(min_open),
            "derived": _derived_state_payload(events, now),
        }
        if plan["feasible"]:
            result["message"] = (
                f"排帘完成：{len(plan['closed_intervals'])} 段合帘，"
                f"剩余合帘总时长 {result['total_closed_label']}，"
                f"新用合帘 {plan['closes_planned']} 次"
                f"（已用 {used}/上限 {max_closes}）。"
            )
        else:
            result["message"] = "排不出：" + "；".join(plan["conflicts"])

        schedule_id = db.insert_schedule(
            conn,
            meas_version=int(active["set"]["version"]),
            events_last_id=events[-1]["id"] if events else 0,
            now_t=now,
            max_closes=max_closes,
            min_open_seconds=min_open,
            position_ids=ids,
            feasible=bool(plan["feasible"]),
            result_json=json.dumps(result, ensure_ascii=False),
        )
        logger.info(
            "排帘 #%s：%s，挂位 %s，now=%s，新用合帘 %s 次",
            schedule_id,
            "可行" if plan["feasible"] else "冲突",
            ids,
            format_clock(now),
            plan.get("closes_planned", "-"),
        )

        body = {
            "schedule_id": schedule_id,
            "meas_version": int(active["set"]["version"]),
            "events_last_id": events[-1]["id"] if events else 0,
            "result": result,
        }
        if plan["feasible"]:
            return _ok(body)
        return jsonify({"ok": False, "code": "SCHEDULE_CONFLICT", **body}), 409
    finally:
        conn.close()


def _schedule_payload(conn, row: dict[str, Any]) -> dict[str, Any]:
    active = _active_context(conn)
    cur_version = int(active["set"]["version"])
    cur_events_last = db.last_event_id(conn)
    stale_reasons: list[str] = []
    if int(row["meas_version"]) != cur_version:
        stale_reasons.append(
            f"实测依据已从 v{row['meas_version']} 变为 v{cur_version}"
        )
    if int(row["events_last_id"]) != cur_events_last:
        stale_reasons.append("实际开合记录在排表后有更新")
    try:
        result = json.loads(row["result_json"])
    except (ValueError, TypeError):
        result = {}
    position_ids = json.loads(row["position_ids"])
    names = {
        p["id"]: p["name"] for p in db.list_positions(conn) if p["id"] in position_ids
    }
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "meas_version": row["meas_version"],
        "events_last_id": row["events_last_id"],
        "now_t": row["now_t"],
        "now_label": format_clock(row["now_t"]),
        "max_closes": row["max_closes"],
        "min_open_seconds": row["min_open_seconds"],
        "position_ids": position_ids,
        "position_names": [names.get(i, f"#{i}") for i in position_ids],
        "feasible": bool(row["feasible"]),
        "result": result,
        "stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
    }


@bp.get("/api/schedule")
def latest_schedule():
    """最新一份排帘表及其“待重排”核对（展示前核对实测与开合记录）。"""
    conn = db.connect()
    try:
        active = _active_context(conn)
        row = db.get_latest_schedule(conn)
        basis = {
            "meas_version": int(active["set"]["version"]),
            "events_last_id": db.last_event_id(conn),
            "schedules_total": db.count_schedules(conn),
        }
        if row is None:
            return _ok({"schedule": None, "basis": basis})
        return _ok({"schedule": _schedule_payload(conn, row), "basis": basis})
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 错误处理
# --------------------------------------------------------------------------- #


@bp.app_errorhandler(404)
def not_found(exc):  # pragma: no cover - 简单兜底
    if request.path.startswith("/api/"):
        return _fail("接口不存在", status=404)
    return render_template("index.html"), 404


@bp.app_errorhandler(413)
def too_large(exc):
    return _fail("提交数据过大（上限 1MB）", status=413)
