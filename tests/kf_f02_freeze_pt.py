"""kilnfire-02 · 甲路径红测一：已封存曲线仍改峰值（正式测温点册落库正确性）。

夹具名即事故名：已封存曲线仍改峰值。
盯点：封存后任何改点意图都不得让正式测温点册 curve_points 出现脏增/脏改行，
封存峰温 peak_c 与封存戳 token 必须原样不动；失败必须整事务回滚。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f02_freeze.db"
    monkeypatch.setenv("KILNFIRE_DB", str(dbfile))

    from backend import auth, db
    from app import create_app, seed_if_empty

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()

    application = create_app()
    with TestClient(application) as c:
        yield c


def _h(client, username="chief"):
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_sealed_firing(client, h, run_no="F-F02-FREEZE", peak=1250.0):
    """开立窑次→采三点→持锁封存，返回 (fid, 封存戳)。"""
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 800})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 40})
    body = {
        "kiln_id": 1,
        "cart_id": 3,
        "glaze_batch_id": 1,
        "run_no": run_no,
        "target_peak_c": 1250,
    }
    fid = client.post("/api/firings", headers=h, json=body).json()["id"]
    for minute, temp in [(0, 30), (60, 500), (180, peak)]:
        r = client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
        assert r.status_code == 200
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    seal = client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})
    assert seal.status_code == 200, seal.text
    return fid, seal.json()


def test_fixture_sealed_curve_peak_still_editable_is_blocked(client):
    """夹具「已封存曲线仍改峰值」：事故复现——封存后改峰值必须 409 且正式册零脏行。"""
    h = _h(client)
    fid, seal = _make_sealed_firing(client, h)

    before = client.get(f"/api/curves/{fid}", headers=h).json()
    before_rows = [(p["minute_offset"], p["temp_c"], p["source"]) for p in before["points"]]

    # 事故动作：把峰值点 180min 由 1250 改成 999（UPSERT 撞同分钟即改峰值）
    attacked = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 180, "temp_c": 999},
    )
    assert attacked.status_code == 409, attacked.text

    after = client.get(f"/api/curves/{fid}", headers=h).json()
    after_rows = [(p["minute_offset"], p["temp_c"], p["source"]) for p in after["points"]]

    # 正式测温点册：行数不增、内容不改（无脏增行、无脏改行）
    assert after_rows == before_rows
    peak_row = next(p for p in after["points"] if p["minute_offset"] == 180)
    assert peak_row["temp_c"] == 1250

    # 封存戳与峰温钉死
    assert after["seal"]["seal_token"] == seal["seal_token"]
    assert after["seal"]["peak_c"] == 1250
    assert after["seal"]["point_count"] == len(before_rows)


def test_sealed_curve_rejects_new_point_without_dirty_row(client):
    """封存后新增分钟点同样拒绝，且 curve_points 不留任何痕迹（事务回滚口径）。"""
    h = _h(client)
    fid, _ = _make_sealed_firing(client, h, run_no="F-F02-FREEZE-2")
    before_n = len(client.get(f"/api/curves/{fid}", headers=h).json()["points"])

    r = client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 999, "temp_c": 700},
    )
    assert r.status_code == 409

    after_n = len(client.get(f"/api/curves/{fid}", headers=h).json()["points"])
    assert after_n == before_n


def test_seeded_sealed_firing_is_frozen_at_db_layer(client):
    """种子里的已封存样例窑次（id=1）在 DB 层同样冻住——不依赖应用层先查后写。"""
    import os
    from backend import db

    h = _h(client)
    r = client.post(
        "/api/curves/1/points",
        headers=h,
        json={"minute_offset": 360, "temp_c": 1.0},
    )
    assert r.status_code == 409

    # 直连库强写，模拟绕过服务层的落库：触发器必须兜住
    conn = db.connect()
    try:
        with pytest.raises(Exception):
            conn.execute(
                "INSERT INTO curve_points(firing_id, minute_offset, temp_c, source) VALUES (1,360,1.0,'manual')"
                + " ON CONFLICT(firing_id, minute_offset) DO UPDATE SET temp_c=excluded.temp_c",
            )
            conn.commit()
    finally:
        conn.close()

    curve = client.get("/api/curves/1", headers=h).json()
    peak = max(p["temp_c"] for p in curve["points"])
    assert peak == curve["seal"]["peak_c"] == 1260
    assert os.environ["KILNFIRE_DB"]  # 夹具库隔离哨兵
