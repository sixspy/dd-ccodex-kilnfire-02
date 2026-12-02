"""测温曲线采集与封存。

kilnfire-02 甲路径（本轮锁死，禁混搭乙路径）：
封存态核验与测温点更新放进同一 IMMEDIATE 事务，失败整笔回滚，
正式测温点册 curve_points 无脏增/脏改行；DB 冻结触发器为兜底闸；
争用只在另册 contention_traces（占位键「封存改点互斥」）留痕。
外置测温仪空桩仅作旁证，永不顶替封存戳。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import auth, db
from backend import locks_svc, stubs_thermo
from backend import rules

router = APIRouter(prefix="/api/curves", tags=["curves"])

_FROZEN_DETAIL = "曲线已封存，正式测温点冻结禁改"
_MUTEX_DETAIL = "封存改点互斥：封存窗口内禁止改点"


class PointIn(BaseModel):
    minute_offset: int = Field(ge=0, le=72 * 60)
    temp_c: float = Field(gt=0, lt=1600)
    use_stub: bool = False


class SealIn(BaseModel):
    lock_key: str = "curve-seal"


class ShadowEditIn(BaseModel):
    minute_offset: int
    temp_c: float


def assert_not_frozen(conn, firing: dict, actor: str) -> None:
    """封存冻结闸（同事务）：封存戳/封存旗标任一命中即抛冻结信号。

    权威来源是封存戳 curve_seals 与 firings.sealed 联读，
    外置测温仪空桩不参与本判定（仅旁证）。
    """
    seal = db.one(conn, "SELECT id FROM curve_seals WHERE firing_id=?", (firing["id"],))
    if firing["sealed"] or seal is not None:
        raise locks_svc.FreezeBlocked(actor, firing["id"])


def curve_export(conn, firing_id: int) -> dict:
    """封存代次 × 测温点版本联查导出，带窑次戳；冻结旗标由封存事实直给。"""
    firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    points = db.rows(
        conn,
        "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
        (firing_id,),
    )
    seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))
    shadows = db.rows(
        conn,
        "SELECT * FROM shadow_curve_edits WHERE firing_id=? ORDER BY id DESC",
        (firing_id,),
    )
    point_version = int(firing["point_version"] or 0) if firing else 0
    if seal is not None:
        # 封存代次与点版本分册对读：封存行快照版本随袋导出
        seal = dict(seal)
        seal.setdefault("seal_generation", 1)
        seal["point_version"] = int(seal.get("point_version") or 0)
        seal["run_stamp"] = seal.get("run_stamp") or (firing and firing.get("run_stamp"))
    edit_frozen = bool(firing and (firing["sealed"] or seal is not None))
    return {
        "firing": firing,
        "points": points,
        "seal": seal,
        "shadow_edits": shadows,
        "point_version": point_version,
        "edit_frozen": edit_frozen,
    }


@router.get("/{firing_id}")
def get_curve(firing_id: int, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        if not db.one(conn, "SELECT id FROM firings WHERE id=?", (firing_id,)):
            raise HTTPException(status_code=404, detail="窑次不存在")
        return curve_export(conn, firing_id)
    finally:
        conn.close()


@router.post("/{firing_id}/points")
def add_point(firing_id: int, body: PointIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        # 甲路径：先抢 IMMEDIATE 写事务，仲裁与核验全在同事务，杜绝 TOCTOU 双成
        conn.execute("BEGIN IMMEDIATE")
        try:
            firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
            if not firing:
                raise HTTPException(status_code=404, detail="窑次不存在")
            # 闸① 争用仲裁：他人持封存锁（封存窗口）→ 判负留痕，正式点禁写
            locks_svc.assert_seal_lock_clear_for_writer(conn, firing_id, user["username"])
            # 闸② 服务层封存核验（与落库同事务）
            assert_not_frozen(conn, firing, user["username"])

            temp = body.temp_c
            source = "manual"
            if body.use_stub:
                # 外置测温仪空桩只决定取数来源，不参与封存/解封判定
                if not stubs_thermo.is_connected(conn):
                    raise HTTPException(status_code=409, detail="测温仪空桩未接通，禁止用缓存顶替")
                thermo = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
                if thermo and thermo["last_temp_c"] is not None:
                    temp = float(thermo["last_temp_c"])
                    source = "thermo_stub"
            try:
                conn.execute(
                    """
                    INSERT INTO curve_points(firing_id, minute_offset, temp_c, source)
                    VALUES (?,?,?,?)
                    ON CONFLICT(firing_id, minute_offset) DO UPDATE
                      SET temp_c=excluded.temp_c, source=excluded.source
                    """,
                    (firing_id, body.minute_offset, temp, source),
                )
            except sqlite3.IntegrityError as exc:
                # 闸③ DB 冻结触发器兜底（绕服务层直写同样 ABORT）
                if "curve-frozen" in str(exc):
                    raise locks_svc.FreezeBlocked(user["username"], firing_id) from exc
                raise
            db.audit(
                conn,
                user["username"],
                "curve.point",
                f"firing:{firing_id}",
                {"minute": body.minute_offset, "temp": temp, "source": source},
            )
            conn.commit()
        except locks_svc.MutexLost as lost:
            conn.rollback()
            # 回滚后连接回自动提交态，同连接补痕无写锁竞争；正式点册零脏行
            locks_svc.record_contention(conn, lost.lock_key, lost.actor, lost.result)
            conn.commit()
            raise HTTPException(status_code=409, detail=_MUTEX_DETAIL) from lost
        except locks_svc.FreezeBlocked as blocked:
            conn.rollback()
            locks_svc.record_contention(conn, blocked.lock_key, blocked.actor, blocked.result)
            conn.commit()
            raise HTTPException(status_code=409, detail=_FROZEN_DETAIL) from blocked
        except Exception:
            conn.rollback()
            raise
        return {"ok": True, "temp_c": temp, "source": source}
    finally:
        conn.close()


@router.post("/{firing_id}/seal")
def seal_curve(firing_id: int, body: SealIn, user=Depends(auth.current_user)):
    """甲路径：持封存锁 + IMMEDIATE 同事务写封存戳、钉 sealed、快照点版本。"""
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
            if not firing:
                raise HTTPException(status_code=404, detail="窑次不存在")
            if firing["sealed"]:
                raise HTTPException(status_code=409, detail="已封存")
            # 持锁人即封存窗口仲裁者；未持锁不得封存
            locks_svc.require_holder(conn, body.lock_key, user["username"])
            points = db.rows(
                conn,
                "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
                (firing_id,),
            )
            try:
                rules.assert_enough_points(points, 3)
                rules.assert_points_monotonic_time(points)
            except rules.RuleError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            peak = max(p["temp_c"] for p in points)
            blob = json.dumps([(p["minute_offset"], p["temp_c"]) for p in points], ensure_ascii=False)
            token = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
            now = datetime.now(timezone.utc).isoformat()
            run_stamp = firing.get("run_stamp") or firing["run_no"]
            point_version = int(firing["point_version"] or 0)
            prev_gen = db.one(
                conn,
                "SELECT COALESCE(MAX(seal_generation),0) AS g FROM curve_seals WHERE firing_id=?",
                (firing_id,),
            )
            generation = int(prev_gen["g"] or 0) + 1
            conn.execute(
                """
                INSERT INTO curve_seals(firing_id, seal_token, seal_generation, point_version, run_stamp,
                  point_count, peak_c, sealed_by, sealed_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (firing_id, token, generation, point_version, run_stamp,
                 len(points), peak, user["username"], now),
            )
            conn.execute(
                "UPDATE firings SET sealed=1, sealed_at=?, state='sealed', run_stamp=COALESCE(run_stamp, ?) WHERE id=?",
                (now, run_stamp, firing_id),
            )
            db.audit(
                conn,
                user["username"],
                "curve.seal",
                f"firing:{firing_id}",
                {"token": token, "peak": peak, "seal_generation": generation,
                 "point_version": point_version, "run_stamp": run_stamp},
            )
            # 封存落定即释放封存锁：窗口关闭，此后冻结由封存旗标+DB 触发器永久接管
            conn.execute(
                "DELETE FROM lock_holders WHERE lock_key=?",
                (body.lock_key,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))
    finally:
        conn.close()


@router.post("/{firing_id}/shadow-edit")
def shadow_edit(firing_id: int, body: ShadowEditIn, user=Depends(auth.current_user)):
    """乙路径留口：封存后改点只进影子表，正式曲线不动（本轮不启用升正，禁止混搭）。"""
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if not firing["sealed"]:
            raise HTTPException(status_code=400, detail="未封存请走正式加点")
        payload = body.model_dump()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO shadow_curve_edits(firing_id, payload, created_at, status) VALUES (?,?,?,?)",
            (firing_id, json.dumps(payload, ensure_ascii=False), now, "pending"),
        )
        db.audit(conn, user["username"], "curve.shadow", f"firing:{firing_id}", payload)
        conn.commit()
        return {"shadow_id": cur.lastrowid, "status": "pending"}
    finally:
        conn.close()
