"""SQLite 存储：航次核查、班报、核实记录、历史方案。

逐班存量轨迹不再逐班落库：能由“班报 + 当时选单”逐值还原的轨迹，保存时
替换为瘦身标记（见 ``core.slim_result_trajectories``），读取时还原；
对不上的旧轨迹保留原值。``slim_case_history`` 按航次分批处理旧数据，
每批一个事务，某批写失败整批回滚、保持原样可查，之后可重试。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from flask import Flask, g

from . import core

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    initial_stock TEXT NOT NULL,
    final_stock TEXT NOT NULL,
    capacity TEXT NOT NULL,
    fuel_limit TEXT NOT NULL,
    original_filename TEXT,
    last_searched_at TEXT,
    last_found INTEGER,
    last_plan_id INTEGER,
    last_result_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    pos INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    time_label TEXT NOT NULL DEFAULT '',
    cur_refuel INTEGER NOT NULL,
    cur_consume INTEGER NOT NULL,
    alt_refuel INTEGER NOT NULL,
    alt_consume INTEGER NOT NULL,
    UNIQUE(case_id, pos)
);

CREATE TABLE IF NOT EXISTS verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    shift_pos INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL,
    revoked_at TEXT,
    UNIQUE(case_id, shift_pos)
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    swaps_json TEXT NOT NULL,
    swap_count INTEGER NOT NULL,
    total_consume TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    result_json TEXT NOT NULL,
    slimmed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shifts_case ON shifts(case_id, pos);
CREATE INDEX IF NOT EXISTS idx_verifications_case ON verifications(case_id);
CREATE INDEX IF NOT EXISTS idx_plans_case ON plans(case_id, id);
"""

#: 老库补列：(表, 列, 列定义)。plans.slimmed_at 为 NULL 表示尚未做过瘦身处理。
_MIGRATIONS = ("plans", "slimmed_at", "slimmed_at TEXT"),


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_db_path(configured: str | None = None) -> str:
    path = configured or os.environ.get("AUDIT_DB")
    if path:
        return path
    # 默认放到项目根的 data/audit.db
    root = Path(__file__).resolve().parent.parent
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    return str(data_dir / "audit.db")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        db_path = current_db_path()
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        g.db = conn
    return g.db


def current_db_path() -> str:
    from flask import current_app

    return resolve_db_path(current_app.config.get("AUDIT_DB_PATH"))


def close_db(_exc: BaseException | None = None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """对已存在的老库补列（CREATE TABLE IF NOT EXISTS 不会修改旧表）。"""
    for table, column, ddl in _MIGRATIONS:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db(app: Flask | None = None) -> None:
    """可在应用启动时直接调用（不依赖请求上下文）。"""
    if app is not None:
        db_path = resolve_db_path(app.config.get("AUDIT_DB_PATH"))
    else:
        db_path = resolve_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)

    with app.app_context():
        init_db(app)


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------


def create_case(
    *,
    name: str,
    initial_stock: str,
    final_stock: str,
    capacity: str,
    fuel_limit: str,
    shifts: list[Any],
    original_filename: str | None = None,
) -> int:
    db = get_db()
    now = utc_now_iso()
    cur = db.execute(
        """
        INSERT INTO cases (name, initial_stock, final_stock, capacity, fuel_limit,
                           original_filename, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (name, initial_stock, final_stock, capacity, fuel_limit, original_filename, now),
    )
    case_id = cur.lastrowid
    for shift in shifts:
        db.execute(
            """
            INSERT INTO shifts (case_id, pos, label, time_label,
                                cur_refuel, cur_consume, alt_refuel, alt_consume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                shift.pos,
                shift.display_name,
                shift.time_label,
                shift.current.refuel,
                shift.current.consume,
                shift.alternative.refuel,
                shift.alternative.consume,
            ),
        )
    db.commit()
    return case_id


