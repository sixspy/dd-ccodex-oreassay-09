"""发运放行 — 发运放行须交割吨已过账（oreassay-09 吨账发运闸案）。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from policies import SHIP_SETTLE_MUTEX_KEY, ship_settle_mutex

# 争用占位键「吨账放行互斥」：常量 SHIP_SETTLE_MUTEX_KEY 即字面量“吨账放行互斥”，
# 与交割过账共用，败阵会话只留 lock_events/审计痕，不产生正式放行写。
router = APIRouter(prefix="/api/ship", tags=["ship"])


class ShipBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    settle_id: int
    berth: str = ""
    note: str = ""


def _settle_snapshot(conn, settle_id: int, lot_id: int):
    return conn.execute(
        "SELECT * FROM settle_tonnes WHERE id=? AND lot_id=?", (settle_id, lot_id)
    ).fetchone()


def _deny_detail(body: ShipBody, settle, reason: str) -> str:
    """拒放须写吨位列状态：留痕带交割吨 status。"""
    settle_status = settle["status"] if settle else "missing"
    return (
        f"拒放 {body.code}：settle_id={body.settle_id} 交割吨状态={settle_status}；{reason}"
    )


@router.get("")
def list_ship(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT sr.*, l.code lot_code, st.status settle_status, "
            "CASE WHEN st.status='posted' THEN 1 ELSE 0 END settle_posted "
            "FROM ship_releases sr "
            "JOIN ore_lots l ON l.id=sr.lot_id "
            "JOIN settle_tonnes st ON st.id=sr.settle_id "
            "ORDER BY sr.id DESC"
        ).fetchall()
        out = rows_to_list(rows)
        for r in out:
            r["settle_posted"] = bool(r["settle_posted"])
        return out


@router.post("/release")
def release_ship(body: ShipBody, user=Depends(require_roles("assayer", "admin"))):
    """甲路径：交割吨未 posted 整笔拒写，正式放行条禁止落库。"""
    with connect() as conn:
        # 闸前校验：未过账/无此吨，整笔拒写并留痕（此时未持互斥，直接提交留痕）
        settle = _settle_snapshot(conn, body.settle_id, body.lot_id)
        if not settle:
            audit(
                conn, user["username"], "ship.release.denied", body.code,
                _deny_detail(body, settle, "交割吨不存在或与矿批不匹配"),
            )
            conn.commit()
            raise HTTPException(409, "须先回写并过账交割吨位方可发运放行：settle 未找到")
        if settle["status"] != "posted":
            audit(
                conn, user["username"], "ship.release.denied", body.code,
                _deny_detail(body, settle, "交割吨未过账"),
            )
            conn.commit()
            raise HTTPException(
                409, "发运放行须交割吨已过账：当前交割吨状态为 %s" % settle["status"]
            )

        rid: int | None = None
        try:
            with ship_settle_mutex(conn, user["username"]):
                # 互斥区内同事务复核，杜绝抢闸后吨态被改（吨过账与放行条同事务对账联查）
                settle = _settle_snapshot(conn, body.settle_id, body.lot_id)
                if not settle or settle["status"] != "posted":
                    audit(
                        conn, user["username"], "ship.release.denied", body.code,
                        _deny_detail(body, settle, "互斥复核交割吨未过账"),
                    )
                    raise HTTPException(409, "发运放行须交割吨已过账（互斥复核未过）")
                # 争用复核：同一矿批至多一条正式放行条，败阵会话零正式改只留痕
                existing = conn.execute(
                    "SELECT id FROM ship_releases WHERE lot_id=? AND status='released' LIMIT 1",
                    (body.lot_id,),
                ).fetchone()
                if existing:
                    audit(
                        conn, user["username"], "ship.release.denied", body.code,
                        f"拒放 {body.code}：lot_id={body.lot_id} 已有正式放行条 id={existing['id']}",
                    )
                    raise HTTPException(409, "该矿批已正式放行，禁止重复放行")
                if conn.execute(
                    "SELECT id FROM ship_releases WHERE code=?", (body.code,)
                ).fetchone():
                    raise HTTPException(409, "放行单号重复")
                cur = conn.execute(
                    "INSERT INTO ship_releases(code,lot_id,settle_id,status,released_at,released_by,berth,note) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        body.code,
                        body.lot_id,
                        body.settle_id,
                        "released",
                        time.time(),
                        user["username"],
                        body.berth,
                        body.note,
                    ),
                )
                rid = cur.lastrowid
                conn.execute("UPDATE ore_lots SET status='released' WHERE id=?", (body.lot_id,))
                record_change(conn, "ship_releases", rid, "status", "", "released", user["username"])
                audit(conn, user["username"], "ship.release", body.code, body.berth or "泊位待填")
                conn.commit()
        except HTTPException:
            # 统一提交互斥释放与拒放留痕，避免互斥行残留
            conn.commit()
            raise
        return row_to_dict(conn.execute("SELECT * FROM ship_releases WHERE id=?", (rid,)).fetchone())
