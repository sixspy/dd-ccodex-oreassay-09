"""红测指纹 oreassay-09 / feat_ship_settle_race（争用）。

夹具：双会话双请求抢占位键「吨账放行互斥」无锁双成。
口径：败阵会话留痕（lock_events + 拒放审计）不记成功；争用叙事与口径叙
拆开——本卷只验互斥占位，不并入时锁入队等其它叙事。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402
from app import app  # noqa: E402

FINGERPRINT = "oreassay-09/feat_ship_settle_race"
MUTEX_KEY = "吨账放行互斥"
DB_FILE = ROOT / "data" / "test_feat_ship_settle_race.db"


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
    stamp = f"{int(time.time())}-{suffix}"
    lot = client.post(
        "/api/lots",
        headers=h,
        json={"code": f"LOT-R-{stamp}", "mine_id": 1, "ore_kind": "铜精矿", "gross_tonnes": 1500},
    ).json()
    sample = client.post(
        "/api/samples",
        headers=h,
        json={"code": f"SMP-R-{stamp}", "lot_id": lot["id"], "weight_kg": 2.7},
    ).json()
    client.post(f"/api/samples/{sample['id']}/seal", headers=h)
    assay = client.post(
        "/api/assays",
        headers=h,
        json={"code": f"ASY-R-{stamp}", "sample_id": sample["id"], "bench_id": 1},
    ).json()
    client.post(
        f"/api/assays/{assay['id']}/complete", headers=h, json={"cu_pct": 22.0, "fe_pct": 14.0}
    )
    cert = client.post(
        "/api/grades/official",
        headers=h,
        json={"code": f"GC-R-{stamp}", "sample_id": sample["id"], "assay_run_id": assay["id"]},
    ).json()
    mc = client.post(
        "/api/moisture",
        headers=h,
        json={"code": f"MC-R-{stamp}", "lot_id": lot["id"], "cut_pct": 7.0},
    ).json()
    client.post(f"/api/moisture/{mc['id']}/lock", headers=h)
    return {"lot_id": lot["id"], "cert_id": cert["id"], "moisture_id": mc["id"]}


def _release_codes_for(conn, lot_id: int) -> set[str]:
    rows = conn.execute(
        "SELECT code FROM ship_releases WHERE lot_id=?", (lot_id,)
    ).fetchall()
    return {r["code"] for r in rows}


def test_mutex_key_is_named_in_policies():
    """占位键点名「吨账放行互斥」，实现侧必须用同一字面量。"""
    policies = (ROOT / "backend" / "policies.py").read_text(encoding="utf-8")
    assert MUTEX_KEY in policies
    ship = (ROOT / "backend" / "ship_svc.py").read_text(encoding="utf-8")
    settle = (ROOT / "backend" / "settle_svc.py").read_text(encoding="utf-8")
    assert MUTEX_KEY in ship and MUTEX_KEY in settle


def test_dual_release_requests_cannot_both_win(client):
    """双请求同时放行同一矿批：仅一单成功，败方零正式改且留痕。"""
    h1 = auth(client, "assayer", "assay123")
    h2 = auth(client, "admin", "admin123")
    chain = build_chain(client, h1, "双放")
    posted = client.post(
        "/api/settle/post",
        headers=h1,
        json={
            "code": f"ST-R-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "grade_cert_id": chain["cert_id"],
            "moisture_cut_id": chain["moisture_id"],
        },
    ).json()

    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def worker(name: str, headers: dict, code: str):
        barrier.wait()
        r = client.post(
            "/api/ship/release",
            headers=headers,
            json={
                "code": code,
                "lot_id": chain["lot_id"],
                "settle_id": posted["id"],
            },
        )
        results[name] = (r.status_code, r.json() if r.headers.get("content-type", "").startswith("application/json") else {})

    t1 = threading.Thread(target=worker, args=("a", h1, f"SH-R-A-{int(time.time()*1000)}"))
    t2 = threading.Thread(target=worker, args=("b", h2, f"SH-R-B-{int(time.time()*1000)}"))
    t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)

    statuses = sorted(v[0] for v in results.values())
    assert statuses == [200, 409], f"无锁双成或双败：{statuses}"

    with dbmod.connect() as conn:
        codes = _release_codes_for(conn, chain["lot_id"])
        assert len(codes) == 1, f"正式放行区被双写：{codes}"
        # 败方留痕：锁事件表能查到互斥占位与拒绝迹
        mutex_rows = conn.execute(
            "SELECT action, holder FROM lock_events WHERE resource_key=?", (MUTEX_KEY,)
        ).fetchall()
        assert mutex_rows, "争用未在 lock_events 留痕"
        holders = {r["holder"] for r in mutex_rows}
        assert {"assayer", "admin"} <= holders
        denied = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='ship.release.denied'"
        ).fetchone()["c"]
        assert denied >= 1, "败阵会话未留拒放痕"
        # 成功迹按本批放行单计数（同模块前序测试的成功迹不计入），恰好一条
        success = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs a "
            "JOIN ship_releases sr ON sr.code=a.target "
            "WHERE a.action='ship.release' AND sr.lot_id=?",
            (chain["lot_id"],),
        ).fetchone()["c"]
        assert success == 1, "成功放行迹必须恰好一条"


def race_ship_settle_post(client) -> tuple[int, int]:
    """点名脚本：过账与放行并发抢同一占位键。

    放行先到而吨未 post → 拒放；过账成功。返回 (放行状态码, 过账状态码)。
    """
    h = auth(client)
    chain = build_chain(client, h, "竞过账")
    barrier = threading.Barrier(2)
    out: dict[str, int] = {}

    def do_release():
        barrier.wait()
        # 放行携带一个尚不存在的 settle id：过账未完成前绝无 posted 吨
        r = client.post(
            "/api/ship/release",
            headers=h,
            json={
                "code": f"SH-RACE-{int(time.time()*1000)}",
                "lot_id": chain["lot_id"],
                "settle_id": 999_000 + chain["lot_id"],
            },
        )
        out["release"] = r.status_code

    def do_post():
        barrier.wait()
        r = client.post(
            "/api/settle/post",
            headers=h,
            json={
                "code": f"ST-RACE-{int(time.time()*1000)}",
                "lot_id": chain["lot_id"],
                "grade_cert_id": chain["cert_id"],
                "moisture_cut_id": chain["moisture_id"],
            },
        )
        out["post"] = r.status_code

    tr = threading.Thread(target=do_release)
    tp = threading.Thread(target=do_post)
    tr.start(); tp.start(); tr.join(timeout=30); tp.join(timeout=30)
    return out["release"], out["post"]


def test_race_ship_settle_post_no_release_before_post(client):
    release_code, post_code = race_ship_settle_post(client)
    assert post_code == 200
    assert release_code == 409, "吨未过账先放未被拦住"
    with dbmod.connect() as conn:
        # 竞态期间零正式放行
        assert conn.execute(
            "SELECT COUNT(*) c FROM ship_releases WHERE code LIKE 'SH-RACE-%'"
        ).fetchone()["c"] == 0
        # 争用与口径拆开：互斥键留痕独立存在
        assert conn.execute(
            "SELECT COUNT(*) c FROM lock_events WHERE resource_key=?", (MUTEX_KEY,)
        ).fetchone()["c"] >= 1


def test_losing_session_leaves_no_ship_release_rows(client):
    """败方零正式改：再跑一轮双放，放行表始终每批最多一条。"""
    h1 = auth(client)
    h2 = auth(client, "admin", "admin123")
    chain = build_chain(client, h1, "败方")
    posted = client.post(
        "/api/settle/post",
        headers=h1,
        json={
            "code": f"ST-R2-{int(time.time())}",
            "lot_id": chain["lot_id"],
            "grade_cert_id": chain["cert_id"],
            "moisture_cut_id": chain["moisture_id"],
        },
    ).json()
    barrier = threading.Barrier(2)
    box: list[int] = []
    lock = threading.Lock()

    def worker(headers, code):
        barrier.wait()
        r = client.post(
            "/api/ship/release",
            headers=headers,
            json={"code": code, "lot_id": chain["lot_id"], "settle_id": posted["id"]},
        )
        with lock:
            box.append(r.status_code)

    threads = [
        threading.Thread(target=worker, args=(h1, f"SH-R2-A-{int(time.time()*1000)}")),
        threading.Thread(target=worker, args=(h2, f"SH-R2-B-{int(time.time()*1000)}")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(box) == [200, 409]
    with dbmod.connect() as conn:
        assert len(_release_codes_for(conn, chain["lot_id"])) == 1
        lot = conn.execute("SELECT status FROM ore_lots WHERE id=?", (chain["lot_id"],)).fetchone()
        assert lot["status"] == "released"