def list_cases() -> list[sqlite3.Row]:
    db = get_db()
    return list(
        db.execute(
            """
            SELECT c.*, (SELECT COUNT(*) FROM shifts s WHERE s.case_id = c.id) AS shift_count,
                   (SELECT COUNT(*) FROM verifications v
                      WHERE v.case_id = c.id AND v.revoked_at IS NULL) AS verified_count
            FROM cases c ORDER BY c.id DESC
            """
        ).fetchall()
    )


def get_case(case_id: int) -> sqlite3.Row | None:
    return get_db().execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()


def delete_case(case_id: int) -> None:
    db = get_db()
    db.execute("DELETE FROM cases WHERE id = ?", (case_id,))
    db.commit()


def list_shifts(case_id: int) -> list[sqlite3.Row]:
    return list(
        get_db()
        .execute("SELECT * FROM shifts WHERE case_id = ? ORDER BY pos", (case_id,))
        .fetchall()
    )


# ---------------------------------------------------------------------------
# 领域对象 / 轨迹瘦身
# ---------------------------------------------------------------------------


def shifts_to_domain(rows: list[sqlite3.Row]) -> list[core.Shift]:
    return [
        core.Shift(
            pos=int(r["pos"]),
            current=core.Report(int(r["cur_refuel"]), int(r["cur_consume"])),
            alternative=core.Report(int(r["alt_refuel"]), int(r["alt_consume"])),
            label=r["label"] or f"第 {int(r['pos']) + 1} 班",
            time_label=r["time_label"] or "",
        )
        for r in rows
    ]


def case_params_decimal(case: sqlite3.Row) -> dict[str, Decimal]:
    return {
        "initial_stock": Decimal(case["initial_stock"]),
        "final_stock": Decimal(case["final_stock"]),
        "capacity": Decimal(case["capacity"]),
        "fuel_limit": Decimal(case["fuel_limit"]),
    }


def case_domain(case_id: int) -> tuple[list[core.Shift], dict[str, Decimal]] | None:
    """航次的班报与四个核查参数（轨迹还原/瘦身校验的输入）；航次不存在返回 None。"""
    case = get_case(case_id)
    if case is None:
        return None
    return shifts_to_domain(list_shifts(case_id)), case_params_decimal(case)


def slim_result_for_case(case_id: int, result: dict[str, Any]) -> dict[str, Any]:
    """保存前调用：能逐值还原的轨迹替换为瘦身标记；其余字段（含当时的
    核实条件 verified_positions、结论与汇总值）原样保留。"""
    domain = case_domain(case_id)
    if domain is None:
        return result
    shifts, params = domain
    slimmed, _, _ = core.slim_result_trajectories(
        result, shifts, params["initial_stock"], params["final_stock"], params["capacity"]
    )
    return slimmed


def restore_result_for_case(case_id: int, result: dict[str, Any]) -> dict[str, Any]:
    """读取时调用：把瘦身标记还原为逐班存量数组，返回完整结果 JSON。"""
    domain = case_domain(case_id)
    if domain is None:
        return result
    shifts, params = domain
    return core.restore_result_trajectories(
        result, shifts, params["initial_stock"], params["final_stock"], params["capacity"]
    )


# ---------------------------------------------------------------------------
# Verifications
# ---------------------------------------------------------------------------


def list_verifications(case_id: int, *, active_only: bool = True) -> list[sqlite3.Row]:
    sql = "SELECT * FROM verifications WHERE case_id = ?"
    if active_only:
        sql += " AND revoked_at IS NULL"
    sql += " ORDER BY shift_pos"
    return list(get_db().execute(sql, (case_id,)).fetchall())


def verified_positions(case_id: int) -> set[int]:
    rows = list_verifications(case_id, active_only=True)
    return {int(r["shift_pos"]) for r in rows}


