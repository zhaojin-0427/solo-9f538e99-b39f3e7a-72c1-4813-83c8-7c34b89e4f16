"""SQLite 持久层：实测校正集（含历史版本）、已登记挂位、实际开合记录与排帘表。

并发策略
--------
* 数据库打开即启用 WAL 与 ``busy_timeout``：校正写事务很短且原子提交，
  提交期间其他窗口的查询仍能读到上一份已提交的现行实测，不会被写锁阻塞。
* 校正采用“整组插入新实测集 -> 切换 active 标记 -> 提交”的单事务；
  任何校验失败或异常都不会留下半套数据，现行实测原样保留。
* 开合记录与排帘表都是单行 INSERT（autocommit 下各自成事务），
  排帘结果只是把当时所用依据（实测版本 + 开合记录最大 id）一并存档，
  是否“待重排”在读取时按当前依据实时派生，不需要回写状态。
"""

from __future__ import annotations

import json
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

-- 值班员按时序记下的实际开合（事实记录，只增不改；action 受交替约束，由路由层校验）
CREATE TABLE IF NOT EXISTS curtain_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    t           REAL    NOT NULL,
    action      TEXT    NOT NULL CHECK (action IN ('open', 'close')),
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
);

-- 每次生成的排帘表（含排不出时的冲突说明），连同所用依据一起存档；
-- 依据（实测版本 / 开合记录）之后发生变化时，该表在读取时被标为“待重排”。
CREATE TABLE IF NOT EXISTS schedules (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime')),
    meas_version     INTEGER NOT NULL,
    events_last_id   INTEGER NOT NULL DEFAULT 0,
    now_t            REAL    NOT NULL,
    max_closes       INTEGER NOT NULL CHECK (max_closes >= 0),
    min_open_seconds REAL    NOT NULL CHECK (min_open_seconds >= 0),
    position_ids     TEXT    NOT NULL,
    feasible         INTEGER NOT NULL CHECK (feasible IN (0, 1)),
    result_json      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_measurement_points_set
    ON measurement_points(set_id, seq);
CREATE INDEX IF NOT EXISTS idx_measurement_sets_active
    ON measurement_sets(is_active);
CREATE INDEX IF NOT EXISTS idx_positions_version
    ON positions(meas_version);
CREATE INDEX IF NOT EXISTS idx_curtain_events_t
    ON curtain_events(t, id);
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
# 实际开合记录
# --------------------------------------------------------------------------- #


def list_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """全部实际开合记录，按 (时刻, id) 升序（即登记时序）。"""
    rows = conn.execute(
        "SELECT id, t, action, created_at FROM curtain_events ORDER BY t ASC, id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def last_event_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM curtain_events").fetchone()
    return int(row["m"])


def insert_event(conn: sqlite3.Connection, t: float, action: str) -> int:
    cur = conn.execute(
        "INSERT INTO curtain_events (t, action) VALUES (?, ?)",
        (t, action),
    )
    return int(cur.lastrowid)


def append_event_checked(
    conn: sqlite3.Connection, t: float, action: str
) -> int:
    """在单个 IMMEDIATE 事务内校验交替/时序并追加开合记录。

    校验失败抛 ``ValueError``（消息面向值班员）；任何异常都会回滚，
    避免双击/并发下出现两条相同动作导致合帘次数重复统计。
    """
    from .geom import format_clock  # 局部导入，避免模块级循环依赖

    conn.execute("BEGIN IMMEDIATE")
    try:
        last = conn.execute(
            "SELECT t, action FROM curtain_events ORDER BY t DESC, id DESC LIMIT 1"
        ).fetchone()
        expected = "close" if (last is None or last["action"] == "open") else "open"
        if action != expected:
            cur = "开" if expected == "close" else "合"
            want = "合帘" if expected == "close" else "开帘"
            raise ValueError(
                f"帘当前已是{cur}态，下一条应记「{want}」；开合记录须按时序交替登记"
            )
        if last is not None and t <= float(last["t"]) + 1e-6:
            raise ValueError(
                f"时刻须晚于上一条记录（{format_clock(last['t'])} "
                f"{'合帘' if last['action'] == 'close' else '开帘'}），请按时序登记"
            )
        cur = conn.execute(
            "INSERT INTO curtain_events (t, action) VALUES (?, ?)",
            (t, action),
        )
        conn.execute("COMMIT")
        return int(cur.lastrowid)
    except Exception:
        conn.execute("ROLLBACK")
        raise


def clear_events(conn: sqlite3.Connection) -> int:
    """清空全部开合记录（演示/换班重置用）。返回删除条数。"""
    cur = conn.execute("DELETE FROM curtain_events")
    return int(cur.rowcount)


# --------------------------------------------------------------------------- #
# 排帘表
# --------------------------------------------------------------------------- #


def insert_schedule(
    conn: sqlite3.Connection,
    *,
    meas_version: int,
    events_last_id: int,
    now_t: float,
    max_closes: int,
    min_open_seconds: float,
    position_ids: list[int],
    feasible: bool,
    result_json: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO schedules
            (meas_version, events_last_id, now_t, max_closes, min_open_seconds,
             position_ids, feasible, result_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            meas_version,
            events_last_id,
            now_t,
            max_closes,
            min_open_seconds,
            json.dumps(list(position_ids), ensure_ascii=False),
            1 if feasible else 0,
            result_json,
        ),
    )
    return int(cur.lastrowid)


def get_latest_schedule(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM schedules ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row is not None else None


def count_schedules(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM schedules").fetchone()
    return int(row["c"])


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
