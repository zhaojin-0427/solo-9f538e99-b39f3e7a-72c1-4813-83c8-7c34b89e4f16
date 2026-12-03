"""SQLite 持久层：实测校正集（含历史版本）与已登记挂位。

并发策略
--------
* 数据库打开即启用 WAL 与 ``busy_timeout``：校正写事务很短且原子提交，
  提交期间其他窗口的查询仍能读到上一份已提交的现行实测，不会被写锁阻塞。
* 校正采用“整组插入新实测集 -> 切换 active 标记 -> 提交”的单事务；
  任何校验失败或异常都不会留下半套数据，现行实测原样保留。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(ROOT_DIR, "data", "wall.db")


def get_db_path() -> str:
    """当前生效的 SQLite 路径（每次调用读取环境变量，便于测试/部署覆盖）。"""
    return os.environ.get("WALL_DB", DEFAULT_DB_PATH)


# 向后兼容的模块级默认值；新代码请使用 connect()/init_db() 的默认解析。
DB_PATH = get_db_path()

SCHEMA = """
CREATE TABLE IF NOT EXISTS measurement_sets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version       INTEGER NOT NULL UNIQUE,
    wall_width    REAL    NOT NULL CHECK (wall_width > 0),
    wall_height   REAL    NOT NULL CHECK (wall_height > 0),
    spot_width    REAL    NOT NULL CHECK (spot_width > 0),
    spot_height   REAL    NOT NULL CHECK (spot_height > 0),
    note          TEXT    NOT NULL DEFAULT '',
    is_active     INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);

CREATE TABLE IF NOT EXISTS measurement_points (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id    INTEGER NOT NULL REFERENCES measurement_sets(id) ON DELETE CASCADE,
    seq       INTEGER NOT NULL,
    t         REAL    NOT NULL,
    t_label   TEXT    NOT NULL,
    x         REAL    NOT NULL,
    y         REAL    NOT NULL,
    UNIQUE (set_id, seq)
);

CREATE TABLE IF NOT EXISTS positions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    x             REAL    NOT NULL,
    y             REAL    NOT NULL,
    w             REAL    NOT NULL CHECK (w > 0),
    h             REAL    NOT NULL CHECK (h > 0),
    meas_version  INTEGER NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_measurement_points_set
    ON measurement_points(set_id, seq);
CREATE INDEX IF NOT EXISTS idx_measurement_sets_active
    ON measurement_sets(is_active);
CREATE INDEX IF NOT EXISTS idx_positions_version
    ON positions(meas_version);

-- 帘控值班功能：实际开合记录（时序流水，append-only 语义）。
CREATE TABLE IF NOT EXISTS curtain_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL CHECK (kind IN ('open', 'close')),
    t           REAL    NOT NULL,                    -- 实测时钟秒数（与测点同一时间轴）
    t_label     TEXT    NOT NULL,
    note        TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);

-- 帘控排表：每次“生成/续排”落一行；result_json 为引擎完整输出。
-- status='stale' 即“待重排”：实测版本或开合依据在排表后发生变化。
CREATE TABLE IF NOT EXISTS curtain_plans (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
    now_t                 REAL    NOT NULL,
    now_label             TEXT    NOT NULL,
    max_closes            INTEGER NOT NULL CHECK (max_closes >= 0),
    min_open_gap          REAL    NOT NULL CHECK (min_open_gap >= 0),
    position_ids          TEXT    NOT NULL,          -- JSON 数组：所选已登记挂位 id
    basis_version         INTEGER NOT NULL,          -- 排表时现行实测版本
    basis_events_sig      TEXT    NOT NULL DEFAULT '',-- 排表时开合记录指纹
    status                TEXT    NOT NULL DEFAULT 'current'
                          CHECK (status IN ('current', 'stale')),
    stale_reason          TEXT    NOT NULL DEFAULT '',
    result_json           TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_curtain_events_t ON curtain_events(t, id);
CREATE INDEX IF NOT EXISTS idx_curtain_plans_id ON curtain_plans(id DESC);
CREATE INDEX IF NOT EXISTS idx_curtain_plans_status ON curtain_plans(status);
"""

# 初始演示实测（v1）：400×260cm 展墙，120×80cm 光斑，
# 09:00–10:20 之间沿“左下 -> 右上”每 20 分钟一个测点、匀速移动。
SEED_SET: dict[str, Any] = {
    "wall_width": 400.0,
    "wall_height": 260.0,
    "spot_width": 120.0,
    "spot_height": 80.0,
    "note": "初始实测（演示数据）：光斑 120×80cm，沿左下至右上匀速移动，测点间隔 20 分钟",
    "points": [
        ("09:00:00", 32400.0, 10.0, 170.0),
        ("09:20:00", 33600.0, 70.0, 140.0),
        ("09:40:00", 34800.0, 130.0, 110.0),
        ("10:00:00", 36000.0, 190.0, 80.0),
        ("10:20:00", 37200.0, 250.0, 50.0),
    ],
    # 两条按 v1 实测全程不晒的初始登记（原登记长期保留，校正后可能进入待挪清单）。
    "positions": [
        {
            "name": "挂位 A-01 · 右下",
            "x": 280.0,
            "y": 180.0,
            "w": 100.0,
            "h": 70.0,
        },
        {
            "name": "挂位 A-02 · 左上",
            "x": 10.0,
            "y": 10.0,
            "w": 80.0,
            "h": 50.0,
        },
    ],
}


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个带合理并发参数的 SQLite 连接（行工厂为 Row）。"""
    path = db_path or get_db_path()
    conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str | None = None, seed: bool = True) -> str:
    """建表并在空库时写入种子实测与登记。返回数据库路径。"""
    path = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        count = conn.execute("SELECT COUNT(*) AS c FROM measurement_sets").fetchone()["c"]
        if count == 0 and seed:
            _seed_initial(conn)
    finally:
        conn.close()
    return path