def set_verification(case_id: int, pos: int, verified: bool, note: str = "") -> None:
    db = get_db()
    now = utc_now_iso()
    existing = db.execute(
        "SELECT id FROM verifications WHERE case_id = ? AND shift_pos = ?",
        (case_id, pos),
    ).fetchone()
    if verified:
        if existing is None:
            db.execute(
                """
                INSERT INTO verifications (case_id, shift_pos, note, verified_at, revoked_at)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (case_id, pos, note, now),
            )
        else:
            db.execute(
                """
                UPDATE verifications
                   SET revoked_at = NULL, verified_at = ?, note = ?
                 WHERE case_id = ? AND shift_pos = ?
                """,
                (now, note, case_id, pos),
            )
    else:
        if existing is not None:
            db.execute(
                "UPDATE verifications SET revoked_at = ? WHERE case_id = ? AND shift_pos = ?",
                (now, case_id, pos),
            )
    db.commit()


# ---------------------------------------------------------------------------
# Plans / search state
# ---------------------------------------------------------------------------


def find_plan_by_swaps(case_id: int, swaps: list[int]) -> sqlite3.Row | None:
    swaps_json = json.dumps(sorted(swaps))
    return get_db().execute(
        "SELECT * FROM plans WHERE case_id = ? AND swaps_json = ? ORDER BY id DESC LIMIT 1",
        (case_id, swaps_json),
    ).fetchone()


def add_plan(case_id: int, result: dict[str, Any]) -> int:
    plan = result["plan"]
    swaps = sorted(plan["swaps"])
    existing = find_plan_by_swaps(case_id, swaps)
    if existing is not None:
        # 同一方案号沿用首次保存的结果（当时的核实条件与轨迹）；
        # 最近一次搜索自己的条件与结果由 save_search_state 独立保存。
        return int(existing["id"])

    stored_result = slim_result_for_case(case_id, result)
    now = utc_now_iso()
    db = get_db()
    cur = db.execute(
        """
        INSERT INTO plans (case_id, swaps_json, swap_count, total_consume,
                           conclusion, result_json, slimmed_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            case_id,
            json.dumps(swaps),
            plan["swap_count"],
            str(plan["total_consume"]),
            plan["conclusion"],
            json.dumps(stored_result, ensure_ascii=False),
            now,
            now,
        ),
    )
    db.commit()
    return int(cur.lastrowid)


def get_plan(case_id: int, plan_id: int) -> sqlite3.Row | None:
    return get_db().execute(
        "SELECT * FROM plans WHERE case_id = ? AND id = ?", (case_id, plan_id)
    ).fetchone()


def list_plans(case_id: int) -> list[sqlite3.Row]:
    return list(
        get_db()
        .execute("SELECT * FROM plans WHERE case_id = ? ORDER BY id DESC", (case_id,))
        .fetchall()
    )


def count_unslimmed_plans(case_id: int) -> int:
    row = get_db().execute(
        "SELECT COUNT(*) AS c FROM plans WHERE case_id = ? AND slimmed_at IS NULL",
        (case_id,),
    ).fetchone()
    return int(row["c"])


def save_search_state(case_id: int, result: dict[str, Any], plan_id: int | None) -> None:
    # 最近一次搜索自含当时的核实条件与结果，仅把可还原的逐班轨迹瘦身；
    # 读取时按结果内选单还原，不拿当前核实状态重算。
    stored_result = slim_result_for_case(case_id, result)
    db = get_db()
    db.execute(
        """
        UPDATE cases
           SET last_searched_at = ?, last_found = ?, last_plan_id = ?, last_result_json = ?
         WHERE id = ?
        """,
        (
            utc_now_iso(),
            1 if result.get("found") else 0,
            plan_id,
            json.dumps(stored_result, ensure_ascii=False),
            case_id,
        ),
    )
    db.commit()


# ---------------------------------------------------------------------------
# 旧数据分批瘦身
# ---------------------------------------------------------------------------


def _write_slimmed_plan(db: sqlite3.Connection, plan_id: int, result_json: str, now: str) -> None:
    """单条方案的瘦身写入（独立出来便于测试注入写失败）。"""
    db.execute(
        "UPDATE plans SET result_json = ?, slimmed_at = ? WHERE id = ?",
        (result_json, now, plan_id),
    )


