# -*- coding: utf-8 -*-
"""sr04-snap-c · 争用失败测：双检定员同批抢通过，只允许一路落账。

旧实现 update_status 是「读-改-写」无锁无唯一窗约束，两个并发请求会双双把
status 翻成通过（双落）。修复后：
- 单事务 BEGIN IMMEDIATE + 条件 UPDATE + denier_snapshot.denier_id UNIQUE；
- 败者拿到明确冲突（409 / ValueError），不得产生第二窗快照；
- 无论服务层线程还是 HTTP 双请求，通过计数与快照行数恒为 1。

运行：PYTHONPATH=/tmp/pylibs:/workspace/backend python3 -m pytest tests/test_sr04_snap_c.py -q
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.environ.setdefault("SILKREEL_DATA", tempfile.mkdtemp(prefix="sr04_c_env_"))
os.environ.setdefault("LAB_FRONTEND", str(Path(__file__).resolve().parents[1] / "frontend"))

import pytest  # noqa: E402

import db  # noqa: E402
from db import connect, now_iso  # noqa: E402
from seed import seed_data  # noqa: E402
from services import deniers_svc as deniers  # noqa: E402


@pytest.fixture
def silk_db(tmp_path, monkeypatch):
    dbp = tmp_path / "silkreel.sqlite3"
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", dbp)
    db.ensure_db()
    seed_data()
    return dbp


def add_denier(conn, no: str, brush: str = "BRUS-C", denier: float = 21.0) -> int:
    cur = conn.execute(
        "INSERT INTO denier_test(denier_no, brush_no, denier, status, note, actor, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (no, brush, denier, "未检", "race-fixture", "fixture", now_iso(), now_iso()),
    )
    conn.commit()
    return int(cur.lastrowid)


def counts(did: int):
    with connect() as conn:
        status = conn.execute("SELECT status FROM denier_test WHERE id=?", (did,)).fetchone()["status"]
        passed = conn.execute(
            "SELECT COUNT(*) c FROM denier_test WHERE status IN ('已完成','正式','已签发','通过','合格')").fetchone()["c"]
        snaps = conn.execute("SELECT COUNT(*) c FROM denier_snapshot WHERE denier_id=?", (did,)).fetchone()["c"]
        snap_total = conn.execute("SELECT COUNT(*) c FROM denier_snapshot").fetchone()["c"]
        audits = [r["action"] for r in conn.execute(
            "SELECT action FROM audit_log WHERE table_name='denier_test' AND row_id=?", (did,))]
    return status, passed, snaps, snap_total, audits


def _race_service(did: int, actors=("inspector-甲", "inspector-乙")):
    barrier = threading.Barrier(len(actors))
    outcomes: list[tuple] = []

    def worker(actor: str):
        barrier.wait(timeout=15)
        try:
            out = deniers.pass_test(did, actor)
            outcomes.append(("ok", actor, out["snapshot"]["snap_no"]))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(("err", actor, type(exc).__name__, str(exc)))

    threads = [threading.Thread(target=worker, args=(a,), name=f"race-{a}") for a in actors]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert all(not t.is_alive() for t in threads), "竞态线程超时未结束"
    return outcomes


@pytest.mark.parametrize("round_idx", range(5))
def test_concurrent_double_inspector_pass_single_landing_each_round(silk_db, round_idx):
    with connect() as conn:
        did = add_denier(conn, no=f"DEN-RACE-{round_idx:02d}", brush=f"BRUS-R{round_idx}")

    outcomes = _race_service(did)
    oks = [o for o in outcomes if o[0] == "ok"]
    errs = [o for o in outcomes if o[0] == "err"]

    assert len(oks) == 1, f"第{round_idx}轮出现多落/无落: {outcomes}"
    assert len(errs) == 1, f"第{round_idx}轮败者未被拒: {outcomes}"
    # 败者必须是冲突类拒因，而不是静默成功
    assert "冲突" in errs[0][3] or "已通过" in errs[0][3] or "Conflict" in errs[0][2], outcomes

    status, passed, snaps, snap_total, audits = counts(did)
    assert status == deniers.PASS_STATUS
    assert passed >= 1
    assert snaps == 1, f"同批双点产生了 {snaps} 窗快照"
    assert snap_total == 1
    assert "pass_rejected" in audits or "pass_conflict" in audits


def test_four_way_race_still_exactly_one_winner(silk_db):
    with connect() as conn:
        did = add_denier(conn, no="DEN-RACE-4", brush="BRUS-R4")
    outcomes = _race_service(did, actors=("a", "b", "c", "d"))
    assert sum(1 for o in outcomes if o[0] == "ok") == 1, outcomes
    assert sum(1 for o in outcomes if o[0] == "err") == 3, outcomes
    _, _, snaps, snap_total, _ = counts(did)
    assert snaps == 1 and snap_total == 1


def test_http_double_request_concurrent_one_200_one_409(silk_db):
    """与「菱湖快照并发双请求脚本」同构：两线程经 http_core 打同一通过路由。"""
    from auth import login
    from http_core import handle

    with connect() as conn:
        did = add_denier(conn, no="DEN-LH-HTTP", brush="BRUS-LH")
    token = login("dispatcher", "silkreel")
    cookies = {"silkreel_session": token}
    headers = {"X-Silkreel-Token": token}
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []

    def fire():
        barrier.wait(timeout=15)
        st, body, _ct, _sc, _dc, _redir = handle(
            "POST", f"/api/deniers/{did}/pass", {"status": "已完成"}, cookies, headers)
        results.append((st, json.loads(body.decode("utf-8"))))

    ts = [threading.Thread(target=fire) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert all(not t.is_alive() for t in ts)

    by_status = {}
    for st, data in results:
        by_status.setdefault(st, []).append(data)
    assert sorted(by_status) == [200, 409], results
    assert by_status[200][0]["snapshot"]["denier_id"] == did
    assert "error" in by_status[409][0]
    _, passed, snaps, snap_total, _ = counts(did)
    assert passed == 1 and snaps == 1 and snap_total == 1


def test_http_generic_status_double_submit_also_single_landing(silk_db):
    """双请求若走旧的 /status 路由（前端旧按钮可能仍打这里），门闩同样生效。"""
    from auth import login
    from http_core import handle

    with connect() as conn:
        did = add_denier(conn, no="DEN-STATUS-RACE", brush="BRUS-SR")
    token = login("dispatcher", "silkreel")
    cookies = {"silkreel_session": token}
    headers = {"X-Silkreel-Token": token}
    barrier = threading.Barrier(2)
    results: list[int] = []

    def fire():
        barrier.wait(timeout=15)
        st, _body, *_ = handle(
            "POST", f"/api/deniers/{did}/status", {"status": "已完成"}, cookies, headers)
        results.append(st)

    ts = [threading.Thread(target=fire) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(results) == [200, 409], results
    _, _, snaps, _, _ = counts(did)
    assert snaps == 1


def test_unique_constraint_blocks_duplicate_snapshot_windows(silk_db):
    """数据库层兜底：即使应用层锁失效，UNIQUE(denier_id) 也不允许双窗。"""
    with connect() as conn:
        did = add_denier(conn, no="DEN-UNIQ", brush="BRUS-U")
        deniers.pass_test(did, "a")
        with pytest.raises(Exception):
            conn.execute(
                "INSERT INTO denier_snapshot(snap_no, denier_id, denier_no, brush_no, denier, pass_status, actor, frozen_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("SNAP-DUP-X", did, "DEN-UNIQ", "BRUS-U", 1.0, "已完成", "b", now_iso()),
            )
