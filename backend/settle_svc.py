"""交割吨位回写。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, record_change
from policies import (
    SHIP_SETTLE_MUTEX_KEY,
    require_moisture_locked,
    require_official_grade,
    ship_settle_mutex,
)

# 过账与放行联票共用占位键「吨账放行互斥」（SHIP_SETTLE_MUTEX_KEY），禁止先放后补。
router = APIRouter(prefix="/api/settle", tags=["settle"])


class SettleBody(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    lot_id: int
    grade_cert_id: int
    moisture_cut_id: int
    note: str = ""


@router.get("")
def list_settle(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT st.*, l.code lot_code, "
            "(SELECT COUNT(*) FROM ship_releases sr WHERE sr.settle_id=st.id) bound_ship_count "
            "FROM settle_tonnes st "
            "JOIN ore_lots l ON l.id=st.lot_id ORDER BY st.id DESC"
        ).fetchall()
        out = rows_to_list(rows)
        for r in out:
            # 交割服务自身口径：仅 posted 吨可绑正式放行，影子/草稿不得绿
            r["shippable"] = r["status"] == "posted"
        return out


@router.post("/post")
def post_settle_tonnes(body: SettleBody, user=Depends(require_roles("assayer", "admin"))):
    """须扣湿已锁且存在正式品位证，否则拒写。与发运放行共用「吨账放行互斥」。"""
    with connect() as conn:
        lot = conn.execute("SELECT * FROM ore_lots WHERE id=?", (body.lot_id,)).fetchone()
        if not lot:
            raise HTTPException(404, "矿批不存在")
        mc = conn.execute(
            "SELECT * FROM moisture_cuts WHERE id=? AND lot_id=?", (body.moisture_cut_id, body.lot_id)
        ).fetchone()
        if not mc or mc["status"] != "locked":
            require_moisture_locked(conn, body.lot_id)
        cert = conn.execute("SELECT * FROM grade_certs WHERE id=?", (body.grade_cert_id,)).fetchone()
        if not cert or cert["cert_kind"] != "official" or cert["status"] != "active":
            require_official_grade(conn, body.lot_id)
        try:
            with ship_settle_mutex(conn, user["username"]):
                if conn.execute("SELECT id FROM settle_tonnes WHERE code=?", (body.code,)).fetchone():
                    raise HTTPException(409, "交割单号重复")
                dry = lot["gross_tonnes"] * (1 - mc["cut_pct"] / 100.0)
                payable_cu = dry * (cert["cu_grade"] / 100.0)
                cur = conn.execute(
                    "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
                    "status,posted_at,posted_by,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        body.code,
                        body.lot_id,
                        body.grade_cert_id,
                        body.moisture_cut_id,
                        dry,
                        payable_cu,
                        "posted",
                        time.time(),
                        user["username"],
                        body.note,
                    ),
                )
                sid = cur.lastrowid
                conn.execute("UPDATE ore_lots SET status='settling' WHERE id=?", (body.lot_id,))
                record_change(conn, "settle_tonnes", sid, "status", "", "posted", user["username"])
                audit(conn, user["username"], "settle.post", body.code, f"干吨 {dry:.2f}")
                conn.commit()
        except HTTPException:
            conn.commit()  # 提交互斥释放留痕，避免占位键残留
            raise
        return row_to_dict(conn.execute("SELECT * FROM settle_tonnes WHERE id=?", (sid,)).fetchone())