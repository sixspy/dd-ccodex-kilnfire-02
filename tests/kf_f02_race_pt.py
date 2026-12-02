"""kilnfire-02 · 红测三：封存与改点争用「封存改点互斥」无锁双成。

仲裁量 = 跨事务持有的封存锁 curve-seal（封存流程发请求前即持有，锁行持续存活）。
两路为不同操作者：窑长 chief 持封存锁发封存，司炉 firer 并发改正式点。
断言：禁止无锁双成——封存成功时改点必 409；负方留争用痕（contention_traces），
正式测温点位禁写；封存完成后并发改点同样全数被拒。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

MUTEX_KEY = "封存改点互斥"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f02_race.db"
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


def _firing_with_points(client, h, run_no):
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 800})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 40})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": run_no,
            "target_peak_c": 1250,
        },
    ).json()["id"]
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    return fid


def _concurrent(client, fid):
    """chief 持封存锁发封存 vs firer 同闸起跑改点，返回两路 (status, text)。"""
    chief = _h(client, "chief")
    firer = _h(client, "firer")
    # 封存窗口开启：窑长在发封存请求前即持有跨事务封存锁
    client.post("/api/locks/acquire", headers=chief, json={"lock_key": "curve-seal", "ttl_seconds": 120})

    barrier = threading.Barrier(2)
    results = {}

    def do_seal():
        barrier.wait()
        r = client.post(f"/api/curves/{fid}/seal", headers=chief, json={"lock_key": "curve-seal"})
        results["seal"] = (r.status_code, r.text)

    def do_point():
        barrier.wait()
        r = client.post(
            f"/api/curves/{fid}/points",
            headers=firer,
            json={"minute_offset": 240, "temp_c": 1313},
        )
        results["point"] = (r.status_code, r.text)

    t1 = threading.Thread(target=do_seal)
    t2 = threading.Thread(target=do_point)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)
    return results["seal"], results["point"]


def test_seal_vs_point_race_never_both_win(client):
    chief = _h(client, "chief")
    fid = _firing_with_points(client, chief, "F-F02-RACE-1")

    seal_r, point_r = _concurrent(client, fid)
    seal_ok = seal_r[0] == 200
    point_ok = point_r[0] == 200

    # 无锁双成即事故红
    assert not (seal_ok and point_ok), f"双成！seal={seal_r} point={point_r}"
    assert seal_ok, f"窑长持锁封存必须成功：{seal_r}"
    assert point_r[0] == 409, f"司炉改点必须判负：{point_r}"

    curve = client.get(f"/api/curves/{fid}", headers=chief).json()
    assert curve["firing"]["sealed"] == 1
    # 正式测温点册：争用负方的点绝未落库
    assert all(p["minute_offset"] != 240 for p in curve["points"])
    assert curve["seal"]["peak_c"] == 1250


def test_mutex_key_records_contention_trace(client):
    """争用另册：占位键「封存改点互斥」必须落痕，正式测温点位禁写。"""
    from backend import db

    chief = _h(client, "chief")
    fid = _firing_with_points(client, chief, "F-F02-RACE-2")
    _concurrent(client, fid)

    conn = db.connect()
    try:
        # 封存窗口/已封存两种时序：lost（互斥负方）或 blocked（封存冻结）皆合法，
        # 统一按占位键前缀归集（裸键与 #firing-N 分册键都属「封存改点互斥」）
        traces = db.rows(
            conn,
            "SELECT * FROM contention_traces WHERE lock_key=? OR lock_key LIKE ?",
            (MUTEX_KEY, MUTEX_KEY + "#%"),
        )
    finally:
        conn.close()
    assert traces, "争用未在另册留痕（占位键「封存改点互斥」缺失）"
    assert any(t["result"] in {"lost", "blocked"} for t in traces), traces

    # 锁页接口可见该键
    locks = client.get("/api/locks", headers=chief).json()
    keys = {t["lock_key"] for t in locks["traces"]}
    assert any(k == MUTEX_KEY or k.startswith(MUTEX_KEY) for k in keys)


def test_blocked_trace_uses_bare_placeholder_key_after_seal(client):
    """封存后改点：blocked 痕落在裸占位键「封存改点互斥」下，正式点禁写。"""
    from backend import db

    chief = _h(client, "chief")
    fid = _firing_with_points(client, chief, "F-F02-RACE-BLK")
    client.post("/api/locks/acquire", headers=chief, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    assert client.post(
        f"/api/curves/{fid}/seal", headers=chief, json={"lock_key": "curve-seal"}
    ).status_code == 200
    firer = _h(client, "firer")
    r = client.post(
        f"/api/curves/{fid}/points",
        headers=firer,
        json={"minute_offset": 400, "temp_c": 888},
    )
    assert r.status_code == 409
    conn = db.connect()
    try:
        blocked = db.rows(
            conn,
            "SELECT * FROM contention_traces WHERE lock_key=? AND result='blocked'",
            (MUTEX_KEY,),
        )
    finally:
        conn.close()
    assert blocked, "封存后改点未在裸占位键留 blocked 痕"


def test_parallel_point_edits_after_seal_all_rejected(client):
    """封存完成后并发改点：多请求全部 409，无一脏写。"""
    chief = _h(client, "chief")
    fid = _firing_with_points(client, chief, "F-F02-RACE-3")
    client.post("/api/locks/acquire", headers=chief, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    assert client.post(
        f"/api/curves/{fid}/seal", headers=chief, json={"lock_key": "curve-seal"}
    ).status_code == 200

    firer = _h(client, "firer")
    barrier = threading.Barrier(4)
    outcomes = []
    lock = threading.Lock()

    def worker(i):
        barrier.wait()
        r = client.post(
            f"/api/curves/{fid}/points",
            headers=firer,
            json={"minute_offset": 300 + i, "temp_c": 1000 + i},
        )
        with lock:
            outcomes.append(r.status_code)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=20)

    assert outcomes and all(code == 409 for code in outcomes), outcomes
    curve = client.get(f"/api/curves/{fid}", headers=chief).json()
    assert len(curve["points"]) == 3
    assert max(p["temp_c"] for p in curve["points"]) == 1250