def _seed_initial(conn: sqlite3.Connection) -> None:
    """在单个事务内写入 v1 实测集、测点与初始挂位。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            INSERT INTO measurement_sets
                (version, wall_width, wall_height, spot_width, spot_height, note, is_active)
            VALUES (1, ?, ?, ?, ?, ?, 1)
            """,
            (
                SEED_SET["wall_width"],
                SEED_SET["wall_height"],
                SEED_SET["spot_width"],
                SEED_SET["spot_height"],
                SEED_SET["note"],
            ),
        )
        set_id = cur.lastrowid
        for seq, (label, t, x, y) in enumerate(SEED_SET["points"]):
            conn.execute(
                """
                INSERT INTO measurement_points (set_id, seq, t, t_label, x, y)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (set_id, seq, t, label, x, y),
            )
        for pos in SEED_SET["positions"]:
            conn.execute(
                """
                INSERT INTO positions (name, x, y, w, h, meas_version)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (pos["name"], pos["x"], pos["y"], pos["w"], pos["h"]),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_active_set(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """读取当前现行（is_active=1）实测集及其测点。"""
    row = conn.execute(
        """
        SELECT * FROM measurement_sets WHERE is_active = 1
        ORDER BY version DESC LIMIT 1
        """
    ).fetchone()
    if row is None:
        # 兜底：没有 active 标记时取最高版本（正常流程不会发生）。
        row = conn.execute(
            "SELECT * FROM measurement_sets ORDER BY version DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None
    points = [
        dict(r)
        for r in conn.execute(
            "SELECT seq, t, t_label, x, y FROM measurement_points "
            "WHERE set_id = ? ORDER BY seq ASC",
            (row["id"],),
        ).fetchall()
    ]
    return {"set": dict(row), "points": points}


def list_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM positions ORDER BY id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def insert_position(
    conn: sqlite3.Connection,
    name: str,
    rect: dict[str, float],
    meas_version: int,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO positions (name, x, y, w, h, meas_version)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (name, rect["x"], rect["y"], rect["w"], rect["h"], meas_version),
    )
    return int(cur.lastrowid)


def insert_correction(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    points: list[dict[str, Any]],
) -> int:
    """原子写入一组新实测并切换为现行版本。返回新 set id。

    调用方应已完成全部校验；本函数自身再包一层事务，任何异常都会回滚，
    原 active 实测不受影响。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM measurement_sets"
        ).fetchone()
        version = int(version_row["v"])
        cur = conn.execute(
            """
            INSERT INTO measurement_sets
                (version, wall_width, wall_height, spot_width, spot_height, note, is_active)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            """,
            (
                version,
                payload["wall_width"],
                payload["wall_height"],
                payload["spot_width"],
                payload["spot_height"],
                payload.get("note", ""),
            ),
        )
        set_id = int(cur.lastrowid)
        for seq, p in enumerate(points):
            conn.execute(
                """
                INSERT INTO measurement_points (set_id, seq, t, t_label, x, y)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (set_id, seq, p["t"], p["t_label"], p["x"], p["y"]),
            )
        conn.execute("UPDATE measurement_sets SET is_active = 0 WHERE is_active = 1")
        conn.execute("UPDATE measurement_sets SET is_active = 1 WHERE id = ?", (set_id,))
        conn.execute("COMMIT")
        return set_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


# --------------------------------------------------------------------------- #
# 帘控：实际开合记录 + 排表
# --------------------------------------------------------------------------- #


def list_curtain_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """全部实际开合记录，按时序 (t, id) 升序。"""
    rows = conn.execute(
        "SELECT * FROM curtain_events ORDER BY t ASC, id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def insert_curtain_event(
    conn: sqlite3.Connection, kind: str, t: float, t_label: str, note: str = ""
) -> int:
    cur = conn.execute(
        """
        INSERT INTO curtain_events (kind, t, t_label, note)
        VALUES (?, ?, ?, ?)
        """,
        (kind, t, t_label, note[:100]),
    )
    return int(cur.lastrowid)


def insert_curtain_plan(
    conn: sqlite3.Connection,
    *,
    now_t: float,
    now_label: str,
    max_closes: int,
    min_open_gap: float,
    position_ids: list[int],
    basis_version: int,
    basis_events_sig: str,
    result_json: str,
) -> int:
    import json

    cur = conn.execute(
        """
        INSERT INTO curtain_plans
            (now_t, now_label, max_closes, min_open_gap, position_ids,
             basis_version, basis_events_sig, status, stale_reason, result_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'current', '', ?)
        """,
        (
            now_t,
            now_label,
            max_closes,
            min_open_gap,
            json.dumps(position_ids, ensure_ascii=False),
            basis_version,
            basis_events_sig,
            result_json,
        ),
    )
    return int(cur.lastrowid)


def get_latest_curtain_plan(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM curtain_plans ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def list_curtain_plans(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, created_at, now_t, now_label, max_closes, min_open_gap, "
        "position_ids, basis_version, basis_events_sig, status, stale_reason "
        "FROM curtain_plans ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def mark_curtain_plans_stale(conn: sqlite3.Connection, reason: str) -> int:
    """把所有仍为 current 的排表标为待重排（实测依据变化时调用）。返回更新行数。"""
    cur = conn.execute(
        "UPDATE curtain_plans SET status = 'stale', stale_reason = ? "
        "WHERE status = 'current'",
        (reason[:200],),
    )
    return int(cur.rowcount)


def mark_latest_curtain_plan_stale(conn: sqlite3.Connection, reason: str) -> int:
    """只把最新一张排表标为待重排（新增实际开合记录后调用）。"""
    row = conn.execute("SELECT MAX(id) AS mid FROM curtain_plans").fetchone()
    mid = row["mid"] if row else None
    if mid is None:
        return 0
    cur = conn.execute(
        "UPDATE curtain_plans SET status = 'stale', stale_reason = ? "
        "WHERE id = ? AND status = 'current'",
        (reason[:200], mid),
    )
    return int(cur.rowcount)


def set_curtain_plan_status(
    conn: sqlite3.Connection, plan_id: int, status: str, reason: str = ""
) -> None:
    conn.execute(
        "UPDATE curtain_plans SET status = ?, stale_reason = ? WHERE id = ?",
        (status, reason[:200], plan_id),
    )


def reset_curtain_data(conn: sqlite3.Connection) -> dict[str, int]:
    """开始新班：清空帘控开合记录与排表（实测与挂位不动）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        ev = conn.execute("DELETE FROM curtain_events").rowcount
        pl = conn.execute("DELETE FROM curtain_plans").rowcount
        conn.execute("COMMIT")
        return {"events_deleted": int(ev or 0), "plans_deleted": int(pl or 0)}
    except Exception:
        conn.execute("ROLLBACK")
        raise


if __name__ == "__main__":
    path = init_db()
    print(f"SQLite 已初始化：{path}")
    c = connect(path)
    try:
        active = get_active_set(c)
        print(
            f"现行实测 v{active['set']['version']}："
            f"墙 {active['set']['wall_width']}×{active['set']['wall_height']}，"
            f"光斑 {active['set']['spot_width']}×{active['set']['spot_height']}，"
            f"测点 {len(active['points'])} 个，"
            f"登记挂位 {len(list_positions(c))} 条"
        )
    finally:
        c.close()
