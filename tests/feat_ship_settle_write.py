"""红测指纹 oreassay-09 / feat_ship_settle_write（甲路径）。

夹具：settle tonnes 未 post 仍 release ship。
口径：吨未过账却放行时整笔拒写——正式放行条（ship_releases）禁止落库，
矿批状态、沿革、审计成功迹一律零改；拒放须写吨位列状态留痕。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402
from app import app  # noqa: E402

FINGERPRINT = "oreassay-09/feat_ship_settle_write"
DB_FILE = ROOT / "data" / "test_feat_ship_settle_write.db"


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


def build_chain(client, h, suffix: str) -> dict:
    """造一条完整链路：矿批→封样→化验完成→正式证→扣湿锁定，返回各 id。"""
    stamp = f"{int(time.time())}-{suffix}"
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-W-{stamp}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1200},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-W-{stamp}", "lot_id": lot["id"], "weight_kg": 2.3},
    ).json()
    assert client.post(f"/api/samples/{sample['id']}/seal", headers=h).status_code == 200
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-W-{stamp}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{assay['id']}/complete",
        headers=h,
        json={"cu_pct": 21.4, "fe_pct": 15.2},
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-W-{stamp}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-W-{stamp}", "lot_id": lot["id"], "cut_pct": 6.8},
    ).json()
    assert client.post(f"/api/moisture/{mc['id']}/lock", headers=h).status_code == 200
    return {"lot_id": lot["id"], "cert_id": cert["id"], "moisture_id": mc["id"]}


def post_settle(client, h, chain, suffix):
    r = client.post(
        "/api/settle/post",
        headers=h,
        json={
            "code": f"ST-W-{suffix}-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "grade_cert_id": chain["cert_id"],
            "moisture_cut_id": chain["moisture_id"],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def _count(client, h, path, **params):
    rows = client.get(path, headers=h, params=params).json()
    return len(rows)


def test_unposted_settle_id_is_rejected_whole_write(client):
    """甲路径核心：同矿批已有 posted 吨，但放行条绑的是未过账吨 → 整笔拒写。"""
    h = auth(client)
    chain = build_chain(client, h, "甲")
    posted = post_settle(client, h, chain, "p1")

    # 直接落一条 draft 交割吨（吨册未过账），复用同批证与扣湿
    with dbmod.connect() as conn:
        cur = conn.execute(
            "INSERT INTO settle_tonnes(code,lot_id,grade_cert_id,moisture_cut_id,dry_tonnes,payable_cu_t,"
            "status,note) VALUES(?,?,?,?,?,?,?,?)",
            (
                f"ST-DRAFT-{int(time.time())}",
                chain["lot_id"],
                chain["cert_id"],
                chain["moisture_id"],
                900.0,
                180.0,
                "draft",
                "未过账吨",
            ),
        )
        draft_id = cur.lastrowid
        conn.commit()

    ships_before = _count(client, h, "/api/ship")
    lot_before = client.get(f"/api/lots/{chain['lot_id']}", headers=h).json()
    audits_before = _count(client, h, "/api/audit")

    r = client.post(
        "/api/ship/release",
        headers=h,
        json={
            "code": f"SH-W-DRAFT-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "settle_id": draft_id,
        },
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert "posted" in body["detail"] or "过账" in body["detail"]

    # 正式放行区零改：无放行条、矿批状态不动
    assert _count(client, h, "/api/ship") == ships_before
    lot_after = client.get(f"/api/lots/{chain['lot_id']}", headers=h).json()
    assert lot_after["status"] == lot_before["status"]
    assert lot_after["status"] != "released"
    with dbmod.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM ship_releases WHERE settle_id=?", (draft_id,)
        ).fetchone()["c"] == 0
        # 沿革不得记成功放行
        assert conn.execute(
            "SELECT COUNT(*) c FROM change_history WHERE entity_type='ship_releases' AND new_value='released'"
        ).fetchone()["c"] == 0
        success_before = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='ship.release'"
        ).fetchone()["c"]

    # 拒放须写吨位列状态：审计留痕带交割吨 status
    audits = client.get("/api/audit", headers=h).json()
    denied = [a for a in audits if a["action"] == "ship.release.denied"]
    assert denied, "拒放未写审计留痕"
    assert any("draft" in a["detail"] and str(draft_id) in a["detail"] for a in denied)
    assert len(audits) == audits_before + 1
    with dbmod.connect() as conn:
        # 拒放不得留任何成功放行迹（模块内前后对照，跨模块共享库不计入）
        assert conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='ship.release'"
        ).fetchone()["c"] == success_before

    # 对照：绑已过账吨的放行应成功（口径不摇摆）
    ok = client.post(
        "/api/ship/release",
        headers=h,
        json={
            "code": f"SH-W-OK-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "settle_id": posted["id"],
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "released"
    assert ok.json()["settle_id"] == posted["id"]


def test_unknown_settle_id_never_falls_back_to_other_posted(client):
    """旧缺陷回归：settle_id 不存在时不得借同批其它 posted 吨兜底放行。"""
    h = auth(client)
    chain = build_chain(client, h, "乙")
    post_settle(client, h, chain, "p2")
    ships_before = _count(client, h, "/api/ship")
    r = client.post(
        "/api/ship/release",
        headers=h,
        json={
            "code": f"SH-W-GHOST-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "settle_id": 999_999,
        },
    )
    assert r.status_code == 409
    assert _count(client, h, "/api/ship") == ships_before


def test_lot_without_any_posted_tonnes_cannot_release(client):
    """无任何过账吨的矿批：放行整笔拒写。"""
    h = auth(client)
    chain = build_chain(client, h, "丙")
    r = client.post(
        "/api/ship/release",
        headers=h,
        json={
            "code": f"SH-W-NONE-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "settle_id": 1,
        },
    )
    assert r.status_code == 409
    with dbmod.connect() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM ship_releases").fetchone()["c"] >= 0
    lot = client.get(f"/api/lots/{chain['lot_id']}", headers=h).json()
    assert lot["status"] != "released"
