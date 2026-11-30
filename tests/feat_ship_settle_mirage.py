"""红测指纹 oreassay-09 / feat_ship_settle_mirage（假绿总览）。

夹具：总览把未过账吨绑放行假绿。
口径：乙路径语义——放行意图不得污染正式放行区；任何绑定未过账交割吨的
放行记录都必须显式标红（settle_posted=False），禁止在总览/台账上显示成
正式放行绿数。假绿分属不同服务（总览、发运、矿批、交割、扣湿），各服务
自带联查字段，不靠一处函数抹红。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402
from app import app  # noqa: E402

FINGERPRINT = "oreassay-09/feat_ship_settle_mirage"
FRONTEND = ROOT / "frontend"
DB_FILE = ROOT / "data" / "test_feat_ship_settle_mirage.db"


@pytest.fixture(scope="module")
def client():
    if DB_FILE.exists():
        DB_FILE.unlink()
    saved_path = dbmod.DB_PATH
    dbmod.DB_PATH = DB_FILE
    dbmod.init_db()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        dbmod.DB_PATH = saved_path


def auth(client, user="assayer", password="assay123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def seed_orphan_release(conn, *, settle_status: str = "draft") -> tuple[int, int]:
    """直接构造一条绑未过账交割吨的放行记录（历史脏数据/影子意图）。"""
    lot_id = 5  # LOT-CU-2405，open
    cur = conn.execute(
        "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
        "status,note) VALUES(?,?,?,?,?,?,?,?)",
        (
            f"ST-MIR-{int(time.time()*1000)}",
            lot_id,
            1,
            3,
            800.0,
            160.0,
            settle_status,
            "假绿构造吨",
        ),
    )
    settle_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO ship_releases(code,lot_id,settle_id,status,released_at,released_by,berth,note) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            f"SH-MIR-{int(time.time()*1000)}",
            lot_id,
            settle_id,
            "released",
            time.time(),
            "assayer",
            "假绿泊位",
            "未过账先放构造",
        ),
    )
    # 给 lot 5 补一条扣湿单，使扣湿联查口径可逐页核对
    conn.execute(
        "INSERT INTO moisture_cuts(code,lot_id,status,cut_pct,note) VALUES(?,?,?,?,?)",
        (f"MC-MIR-{int(time.time()*1000)}", lot_id, "draft", 7.7, "假绿构造扣湿"),
    )
    return settle_id, cur.lastrowid


def test_dashboard_splits_unposted_bound_releases_from_green_count(client):
    """总览服务：未过账吨绑的放行不得计入正式发运放行绿数。"""
    h = auth(client)
    with dbmod.connect() as conn:
        settle_id, ship_id = seed_orphan_release(conn)
        conn.commit()

    d = client.get("/api/dashboard", headers=h).json()
    with dbmod.connect() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM ship_releases").fetchone()["c"]
        legit = conn.execute(
            "SELECT COUNT(*) c FROM ship_releases sr JOIN settle_tonnes st ON st.id=sr.settle_id "
            "WHERE st.status='posted'"
        ).fetchone()["c"]
    assert total >= 1
    assert d["ship_released"] == legit
    assert d["ship_released"] < total
    assert d["ship_released_unposted"] == total - legit
    assert d["ship_released_unposted"] >= 1


def test_ship_listing_flags_unposted_binding_red(client):
    """发运服务：放行台账逐条带 settle_status/settle_posted 联查，假绿显形。"""
    h = auth(client)
    rows = client.get("/api/ship", headers=h).json()
    bad = [r for r in rows if r["code"].startswith("SH-MIR-")]
    assert bad, "构造的未过账绑放行未出现在发运台账"
    for r in bad:
        assert r["settle_status"] == "draft"
        assert r["settle_posted"] is False
    good = [r for r in rows if not r["code"].startswith("SH-MIR-")]
    for r in good:
        assert r["settle_posted"] is True
        assert r["settle_status"] == "posted"


def test_lot_and_settle_views_carry_consistent_posted_flags(client):
    """矿批服务/交割服务：同事务对账联查，两边口径一致不得混用。"""
    h = auth(client)
    lots = {r["id"]: r for r in client.get("/api/lots", headers=h).json()}
    lot5 = lots[5]
    assert lot5["settle_posted"] is False
    lot3 = lots[3]  # 种子 posted ST-FE-7001
    assert lot3["settle_posted"] is True

    settles = {r["id"]: r for r in client.get("/api/settle", headers=h).json()}
    bad = [s for s in settles.values() if s["code"].startswith("ST-MIR-")]
    assert bad
    for s in bad:
        assert s["status"] == "draft"
        assert s["bound_ship_count"] >= 1
        assert s["shippable"] is False
    posted = [s for s in settles.values() if s["status"] == "posted"]
    assert posted
    assert all(s["shippable"] is True for s in posted)


def test_moisture_service_reads_settle_state_for_its_lot(client):
    """扣湿服务：只读联查同批交割吨状态，不发绿不写放行。"""
    h = auth(client)
    rows = client.get("/api/moisture", headers=h, params={"lot_id": 5}).json()
    assert rows  # lot 5 关联扣湿单 MC-CU-01（id=3, draft）
    for r in rows:
        assert "lot_settle_posted" in r
        assert r["lot_settle_posted"] is False


def test_frontend_colors_unposted_binding_red_not_green():
    """前端五页逐页核对：假绿不得在页面上闪成放行绿灯。"""
    ship_js = (FRONTEND / "js" / "views" / "ship_view.js").read_text(encoding="utf-8")
    lots_js = (FRONTEND / "js" / "views" / "lots_view.js").read_text(encoding="utf-8")
    dashboard_js = (FRONTEND / "js" / "views" / "dashboard_view.js").read_text(encoding="utf-8")
    settle_js = (FRONTEND / "js" / "views" / "settle_view.js").read_text(encoding="utf-8")
    moisture_js = (FRONTEND / "js" / "views" / "moisture_view.js").read_text(encoding="utf-8")

    # 发运页：row-ok 必须同时满足 settle_posted，禁止只看 row.status==='released' 就亮绿
    assert "settle_posted" in ship_js
    assert re.search(r"rowClass\s*\([^)]*\)\s*\{[^}]*settle_posted", ship_js, re.S), (
        "发运页未按交割吨过账位决定绿/红"
    )
    # 未过账必须先于一切状态判断显式标红（守卫语句排在 row-ok 链之前）
    guard_pos = ship_js.index("settle_posted === false")
    ok_pos = ship_js.index('return "row-ok"')
    assert guard_pos < ok_pos, "未过账标红守卫未置于绿灯链之前，发运页仍可能闪灯"
    # 不得存在脱离过账位、仅凭 released 就 return row-ok 的独立分支
    standalone_green = re.search(
        r"if\s*\(\s*[a-zA-Z_.]+\s*===\s*['\"]released['\"]\s*\)\s*return\s*['\"]row-ok", ship_js
    )
    assert not standalone_green, "发运页仍存在只认 released 的独立绿灯分支（闪灯）"

    # 矿批页：released 绿须以 settle_posted 为前提
    assert "settle_posted" in lots_js

    # 总览页：未过账绑放行须单列红数，不得并入「发运放行」绿卡
    assert "ship_released_unposted" in dashboard_js

    # 交割吨页：shippable 决定可否绿，draft 不得绿
    assert "shippable" in settle_js

    # 扣湿页：只读呈现过账位，不出现放行绿灯逻辑
    assert "lot_settle_posted" in moisture_js
    assert "row-ok" not in moisture_js or "lot_settle_posted" in moisture_js