def slim_case_history(case_id: int, batch_size: int = 20) -> dict[str, Any]:
    """对单个航次的旧方案与最近一次搜索结果分批瘦身。

    - 只处理本航次的行，其他航次照常读写；
    - 每批 ``batch_size`` 条方案一个事务：整批要么全部写入，要么整批回滚、
      保持原样可查；某批写失败即停止，已提交的批次保留，剩余之后可重试；
    - 轨迹有任何一点对不上的方案保留原值（计入 ``plans_kept``）；
    - 航次的最近一次搜索结果最后单独一批处理。
    """
    domain = case_domain(case_id)
    if domain is None:
        raise LookupError(f"case {case_id} not found")
    shifts, params = domain
    eval_args = (shifts, params["initial_stock"], params["final_stock"], params["capacity"])

    batch_size = max(1, min(int(batch_size), 500))
    db = get_db()
    summary: dict[str, Any] = {
        "case_id": case_id,
        "batch_size": batch_size,
        "plans_pending": 0,
        "plans_processed": 0,
        "plans_slimmed": 0,
        "plans_kept": 0,
        "trajectories_slimmed": 0,
        "trajectories_kept": 0,
        "batches": [],
        "failed_batch": None,
        "last_result": "skipped",
        "remaining_plans": 0,
    }

    rows = list(
        db.execute(
            """
            SELECT id, result_json FROM plans
             WHERE case_id = ? AND slimmed_at IS NULL
             ORDER BY id
            """,
            (case_id,),
        ).fetchall()
    )
    summary["plans_pending"] = len(rows)

    for batch_no, start in enumerate(range(0, len(rows), batch_size), start=1):
        batch = rows[start : start + batch_size]
        batch_info: dict[str, Any] = {
            "batch": batch_no,
            "plan_ids": [int(r["id"]) for r in batch],
            "status": "ok",
        }
        processed = slimmed = kept = 0
        traj_slimmed = traj_kept = 0
        try:
            # 默认隔离级别下，首个 UPDATE 隐式开启事务，commit/rollback 以批为单位
            now = utc_now_iso()
            for row in batch:
                plan_id = int(row["id"])
                try:
                    result = json.loads(row["result_json"])
                    new_result, s, k = core.slim_result_trajectories(result, *eval_args)
                except Exception:
                    # 单条数据无法解析/校验：保留原值，按已处理标记，不拖垮整批
                    new_result, s, k = None, 0, 1
                if new_result is not None and s > 0:
                    _write_slimmed_plan(db, plan_id, json.dumps(new_result, ensure_ascii=False), now)
                    slimmed += 1
                else:
                    db.execute("UPDATE plans SET slimmed_at = ? WHERE id = ?", (now, plan_id))
                    kept += 1
                traj_slimmed += s
                traj_kept += k
                processed += 1
            db.commit()
        except Exception as exc:
            # 某批写入失败：整批回滚，该批所有行保持原样可查，之后可重试
            db.rollback()
            batch_info["status"] = "failed"
            batch_info["error"] = str(exc)
            summary["failed_batch"] = batch_info
            summary["batches"].append(batch_info)
            break
        summary["plans_processed"] += processed
        summary["plans_slimmed"] += slimmed
        summary["plans_kept"] += kept
        summary["trajectories_slimmed"] += traj_slimmed
        summary["trajectories_kept"] += traj_kept
        summary["batches"].append(batch_info)

    # 最近一次搜索结果：无失败时最后单独一批处理（瘦的是它自己当时的结果，
    # 不触碰 verified_positions 等核实条件字段）
    if summary["failed_batch"] is None:
        case = get_case(case_id)
        raw = case["last_result_json"] if case is not None else None
        if raw and core.SLIMMED_STOCKS_KEY not in raw:
            try:
                result = json.loads(raw)
                new_result, s, _k = core.slim_result_trajectories(result, *eval_args)
                if s > 0:
                    db.execute(
                        "UPDATE cases SET last_result_json = ? WHERE id = ?",
                        (json.dumps(new_result, ensure_ascii=False), case_id),
                    )
                db.commit()
                summary["last_result"] = "slimmed" if s > 0 else "kept"
            except Exception as exc:
                db.rollback()
                summary["last_result"] = "failed"
                summary["last_result_error"] = str(exc)

    summary["remaining_plans"] = count_unslimmed_plans(case_id)
    return summary
