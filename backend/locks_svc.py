"""窑次写口争用锁。

kilnfire-02：封存改点互斥以跨事务持有的封存锁 SEAL_LOCK_KEY 为仲裁量。
封存流程在发封存请求前即 /api/locks/acquire 持锁，锁行持续存活于
lock_holders；封存窗口内任何他人改点请求读到持锁事实即判负，正式测温点
位禁写，争用只在 contention_traces 另册留痕（占位键「封存改点互斥」）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import auth, db

router = APIRouter(prefix="/api/locks", tags=["locks"])

# 争用另册占位键（按窑次分册，前缀统一便于归集）
FREEZE_MUTEX_KEY = "封存改点互斥"
# 封存持锁（跨事务互斥量）：封存窗口开启即持有，窗口内改点一律判负
SEAL_LOCK_KEY = "curve-seal"


class AcquireIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 120


@router.get("")
def list_locks(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        return {
            "holders": db.rows(conn, "SELECT * FROM lock_holders"),
            "traces": db.rows(conn, "SELECT * FROM contention_traces ORDER BY id DESC LIMIT 50"),
        }
    finally:
        conn.close()


@router.post("/acquire")
def acquire(body: AcquireIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        now = datetime.now(timezone.utc)
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (body.lock_key,))
        if holder and holder["holder"] != user["username"]:
            exp = holder.get("expires_at")
            if exp and datetime.fromisoformat(exp) > now:
                conn.execute(
                    "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
                    (body.lock_key, user["username"], "lost", now.isoformat()),
                )
                conn.commit()
                raise HTTPException(status_code=409, detail="锁被占用")
        gen = (holder["generation"] + 1) if holder else 1
        expires = (now + timedelta(seconds=body.ttl_seconds)).isoformat()
        conn.execute(
            """
            INSERT INTO lock_holders(lock_key, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
              generation=excluded.generation, expires_at=excluded.expires_at
            """,
            (body.lock_key, user["username"], gen, expires),
        )
        conn.execute(
            "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
            (body.lock_key, user["username"], "won", now.isoformat()),
        )
        conn.commit()
        return {"lock_key": body.lock_key, "holder": user["username"], "generation": gen, "expires_at": expires}
    finally:
        conn.close()


@router.post("/release")
def release(lock_key: str, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
        if not holder:
            return {"ok": True}
        if holder["holder"] != user["username"]:
            raise HTTPException(status_code=403, detail="非持锁人")
        conn.execute("DELETE FROM lock_holders WHERE lock_key=?", (lock_key,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def require_holder(conn, lock_key: str, username: str) -> dict:
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if not holder or holder["holder"] != username:
        raise HTTPException(status_code=409, detail="未持锁不得写正式")
    return holder


def record_contention(conn, lock_key: str, actor: str, result: str) -> None:
    """争用另册留痕（同连接，自动提交态立即落册），正式写口绝不因此落业务行。"""
    conn.execute(
        "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
        (lock_key, actor, result, datetime.now(timezone.utc).isoformat()),
    )


def freeze_mutex_key(firing_id: int) -> str:
    """每窑次一把封存改点互斥键（统一占位键前缀，争用册可按前缀归集）。"""
    return f"{FREEZE_MUTEX_KEY}#firing-{firing_id}"


class FreezeBlocked(Exception):
    """封存冻结信号：封存戳/封存旗标命中，主事务回滚后补 blocked 痕。"""

    def __init__(self, actor: str, firing_id: int):
        super().__init__("curve frozen")
        self.actor = actor
        self.lock_key = FREEZE_MUTEX_KEY  # 封存后改点：裸占位键
        self.firing_id = firing_id
        self.result = "blocked"


class MutexLost(Exception):
    """互斥负方信号：他人持封存锁期间改点，主事务回滚后补 lost 痕。"""

    def __init__(self, actor: str, firing_id: int):
        super().__init__("freeze mutex lost")
        self.actor = actor
        self.lock_key = freeze_mutex_key(firing_id)
        self.firing_id = firing_id
        self.result = "lost"


def assert_seal_lock_clear_for_writer(conn, firing_id: int, actor: str) -> None:
    """改点写口的互斥仲裁：他人持有封存锁期间，改点一律判负。

    在 IMMEDIATE 写事务内调用，读-判-写处于单写者串行序列，无 TOCTOU 窗口。
    锁由本人持有时（封存事务自身）放行；无锁表示封存窗口未开，正常采点。
    """
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (SEAL_LOCK_KEY,))
    if holder and holder["holder"] != actor:
        raise MutexLost(actor, firing_id)
