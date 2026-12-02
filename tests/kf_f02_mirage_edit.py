"""kilnfire-02 · 红测二：测温曲线页把已封存映成可编辑（假绿）。

盯点：禁止只改曲线页提示字。封存态必须由后端事实驱动页面只读，
接口给出显式 edit_frozen 冻结旗标与封存代次×测温点版本联查字段；
曲线页源码中封存后写点入口必须禁用，而不是靠点击后弹错制造“看起来能改”。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
CURVE_VIEW = ROOT / "frontend" / "js" / "views" / "curve_seal.js"
BOARD_VIEW = ROOT / "frontend" / "js" / "views" / "firing_board.js"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f02_mirage.db"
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


def test_sealed_curve_payload_carries_explicit_freeze_flag(client):
    """后端不得让前端猜封存态：曲线接口须直给 edit_frozen 与版本联查字段。"""
    h = _h(client)

    sealed = client.get("/api/curves/1", headers=h).json()
    assert sealed["firing"]["sealed"] == 1
    assert sealed["edit_frozen"] is True
    # 封存代次与测温点版本必须联查导出，且带窑次戳
    assert sealed["seal"]["seal_generation"] >= 1
    assert sealed["point_version"] >= 1
    assert sealed["seal"]["point_version"] == sealed["point_version"]
    assert sealed["firing"]["run_no"]  # 窑次戳（窑次号）必须随袋可追

    draft = client.get("/api/curves/2", headers=h).json()
    assert draft["edit_frozen"] is False
    assert draft["seal"] is None


def test_sealed_firing_board_reflects_freeze_not_editable_green(client):
    """窑次看板对已封窑次必须显冻结口径，不能继续映成可操作绿。"""
    h = _h(client)
    items = client.get("/api/firings", headers=h).json()["items"]
    sealed_row = next(it for it in items if it["id"] == 1)
    draft_row = next(it for it in items if it["id"] == 2)
    assert sealed_row["sealed"] == 1
    assert sealed_row["edit_frozen"] is True
    assert draft_row["edit_frozen"] is False


def test_curve_page_disables_point_write_when_sealed():
    """曲线页：封存后写点按钮必须禁用（抹绿），且绑定后端 edit_frozen 而非提示字。"""
    src = CURVE_VIEW.read_text(encoding="utf-8")
    # 写点按钮须受 edit_frozen 禁用约束
    assert "edit_frozen" in src, "曲线页未消费后端冻结旗标"
    assert ":disabled" in src, "写点入口未做禁用，封存后仍是可编辑假绿"
    # 封存横幅必须出现（只读宣告，不是报错提示）
    assert "已封存" in src and "只读" in src


def test_freeze_driven_by_seal_stamp_not_thermo_stub(client):
    """外置测温仪空桩仅旁证：断开空桩不得解封已封存曲线，接通也不得授权改点。"""
    h = _h(client)
    # 断开测温仪空桩
    client.post("/api/stubs/thermo", headers=h, json={"connected": False, "last_temp_c": None})
    payload = client.get("/api/curves/1", headers=h).json()
    assert payload["edit_frozen"] is True  # 封存戳仍是唯一权威
    r = client.post(
        "/api/curves/1/points",
        headers=h,
        json={"minute_offset": 360, "temp_c": 1188, "use_stub": True},
    )
    assert r.status_code == 409

    # 重新接通也不解锁
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 900})
    payload2 = client.get("/api/curves/1", headers=h).json()
    assert payload2["edit_frozen"] is True
