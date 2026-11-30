"""业务写路径策略 — 封样、品位证、扣湿、交割、发运。"""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager

from fastapi import HTTPException

from locks import try_acquire

# 吨账过账与放行联票的争用占位键（oreassay-09「吨账放行互斥」）。
SHIP_SETTLE_MUTEX_KEY = "吨账放行互斥"


def require_lot_open(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ore_lots WHERE id=?", (lot_id,)).fetchone()
    if not row:
        raise HTTPException(404, "矿批不存在")
    if row["status"] not in ("open", "assaying", "settling"):
        raise HTTPException(409, f"矿批状态为 {row['status']}，不可继续取样封样")
    return row


def require_sample_sealed(conn: sqlite3.Connection, sample_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sample_seals WHERE id=?", (sample_id,)).fetchone()
    if not row:
        raise HTTPException(404, "矿样不存在")
    if row["status"] != "sealed":
        raise HTTPException(409, "须先封样冻结方可出具正式品位证")
    return row


def count_official_certs(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM grade_certs WHERE cert_kind='official' AND status='active'"
    ).fetchone()["c"]


def require_moisture_locked(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM moisture_cuts WHERE lot_id=? AND status='locked' ORDER BY id DESC LIMIT 1",
        (lot_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "须先锁定扣湿系数方可回写交割吨位")
    return row


def require_official_grade(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT gc.* FROM grade_certs gc
        JOIN sample_seals ss ON ss.id = gc.sample_id
        WHERE ss.lot_id=? AND gc.cert_kind='official' AND gc.status='active'
        ORDER BY gc.id DESC LIMIT 1
        """,
        (lot_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "须有有效正式品位证方可交割")
    return row


def require_settle_posted(conn: sqlite3.Connection, lot_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM settle_tonnes WHERE lot_id=? AND status='posted' ORDER BY id DESC LIMIT 1",
        (lot_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "须先回写交割吨位方可发运放行")
    return row


def guard_write_path(
    conn: sqlite3.Connection,
    resource_key: str,
    holder: str,
    *,
    mandatory: bool = True,
) -> None:
    """争用关键写路径时尝试持有化验台锁。"""
    if not try_acquire(conn, resource_key, holder, "写路径守卫"):
        if mandatory:
            raise HTTPException(409, f"写路径资源被占用：{resource_key}")


@contextmanager
def ship_settle_mutex(conn: sqlite3.Connection, holder: str):
    """「吨账放行互斥」串行化交割过账与发运放行。

    以 ship_settle_mutex 单行主键作硬互斥；同时在 lock_events 留痕，
    败阵会话只留拒绝迹，不产生任何正式放行写。
    """
    lock_code = f"LK-MTX-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}"
    # BEGIN IMMEDIATE：抢到写锁后才进入临界区，双线程在此硬串行，杜绝无锁双成
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO ship_settle_mutex(resource_key,holder,lock_code,held_at) VALUES(?,?,?,?)",
            (SHIP_SETTLE_MUTEX_KEY, holder, lock_code, time.time()),
        )
    except sqlite3.IntegrityError:
        row = conn.execute(
            "SELECT holder FROM ship_settle_mutex WHERE resource_key=?",
            (SHIP_SETTLE_MUTEX_KEY,),
        ).fetchone()
        other = row["holder"] if row else "未知"
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                f"LK-DENY-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}",
                SHIP_SETTLE_MUTEX_KEY,
                holder,
                "acquire_denied",
                f"吨账放行互斥占用中：{other}",
                time.time(),
            ),
        )
        raise HTTPException(409, f"吨账放行互斥占用中：{other}")
    conn.execute(
        "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (lock_code, SHIP_SETTLE_MUTEX_KEY, holder, "acquire", "吨账放行互斥", time.time()),
    )
    try:
        yield
    finally:
        conn.execute(
            "DELETE FROM ship_settle_mutex WHERE resource_key=? AND holder=?",
            (SHIP_SETTLE_MUTEX_KEY, holder),
        )
        conn.execute(
            "INSERT INTO lock_events(code,resource_key,holder,action,reason,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                f"LK-MTXR-{int(time.time() * 1000) % 10_000_000:07d}-{os.urandom(2).hex()}",
                SHIP_SETTLE_MUTEX_KEY,
                holder,
                "release",
                "吨账放行互斥释放",
                time.time(),
            ),
        )