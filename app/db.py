"""SQLite 持久化层：釉色余量台账、排窑计划、出窑实况、入账流水与实报更正。

设计要点
--------
* ``firing_report.kiln_no`` 为主键 => 同一窑号天然只入账一次；
  业务层在入账前再查一次并加进程锁，返回首次记录，绝不重复扣余量。
* 每一条实报片子都写 ``firing_piece``（当前版实况），
  并写一条 ``stock_movement``（每片 -1，破片同样扣减）。
* 实报更正采用“版本快照”：首次入账写 ``firing_report_revision`` v1，
  每次更正追加 v2/v3…（历版可查）；``firing_piece`` 只保留当前版片单，
  因此完成对照推导始终以“各窑当前实报”为准。
* ``ledger_event.seq`` 是跨表的全局入账顺序（首次入账 / 盘点 / 更正），
  更正调账时据此判断某釉的盘点是否发生在该窑首次入账之后。
* ``plate`` 登记“版号”及其有效期；更正时版号不存在或已过期整笔退回
  （业务层在同一事务内校验并写入，失败即 rollback）。
* ``inventory_count`` 记录每次 ``POST /api/glazes`` 的盘点实点数，
  是“该釉已登记过实点数”的凭据。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Optional

# 测试可在导入前设置 APP_DB 指向临时库；默认在工作目录 data/kiln.db。
DEFAULT_DB_PATH = os.path.join("data", "kiln.db")
BOOKING_LOCK = threading.RLock()   # 入账/盘点/更正：查重+扣减+版本化原子化，串行化入账顺序
PLAN_LOCK = threading.Lock()       # 计划落库：串行化全局窑次序号分配

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS app_config (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glaze (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    remaining   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    mode          TEXT NOT NULL,              -- explicit | next
    kiln_prefix   TEXT NOT NULL,
    status        TEXT NOT NULL,              -- complete | partial | all_done
    kiln_count    INTEGER NOT NULL DEFAULT 0,
    request_json  TEXT NOT NULL,
    result_json   TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_kiln (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES plan(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,             -- 本计划内第几窑（1 起）
    kiln_seq    INTEGER NOT NULL UNIQUE,       -- 全局窑次序号
    kiln_no     TEXT NOT NULL,                -- 对外窑号，如 K1 / K2
    UNIQUE(plan_id, seq)
);

CREATE TABLE IF NOT EXISTS plan_piece (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_kiln_id  INTEGER NOT NULL REFERENCES plan_kiln(id) ON DELETE CASCADE,
    zone          INTEGER NOT NULL CHECK (zone IN (1, 2)),
    slot          INTEGER NOT NULL,
    glaze_code    TEXT NOT NULL,
    UNIQUE(plan_kiln_id, zone, slot)
);

CREATE TABLE IF NOT EXISTS firing_report (
    kiln_no            TEXT PRIMARY KEY,      -- 同一窑号只入账一次
    plan_id            INTEGER REFERENCES plan(id) ON DELETE SET NULL,
    note               TEXT NOT NULL DEFAULT '',
    raw_json           TEXT NOT NULL,          -- 当前版请求报文（初版原文保存在 revision v1）
    idempotent_replay  INTEGER NOT NULL DEFAULT 0,
    current_version    INTEGER NOT NULL DEFAULT 1,  -- 当前实报版本号（1=首次入账）
    created_at         TEXT NOT NULL         -- 首次入账时间（更正不覆盖，用于功能启用门槛）
);

CREATE TABLE IF NOT EXISTS firing_piece (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no      TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    zone         INTEGER NOT NULL CHECK (zone IN (1, 2)),
    slot         INTEGER,
    glaze_code   TEXT NOT NULL,
    intact       INTEGER NOT NULL,
    raw_json     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS firing_report_revision (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no          TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    version_no       INTEGER NOT NULL,        -- 1=首次入账，2 起为更正版
    kind             TEXT NOT NULL,           -- initial | correction
    plate_no         TEXT,                    -- 更正所凭版号（初版为 NULL）
    note             TEXT NOT NULL DEFAULT '',
    raw_json         TEXT NOT NULL,           -- 该版完整请求报文（历版可查）
    pieces_json      TEXT NOT NULL,           -- 该版片单（归一化后）
    adjustments_json TEXT NOT NULL DEFAULT '[]', -- 更正调账明细（初版为 []）
    piece_count      INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    UNIQUE(kiln_no, version_no)
);

CREATE TABLE IF NOT EXISTS stock_movement (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kiln_no      TEXT NOT NULL REFERENCES firing_report(kiln_no) ON DELETE CASCADE,
    glaze_code   TEXT NOT NULL,
    delta        INTEGER NOT NULL,             -- 入账每片 -1；更正为 旧片数-新片数（可正可负）
    created_at   TEXT NOT NULL,
    event_type   TEXT NOT NULL DEFAULT 'booking',  -- booking | correction
    revision_id INTEGER                       -- 更正流水关联的 revision id
);

CREATE TABLE IF NOT EXISTS inventory_count (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    glaze_code        TEXT NOT NULL,
    counted_remaining INTEGER NOT NULL,       -- 盘点实点数（登记后台账以此为准）
    before_remaining   INTEGER NOT NULL,       -- 登记前台账余量
    delta             INTEGER NOT NULL,       -- 盘点带来的台账调整
    source            TEXT NOT NULL DEFAULT 'api',
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plate (
    plate_no     TEXT PRIMARY KEY,            -- 版号，如 PB-2026-001
    title        TEXT NOT NULL DEFAULT '',
    glaze_codes  TEXT NOT NULL DEFAULT '[]',  -- 该版相关釉色（JSON 数组，可选）
    valid_from   TEXT,                        -- ISO-8601 生效时间，可空
    expires_at   TEXT,                        -- ISO-8601 过期时间，可空（空=长期有效）
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger_event (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,  -- 全局入账顺序（单调）
    kind       TEXT NOT NULL,                 -- report_initial|report_correction|inventory_count|...
    kiln_no    TEXT,
    glaze_code TEXT,
    ref_id     INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_kiln_plan ON plan_kiln(plan_id);
CREATE INDEX IF NOT EXISTS idx_plan_piece_kiln ON plan_piece(plan_kiln_id);
CREATE INDEX IF NOT EXISTS idx_firing_piece_kiln ON firing_piece(kiln_no);
CREATE INDEX IF NOT EXISTS idx_stock_movement_glaze ON stock_movement(glaze_code);
CREATE INDEX IF NOT EXISTS idx_revision_kiln ON firing_report_revision(kiln_no, version_no);
CREATE INDEX IF NOT EXISTS idx_inventory_count_glaze ON inventory_count(glaze_code, id);
CREATE INDEX IF NOT EXISTS idx_ledger_event_kind ON ledger_event(kind);
CREATE INDEX IF NOT EXISTS idx_ledger_event_glaze ON ledger_event(glaze_code, seq);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> str:
    return os.environ.get("APP_DB") or DEFAULT_DB_PATH


def connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧版库做幂等加列（新库的 CREATE TABLE 已含这些列）。"""
    def columns(table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    report_cols = columns("firing_report")
    if "current_version" not in report_cols:
        conn.execute(
            "ALTER TABLE firing_report ADD COLUMN current_version "
            "INTEGER NOT NULL DEFAULT 1"
        )
    movement_cols = columns("stock_movement")
    if "event_type" not in movement_cols:
        conn.execute(
            "ALTER TABLE stock_movement ADD COLUMN event_type "
            "TEXT NOT NULL DEFAULT 'booking'"
        )
    if "revision_id" not in movement_cols:
        conn.execute("ALTER TABLE stock_movement ADD COLUMN revision_id INTEGER")
    _backfill_legacy_revisions(conn)


def _backfill_legacy_revisions(conn: sqlite3.Connection) -> None:
    """把旧版本库中已入账、但没有版本快照的窑次补成 revision v1。

    这样升级后“历版实报可查”对历史窑次同样完整；这些旧窑次的首次入账
    时间早于本次初始化写入的功能启用时刻，按规则不可更正（会被门槛拦截）。
    """
    reports = conn.execute(
        """
        SELECT fr.kiln_no, fr.raw_json, fr.note, fr.created_at
        FROM firing_report fr
        WHERE NOT EXISTS (
            SELECT 1 FROM firing_report_revision r
            WHERE r.kiln_no = fr.kiln_no AND r.version_no = 1
        )
        """
    ).fetchall()
    for rep in reports:
        piece_rows = conn.execute(
            "SELECT zone, slot, glaze_code, intact, raw_json "
            "FROM firing_piece WHERE kiln_no = ? ORDER BY id",
            (rep["kiln_no"],),
        ).fetchall()
        pieces = [
            {
                "glaze_code": p["glaze_code"],
                "zone": int(p["zone"]),
                "slot": p["slot"],
                "intact": bool(p["intact"]),
            }
            for p in piece_rows
        ]
        conn.execute(
            """
            INSERT INTO firing_report_revision(kiln_no, version_no, kind, plate_no,
                                               note, raw_json, pieces_json,
                                               adjustments_json, piece_count, created_at)
            VALUES (?, 1, 'initial', NULL, ?, ?, ?, '[]', ?, ?)
            """,
            (
                rep["kiln_no"],
                rep["note"] or "",
                rep["raw_json"] or "{}",
                json.dumps(pieces, ensure_ascii=False),
                len(pieces),
                rep["created_at"],
            ),
        )
        conn.execute(
            "INSERT INTO ledger_event(kind, kiln_no, glaze_code, ref_id, created_at) "
            "VALUES ('report_initial', ?, NULL, NULL, ?)",
            (rep["kiln_no"], rep["created_at"]),
        )


def seed_default_config(conn: sqlite3.Connection) -> None:
    """首次建库/重置后：更正功能默认启用，启用时刻记为本次初始化时间。

    对从旧版本升级而来的库，该时刻即“新功能上线启用时刻”：
    此前首次入账的窑次按规则不可更正。
    """
    ts = now_iso()
    conn.execute(
        "INSERT OR IGNORE INTO app_config(key, value, updated_at) "
        "VALUES ('correction_enabled', '1', ?)",
        (ts,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO app_config(key, value, updated_at) "
        "VALUES ('correction_enabled_at', ?, ?)",
        (ts, ts),
    )


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        seed_default_config(conn)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 功能开关 / 应用配置
# ---------------------------------------------------------------------------


def get_config(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM app_config WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_config(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO app_config(key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                       updated_at = excluded.updated_at
        """,
        (key, str(value), now_iso()),
    )


def get_feature_state(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "correction": {
            "enabled": get_config(conn, "correction_enabled", "1") != "0",
            "enabled_at": get_config(conn, "correction_enabled_at"),
        }
    }


def set_correction_feature(
    conn: sqlite3.Connection, enabled: bool, enabled_at: Optional[str] = None
) -> dict[str, Any]:
    set_config(conn, "correction_enabled", "1" if enabled else "0")
    if enabled_at is not None:
        set_config(conn, "correction_enabled_at", enabled_at)
    elif enabled and get_config(conn, "correction_enabled_at") is None:
        set_config(conn, "correction_enabled_at", now_iso())
    return get_feature_state(conn)


# ---------------------------------------------------------------------------
# 釉色台账
# ---------------------------------------------------------------------------


def list_glazes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT code, name, remaining, created_at, updated_at "
        "FROM glaze ORDER BY rowid"
    ).fetchall()
    return [dict(r) for r in rows]


def get_glaze_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {g["code"]: g for g in list_glazes(conn)}


def upsert_inventory(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """登记/覆盖釉色余量（inventory 接口使用，以本次上报数为准）。"""
    ts = now_iso()
    for item in items:
        conn.execute(
            """
            INSERT INTO glaze(code, name, remaining, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name <> '' THEN excluded.name
                            ELSE glaze.name END,
                remaining = excluded.remaining,
                updated_at = excluded.updated_at
            """,
            (
                item["code"],
                item.get("name") or "",
                int(item["remaining"]),
                ts,
                ts,
            ),
        )
    return list_glazes(conn)


def register_inventory_counts(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``POST /api/glazes`` 的盘点语义：覆盖台账并逐条落 ``inventory_count``。

    每条盘点同时写一条 ``ledger_event(kind='inventory_count')``，
    其 ``seq`` 即“盘点入账顺序”，供更正时判断是否已对该釉盘点。
    """
    ts = now_iso()
    count_rows: list[dict[str, Any]] = []
    for item in items:
        code = item["code"]
        before_row = conn.execute(
            "SELECT remaining FROM glaze WHERE code = ?", (code,)
        ).fetchone()
        before = int(before_row["remaining"]) if before_row is not None else 0
        counted = int(item["remaining"])
        conn.execute(
            """
            INSERT INTO glaze(code, name, remaining, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name <> '' THEN excluded.name
                            ELSE glaze.name END,
                remaining = excluded.remaining,
                updated_at = excluded.updated_at
            """,
            (code, item.get("name") or "", counted, ts, ts),
        )
        cur = conn.execute(
            """
            INSERT INTO inventory_count(glaze_code, counted_remaining,
                                        before_remaining, delta, source, note, created_at)
            VALUES (?, ?, ?, ?, 'api', '', ?)
            """,
            (code, counted, before, counted - before, ts),
        )
        count_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO ledger_event(kind, kiln_no, glaze_code, ref_id, created_at) "
            "VALUES ('inventory_count', NULL, ?, ?, ?)",
            (code, count_id, ts),
        )
        row = conn.execute(
            "SELECT * FROM inventory_count WHERE id = ?", (count_id,)
        ).fetchone()
        count_rows.append(dict(row))
    return list_glazes(conn), count_rows


def ensure_glazes_for_plan(
    conn: sqlite3.Connection, items: list[dict[str, Any]],
) -> None:
    """排窑时登记釉色：新釉以输入余片数建档；已存在的台账余量不被覆盖。"""
    ts = now_iso()
    for item in items:
        conn.execute(
            """
            INSERT INTO glaze(code, name, remaining, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name <> '' THEN excluded.name
                            ELSE glaze.name END,
                updated_at = excluded.updated_at
            """,
            (
                item["code"],
                item.get("name") or "",
                int(item.get("remaining", 0)),
                ts,
                ts,
            ),
        )


def deduct_piece(
    conn: sqlite3.Connection, glaze_code: str, kiln_no: str
) -> int:
    """一片出窑片子扣 1 余量（完好/破片都扣）。返回扣后余量。"""
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO glaze(code, name, remaining, created_at, updated_at)
        VALUES (?, '', 0, ?, ?)
        ON CONFLICT(code) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (glaze_code, ts, ts),
    )
    conn.execute(
        "UPDATE glaze SET remaining = remaining - 1, updated_at = ? "
        "WHERE code = ?",
        (ts, glaze_code),
    )
    conn.execute(
        "INSERT INTO stock_movement(kiln_no, glaze_code, delta, created_at) "
        "VALUES (?, ?, -1, ?)",
        (kiln_no, glaze_code, ts),
    )
    row = conn.execute(
        "SELECT remaining FROM glaze WHERE code = ?", (glaze_code,)
    ).fetchone()
    return int(row["remaining"])


def apply_correction_adjustment(
    conn: sqlite3.Connection,
    *,
    kiln_no: str,
    glaze_code: str,
    balance_delta: int,
    revision_id: int,
) -> int:
    """更正调账：按“更正前片数 - 更正后片数”调整该釉余量并写流水。

    ``balance_delta`` 为正表示多扣了要冲回，为负表示少扣了要补扣。
    返回调整后余量。
    """
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO glaze(code, name, remaining, created_at, updated_at)
        VALUES (?, '', 0, ?, ?)
        ON CONFLICT(code) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (glaze_code, ts, ts),
    )
    conn.execute(
        "UPDATE glaze SET remaining = remaining + ?, updated_at = ? WHERE code = ?",
        (int(balance_delta), ts, glaze_code),
    )
    conn.execute(
        """
        INSERT INTO stock_movement(kiln_no, glaze_code, delta, created_at,
                                   event_type, revision_id)
        VALUES (?, ?, ?, ?, 'correction', ?)
        """,
        (kiln_no, glaze_code, int(balance_delta), ts, revision_id),
    )
    row = conn.execute(
        "SELECT remaining FROM glaze WHERE code = ?", (glaze_code,)
    ).fetchone()
    return int(row["remaining"])


def get_glaze_remaining(conn: sqlite3.Connection, glaze_code: str) -> int:
    row = conn.execute(
        "SELECT remaining FROM glaze WHERE code = ?", (glaze_code,)
    ).fetchone()
    return int(row["remaining"]) if row is not None else 0


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------


def allocate_kiln_seq(conn: sqlite3.Connection, count: int) -> int:
    """返回本批第一个全局窑次序号（K{seq} 全局单调，避免跨计划窑号撞号）。"""
    row = conn.execute("SELECT COALESCE(MAX(kiln_seq), 0) AS m FROM plan_kiln").fetchone()
    return int(row["m"]) + 1


def insert_plan(
    conn: sqlite3.Connection,
    *,
    mode: str,
    kiln_prefix: str,
    status: str,
    kiln_count: int,
    request_json: str,
    result_json: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO plan(mode, kiln_prefix, status, kiln_count,
                         request_json, result_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mode,
            kiln_prefix,
            status,
            kiln_count,
            request_json,
            result_json,
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def insert_plan_kilns(
    conn: sqlite3.Connection, plan_id: int, kilns: list[dict[str, Any]]
) -> None:
    for kiln in kilns:
        cur = conn.execute(
            """
            INSERT INTO plan_kiln(plan_id, seq, kiln_seq, kiln_no)
            VALUES (?, ?, ?, ?)
            """,
            (plan_id, kiln["seq"], kiln["kiln_seq"], kiln["kiln_no"]),
        )
        pk_id = int(cur.lastrowid)
        for zone_key in ("zone_1", "zone_2"):
            zone = kiln[zone_key]
            for piece in zone["pieces"]:
                conn.execute(
                    """
                    INSERT INTO plan_piece(plan_kiln_id, zone, slot, glaze_code)
                    VALUES (?, ?, ?, ?)
                    """,
                    (pk_id, zone["zone"], piece["slot"], piece["glaze_code"]),
                )


def get_plan(conn: sqlite3.Connection, plan_id: int) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM plan WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    plan = dict(row)
    plan["request"] = json.loads(plan.pop("request_json"))
    plan["result"] = json.loads(plan.pop("result_json"))
    kiln_rows = conn.execute(
        "SELECT * FROM plan_kiln WHERE plan_id = ? ORDER BY seq", (plan_id,)
    ).fetchall()
    kilns = []
    for kr in kiln_rows:
        kiln = dict(kr)
        pieces = conn.execute(
            "SELECT zone, slot, glaze_code FROM plan_piece "
            "WHERE plan_kiln_id = ? ORDER BY zone, slot",
            (kr["id"],),
        ).fetchall()
        kiln["pieces"] = [dict(p) for p in pieces]
        kilns.append(kiln)
    plan["kilns"] = kilns
    return plan


def list_plans(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, mode, kiln_prefix, status, kiln_count, created_at "
        "FROM plan ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 版号登记
# ---------------------------------------------------------------------------


def insert_plate(
    conn: sqlite3.Connection,
    *,
    plate_no: str,
    title: str,
    glaze_codes: list[str],
    valid_from: Optional[str],
    expires_at: Optional[str],
    note: str,
) -> sqlite3.Row:
    conn.execute(
        """
        INSERT INTO plate(plate_no, title, glaze_codes, valid_from, expires_at,
                          note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            plate_no,
            title or "",
            json.dumps(glaze_codes or [], ensure_ascii=False),
            valid_from,
            expires_at,
            note or "",
            now_iso(),
        ),
    )
    return get_plate_row(conn, plate_no)  # type: ignore[return-value]


def get_plate_row(conn: sqlite3.Connection, plate_no: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM plate WHERE plate_no = ?", (plate_no,)
    ).fetchone()


def list_plate_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM plate ORDER BY rowid").fetchall()


# ---------------------------------------------------------------------------
# 出窑报告 / 版本
# ---------------------------------------------------------------------------


def get_report_row(
    conn: sqlite3.Connection, kiln_no: str
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM firing_report WHERE kiln_no = ?", (kiln_no,)
    ).fetchone()


def get_report_pieces(
    conn: sqlite3.Connection, kiln_no: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, kiln_no, zone, slot, glaze_code, intact, raw_json "
        "FROM firing_piece WHERE kiln_no = ? ORDER BY id",
        (kiln_no,),
    ).fetchall()
    return [dict(r) for r in rows]


def insert_report(
    conn: sqlite3.Connection,
    *,
    kiln_no: str,
    plan_id: Optional[int],
    note: str,
    raw_json: str,
    pieces: list[dict[str, Any]],
) -> None:
    conn.execute(
        """
        INSERT INTO firing_report(kiln_no, plan_id, note, raw_json,
                                  idempotent_replay, current_version, created_at)
        VALUES (?, ?, ?, ?, 0, 1, ?)
        """,
        (kiln_no, plan_id, note or "", raw_json, now_iso()),
    )
    _insert_piece_rows(conn, kiln_no, pieces)


def _insert_piece_rows(
    conn: sqlite3.Connection, kiln_no: str, pieces: list[dict[str, Any]]
) -> None:
    for p in pieces:
        conn.execute(
            """
            INSERT INTO firing_piece(kiln_no, zone, slot, glaze_code,
                                     intact, raw_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                kiln_no,
                int(p["zone"]),
                p.get("slot"),
                p["glaze_code"],
                1 if p["intact"] else 0,
                json.dumps(p.get("raw", p), ensure_ascii=False),
            ),
        )


def replace_report_pieces(
    conn: sqlite3.Connection, kiln_no: str, pieces: list[dict[str, Any]]
) -> None:
    """更正时把当前版片单整体替换为正确片单（旧版保存在 revision 表）。"""
    conn.execute("DELETE FROM firing_piece WHERE kiln_no = ?", (kiln_no,))
    _insert_piece_rows(conn, kiln_no, pieces)


def update_report_current(
    conn: sqlite3.Connection,
    *,
    kiln_no: str,
    raw_json: str,
    note: str,
    current_version: int,
) -> None:
    conn.execute(
        "UPDATE firing_report SET raw_json = ?, note = ?, current_version = ? "
        "WHERE kiln_no = ?",
        (raw_json, note or "", current_version, kiln_no),
    )


def mark_replay(conn: sqlite3.Connection, kiln_no: str) -> None:
    conn.execute(
        "UPDATE firing_report SET idempotent_replay = 1 WHERE kiln_no = ?",
        (kiln_no,),
    )


def next_version_no(conn: sqlite3.Connection, kiln_no: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) AS m "
        "FROM firing_report_revision WHERE kiln_no = ?",
        (kiln_no,),
    ).fetchone()
    return int(row["m"]) + 1


def insert_revision(
    conn: sqlite3.Connection,
    *,
    kiln_no: str,
    version_no: int,
    kind: str,
    plate_no: Optional[str],
    note: str,
    raw_json: str,
    pieces: list[dict[str, Any]],
    adjustments: list[dict[str, Any]],
) -> int:
    cur = conn.execute(
        """
        INSERT INTO firing_report_revision(kiln_no, version_no, kind, plate_no,
                                          note, raw_json, pieces_json,
                                          adjustments_json, piece_count, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            kiln_no,
            version_no,
            kind,
            plate_no,
            note or "",
            raw_json,
            json.dumps(pieces, ensure_ascii=False),
            json.dumps(adjustments or [], ensure_ascii=False),
            len(pieces),
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def list_revision_rows(
    conn: sqlite3.Connection, kiln_no: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, kiln_no, version_no, kind, plate_no, note, "
        "piece_count, created_at FROM firing_report_revision "
        "WHERE kiln_no = ? ORDER BY version_no",
        (kiln_no,),
    ).fetchall()


def get_revision_row(
    conn: sqlite3.Connection, kiln_no: str, version_no: int
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM firing_report_revision "
        "WHERE kiln_no = ? AND version_no = ?",
        (kiln_no, version_no),
    ).fetchone()


def list_correction_rows(
    conn: sqlite3.Connection, kiln_no: Optional[str] = None
) -> list[sqlite3.Row]:
    """列出更正版（kind='correction'）摘要；可按窑号过滤，按时间/版本排序。"""
    if kiln_no is None:
        return conn.execute(
            "SELECT id, kiln_no, version_no, kind, plate_no, note, "
            "piece_count, created_at FROM firing_report_revision "
            "WHERE kind = 'correction' ORDER BY id"
        ).fetchall()
    return conn.execute(
        "SELECT id, kiln_no, version_no, kind, plate_no, note, "
        "piece_count, created_at FROM firing_report_revision "
        "WHERE kind = 'correction' AND kiln_no = ? ORDER BY version_no",
        (kiln_no,),
    ).fetchall()


def add_ledger_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    kiln_no: Optional[str] = None,
    glaze_code: Optional[str] = None,
    ref_id: Optional[int] = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO ledger_event(kind, kiln_no, glaze_code, ref_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (kind, kiln_no, glaze_code, ref_id, now_iso()),
    )
    return int(cur.lastrowid)


def get_initial_event_seq(conn: sqlite3.Connection, kiln_no: str) -> int:
    row = conn.execute(
        "SELECT seq FROM ledger_event WHERE kind = 'report_initial' "
        "AND kiln_no = ? ORDER BY seq LIMIT 1",
        (kiln_no,),
    ).fetchone()
    return int(row["seq"]) if row is not None else 0


def get_count_event_after(
    conn: sqlite3.Connection, glaze_code: str, after_seq: int
) -> Optional[sqlite3.Row]:
    """该釉在 ``after_seq``（某窑首次入账事件序）之后的第一次盘点记录。"""
    return conn.execute(
        """
        SELECT ic.*, le.seq AS event_seq, le.created_at AS event_created_at
        FROM inventory_count ic
        JOIN ledger_event le
          ON le.kind = 'inventory_count' AND le.ref_id = ic.id
        WHERE ic.glaze_code = ? AND le.seq > ?
        ORDER BY le.seq ASC
        LIMIT 1
        """,
        (glaze_code, after_seq),
    ).fetchone()


def list_reports(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT kiln_no, plan_id, note, idempotent_replay, current_version, created_at "
        "FROM firing_report ORDER BY rowid"
    ).fetchall()
    out = []
    for r in rows:
        rep = dict(r)
        pieces = get_report_pieces(conn, rep["kiln_no"])
        rep["pieces"] = pieces
        rep["piece_count"] = len(pieces)
        rep["intact_count"] = sum(1 for p in pieces if p["intact"])
        rep["broken_count"] = rep["piece_count"] - rep["intact_count"]
        rep["revision_count"] = conn.execute(
            "SELECT COUNT(*) AS c FROM firing_report_revision WHERE kiln_no = ?",
            (rep["kiln_no"],),
        ).fetchone()["c"]
        out.append(rep)
    return out


def completed_pairs(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """从各窑“当前版”实报推导已完成对照：同窑、同区、两片均完好的釉对。

    更正只替换当前版片单、旧版进入 revision 历史表，因此这里天然按
    各窑当前实报认定；某窑更正后不再合格时，别窑仍有的合格实况继续算数。
    """
    rows = conn.execute(
        """
        SELECT kiln_no, zone, glaze_code, intact
        FROM firing_piece
        WHERE intact = 1
        ORDER BY kiln_no, zone, id
        """
    ).fetchall()
    # (kiln_no, zone) -> 该组内完好釉色集合
    groups: dict[tuple[str, int], set[str]] = {}
    for r in rows:
        key = (r["kiln_no"], int(r["zone"]))
        groups.setdefault(key, set()).add(r["glaze_code"])
    done: set[tuple[str, str]] = set()
    for codes in groups.values():
        codes = sorted(codes)
        for i in range(len(codes)):
            for j in range(i + 1, len(codes)):
                a, b = codes[i], codes[j]
                done.add((a, b) if a < b else (b, a))
    return done


def reset_all(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {
        "stock_movement": conn.execute("SELECT COUNT(*) c FROM stock_movement").fetchone()["c"],
        "firing_piece": conn.execute("SELECT COUNT(*) c FROM firing_piece").fetchone()["c"],
        "firing_report_revision": conn.execute(
            "SELECT COUNT(*) c FROM firing_report_revision"
        ).fetchone()["c"],
        "firing_report": conn.execute("SELECT COUNT(*) c FROM firing_report").fetchone()["c"],
        "inventory_count": conn.execute("SELECT COUNT(*) c FROM inventory_count").fetchone()["c"],
        "ledger_event": conn.execute("SELECT COUNT(*) c FROM ledger_event").fetchone()["c"],
        "plate": conn.execute("SELECT COUNT(*) c FROM plate").fetchone()["c"],
        "plan_piece": conn.execute("SELECT COUNT(*) c FROM plan_piece").fetchone()["c"],
        "plan_kiln": conn.execute("SELECT COUNT(*) c FROM plan_kiln").fetchone()["c"],
        "plan": conn.execute("SELECT COUNT(*) c FROM plan").fetchone()["c"],
        "glaze": conn.execute("SELECT COUNT(*) c FROM glaze").fetchone()["c"],
        "app_config": conn.execute("SELECT COUNT(*) c FROM app_config").fetchone()["c"],
    }
    conn.execute("DELETE FROM stock_movement")
    conn.execute("DELETE FROM firing_piece")
    conn.execute("DELETE FROM firing_report_revision")
    conn.execute("DELETE FROM firing_report")
    conn.execute("DELETE FROM inventory_count")
    conn.execute("DELETE FROM ledger_event")
    conn.execute("DELETE FROM plate")
    conn.execute("DELETE FROM plan_piece")
    conn.execute("DELETE FROM plan_kiln")
    conn.execute("DELETE FROM plan")
    conn.execute("DELETE FROM glaze")
    conn.execute("DELETE FROM app_config")
    conn.execute("DELETE FROM sqlite_sequence")
    # 重置后恢复“更正功能默认启用、启用时刻为重置时刻”的干净演示状态。
    seed_default_config(conn)
    return counts
