#!/usr/bin/env python3
"""race_kf_f02_freeze · kilnfire-02 并发双请求脚本。

同一窑次上并发发起「封存曲线」与「改测温点」两个请求，重复 N 轮，
断言每一轮都不出现无锁双成（两路同时 2xx），并打印争用另册痕迹。

用法（服务先起在 12640）：
    .venv/bin/python scripts/race_kf_f02_freeze.py
或指向其它基址：
    BASE_URL=http://127.0.0.1:12640 ROUNDS=12 .venv/bin/python scripts/race_kf_f02_freeze.py

退出码 0 = 全程无双成；1 = 抓到双成事故。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:12640")
ROUNDS = int(os.environ.get("ROUNDS", "12"))
MUTEX_PREFIX = "封存改点互斥"
# 每次脚本运行独立命名空间，避免复用库时 run_no 唯一约束相撞
RUN_TAG = os.environ.get("RUN_TAG") or uuid.uuid4().hex[:8]


def _req(method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = {"detail": exc.reason}
        return exc.code, payload


def login(username: str = "chief") -> str:
    status, payload = _req("POST", "/api/login", "",
                           {"username": username, "password": "kiln-demo"})
    if status != 200:
        raise RuntimeError(f"登录失败 {status} {payload}")
    return payload["token"]


def prepare_firing(token: str, run_no: str) -> int:
    _req("POST", "/api/stubs/thermo", token, {"connected": True, "last_temp_c": 800})
    _req("POST", "/api/stubs/humidity", token, {"connected": True, "rh_pct": 40})
    _, payload = _req(
        "POST",
        "/api/firings",
        token,
        {"kiln_id": 1, "cart_id": 3, "glaze_batch_id": 1, "run_no": run_no, "target_peak_c": 1250},
    )
    fid = payload["id"]
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        _req("POST", f"/api/curves/{fid}/points", token,
             {"minute_offset": minute, "temp_c": temp})
    return fid


def main() -> int:
    chief = login("chief")
    firer = login("firer")
    double_wins = 0
    rounds_log: list[dict] = []

    for i in range(ROUNDS):
        fid = prepare_firing(chief, f"F-RACE-F02-{RUN_TAG}-{i:03d}")
        # 封存窗口开启：窑长在发封存请求前即持有跨事务封存锁
        _req("POST", "/api/locks/acquire", chief,
             {"lock_key": "curve-seal", "ttl_seconds": 120})
        barrier = threading.Barrier(2)
        out: dict[str, tuple[int, dict]] = {}

        def seal() -> None:
            barrier.wait()
            out["seal"] = _req("POST", f"/api/curves/{fid}/seal", chief,
                               {"lock_key": "curve-seal"})

        def point() -> None:
            barrier.wait()
            out["point"] = _req("POST", f"/api/curves/{fid}/points", firer,
                                {"minute_offset": 240 + i, "temp_c": 1313})

        t1 = threading.Thread(target=seal)
        t2 = threading.Thread(target=point)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        seal_code, point_code = out["seal"][0], out["point"][0]
        both = seal_code == 200 and point_code == 200
        double_wins += 1 if both else 0
        rounds_log.append({
            "round": i,
            "firing_id": fid,
            "seal_status": seal_code,
            "point_status": point_code,
            "double_win": both,
        })
        print(f"[round {i:02d}] seal={seal_code} point={point_code} "
              f"{'!!双成!!' if both else 'ok(互斥仲裁)'}")

    _, locks = _req("GET", "/api/locks", chief)
    freeze_traces = [t for t in locks.get("traces", []) if t["lock_key"].startswith(MUTEX_PREFIX)]
    summary = {
        "base_url": BASE_URL,
        "rounds": ROUNDS,
        "double_wins": double_wins,
        "freeze_mutex_traces": len(freeze_traces),
        "trace_sample": freeze_traces[:5],
        "rounds_log": rounds_log,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if double_wins:
        print("RESULT: FAIL — 抓到封存/改点无锁双成", file=sys.stderr)
        return 1
    print("RESULT: PASS — 全程无双成，封存后禁改测温点成立")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
