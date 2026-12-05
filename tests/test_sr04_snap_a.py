# -*- coding: utf-8 -*-
"""sr04-snap-a · 甲路（缺快照整笔回滚检定通过）。

任务验收口径：
- 失败测甲：「通过态已写而快照表无行」在旧实现下必须先红；
- 夹具「检定无窗偷通过」：快照物化失败时，通过态不得写入、通过计数不涨、
  快照表无新窗，拒因必须落在检定详情（detail / note / audit_log）；
- 同事务：通过翻转与只读快照物化要么双落，要么整笔回滚。

运行：PYTHONPATH=/tmp/pylibs:/workspace/backend python3 -m pytest tests/test_sr04_snap_a.py -q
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
os.environ.setdefault("SILKREEL_DATA", tempfile.mkdtemp(prefix="sr04_a_env_"))
os.environ.setdefault("LAB_FRONTEND", str(Path(__file__).resolve().parents[1] / "frontend"))

import pytest  # noqa: E402

import db  # noqa: E402
from db import connect, now_iso  # noqa: E402
from seed import seed_data  # noqa: E402
from services import deniers_svc as deniers  # noqa: E402

PASS = deniers.PASS_STATUS if hasattr(deniers, "PASS_STATUS") else "已完成"


@pytest.fixture
def silk_db(tmp_path, monkeypatch):
    """每个用例独立 SQLite 库，并把 db 模块全局路径指过去。"""
    dbp = tmp_path / "silkreel.sqlite3"
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", dbp)
    db.ensure_db()
    seed_data()
    return dbp


def add_denier(*, no="DEN-A1", brush="BRUS-A1", denier=22.3,
               status="未检", note="夹具-无窗批", actor="fixture") -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO denier_test(denier_no, brush_no, denier, status, note, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (no, brush, denier, status, note, actor, now_iso(), now_iso()),
        )
        conn.commit()
        return int(cur.lastrowid)


def raw_count(table: str, where: str = "", args: tuple = ()) -> int:
    with connect() as conn:
        return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table} {where}", args).fetchone()["c"])


# ---------------------------------------------------------------------------
# 1. 正常通过：通过态与只读快照同事务双落
# ---------------------------------------------------------------------------

def test_pass_materializes_readonly_snapshot_in_same_transaction(silk_db):
    did = add_denier(denier=22.3)
    out = deniers.pass_test(did, "inspector-a")

    assert out["item"]["id"] == did
    assert out["item"]["status"] == PASS
    snap = out["snapshot"]
    assert snap["denier_id"] == did
    assert snap["denier_no"] == "DEN-A1"
    assert snap["brush_no"] == "BRUS-A1"
    assert abs(float(snap["denier"]) - 22.3) < 1e-9
    assert snap.get("snap_no")
    assert snap.get("frozen_at")

    rows = deniers.snapshot_set()
    assert len(rows) == 1
    assert rows[0]["denier_id"] == did
    assert deniers.snapshot_count() == 1
    assert deniers.passed_count() == 1

    detail = deniers.detail(did)
    assert detail["snapshot"] is not None
    assert abs(float(detail["snapshot"]["denier"]) - 22.3) < 1e-9


def test_snapshot_table_is_separate_track_from_live_table(silk_db):
    did = add_denier()
    deniers.pass_test(did, "inspector-a")
    with connect() as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "denier_test" in tables
    assert "denier_snapshot" in tables
    # 快照表对 denier_id 唯一：一条检定记录只允许一窗快照
    with pytest.raises(Exception):
        with connect() as conn:
            conn.execute(
                "INSERT INTO denier_snapshot(snap_no, denier_id, denier_no, brush_no, denier, pass_status, actor, frozen_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("SNAP-DUP", did, "DEN-A1", "BRUS-A1", 1.0, PASS, "x", now_iso()),
            )
            conn.commit()


# ---------------------------------------------------------------------------
# 2. 无窗偷通过：快照物化失败 → 整笔回滚，拒因入详情
# ---------------------------------------------------------------------------

def test_no_window_sneak_pass_is_rejected_and_rolled_back(silk_db, monkeypatch):
    did = add_denier(status="待测", note="检定无窗夹具")

    def boom(_conn, _row, _actor, _target=PASS):
        raise RuntimeError("无快照窗：denier_snapshot 物化失败")

    monkeypatch.setattr(deniers, "materialize_snapshot", boom)

    with pytest.raises(ValueError) as ei:
        deniers.pass_test(did, "inspector-a")
    assert "快照" in str(ei.value)

    # 通过态不得写入（失败测甲的核心不变量）
    assert deniers.get_item(did)["status"] == "待测"
    assert deniers.passed_count() == 0
    # 快照表无新窗
    assert deniers.snapshot_count() == 0
    assert raw_count("denier_snapshot") == 0
    # 通过计数不涨（按活表通过态统计）
    assert raw_count("denier_test", "WHERE status IN ('已完成','正式','已签发','通过','合格')") == 0

    # 拒因在检定详情：detail.rejections / note / audit_log 三处至少留痕
    detail = deniers.detail(did)
    reasons = " | ".join(str(r.get("detail") or "") for r in detail.get("rejections", []))
    assert "快照" in reasons
    assert "快照" in (deniers.get_item(did).get("note") or "")
    with connect() as conn:
        acts = [r["action"] for r in conn.execute(
            "SELECT action FROM audit_log WHERE table_name='denier_test' AND row_id=?", (did,))]
    assert "pass_rejected" in acts


def test_dropped_snapshot_table_rolls_back_pass(silk_db):
    """物理上快照表缺失（极端无窗）时，UPDATE 通过也必须随事务回滚。"""
    did = add_denier(status="未检")
    with connect() as conn:
        conn.execute("DROP TABLE denier_snapshot")
        conn.commit()

    with pytest.raises(Exception):
        deniers.pass_test(did, "inspector-a")

    assert deniers.get_item(did)["status"] == "未检"
    assert deniers.passed_count() == 0


def test_generic_status_endpoint_path_is_also_gated(silk_db, monkeypatch):
    """旧的 /api/deniers/{id}/status 走 update_status；标通过同样必须过快照门闩。"""
    did_bad = add_denier(no="DEN-BAD", status="未检")
    real_materialize = deniers.materialize_snapshot

    def _boom(*_a, **_k):
        raise RuntimeError("snapshot down")

    monkeypatch.setattr(deniers, "materialize_snapshot", _boom)
    with pytest.raises(ValueError):
        deniers.update_status(did_bad, "已完成", "inspector-a")
    assert deniers.get_item(did_bad)["status"] == "未检"
    assert deniers.snapshot_count() == 0

    # 仅还原快照物化函数（不能 monkeypatch.undo()，否则会撤掉夹具的库路径补丁）
    monkeypatch.setattr(deniers, "materialize_snapshot", real_materialize)
    did_ok = add_denier(no="DEN-OK", status="未检")
    item = deniers.update_status(did_ok, "已完成", "inspector-b")
    assert item["status"] == PASS
    assert deniers.snapshot_count() == 1
    assert deniers.get_snapshot_for_denier(did_ok) is not None


# ---------------------------------------------------------------------------
# 3. 重复/并发同一路由：只允许一路落账
# ---------------------------------------------------------------------------

def test_second_pass_on_same_record_is_conflict_not_dual_landing(silk_db):
    did = add_denier()
    first = deniers.pass_test(did, "inspector-a")
    assert first["item"]["status"] == PASS
    with pytest.raises(ValueError):
        deniers.pass_test(did, "inspector-b")
    assert deniers.snapshot_count() == 1
    assert deniers.passed_count() == 1


def test_concurrent_service_pass_same_batch_single_landing(silk_db):
    """争用失败测（服务层）：双检定员同批抢通过，只一路双落。"""
    did = add_denier(no="DEN-RACE", brush="BRUS-RACE", denier=21.0)
    barrier = threading.Barrier(2)
    outcomes: list[tuple] = []

    def worker(actor: str) -> None:
        barrier.wait(timeout=10)
        try:
            out = deniers.pass_test(did, actor)
            outcomes.append(("ok", actor, out["snapshot"]["snap_no"]))
        except Exception as exc:  # 争用败者必须显式失败，而不是双落
            outcomes.append(("err", actor, type(exc).__name__, str(exc)))

    t1 = threading.Thread(target=worker, args=("inspector-甲",), name="inspector-a")
    t2 = threading.Thread(target=worker, args=("inspector-乙",), name="inspector-b")
    t1.start(); t2.start()
    t1.join(20); t2.join(20)
    assert not t1.is_alive() and not t2.is_alive()

    oks = [o for o in outcomes if o[0] == "ok"]
    errs = [o for o in outcomes if o[0] == "err"]
    assert len(oks) == 1, f"应当恰好一路成功: {outcomes}"
    assert len(errs) == 1, f"另一路必须收到冲突/拒因: {outcomes}"
    assert deniers.passed_count() == 1
    assert raw_count("denier_snapshot") == 1
    with connect() as conn:
        st = conn.execute("SELECT status FROM denier_test WHERE id=?", (did,)).fetchone()["status"]
        snap_n = conn.execute("SELECT COUNT(*) c FROM denier_snapshot WHERE denier_id=?", (did,)).fetchone()["c"]
    assert st == PASS
    assert snap_n == 1


# ---------------------------------------------------------------------------
# 4. HTTP 层：/api/deniers/{id}/pass 与权限
# ---------------------------------------------------------------------------

def _http_post_pass(silk_db, did, token):
    from http_core import handle
    cookies = {"silkreel_session": token}
    headers = {"X-Silkreel-Token": token}
    return handle("POST", f"/api/deniers/{did}/pass", {"status": PASS}, cookies, headers)


def test_http_pass_route_returns_item_and_snapshot(silk_db):
    from auth import login
    did = add_denier()
    token = login("dispatcher", "silkreel")
    st, body, ct, _sc, _dc, _redir = _http_post_pass(silk_db, did, token)
    assert st == 200, body
    data = json.loads(body.decode("utf-8"))
    assert data["item"]["status"] == PASS
    assert data["snapshot"]["denier_id"] == did
    assert deniers.snapshot_count() == 1


def test_http_observer_is_forbidden_to_pass(silk_db):
    from auth import login
    did = add_denier()
    token = login("observer", "silkreel")
    st, body, *_ = _http_post_pass(silk_db, did, token)
    assert st == 403, body
    assert deniers.get_item(did)["status"] == "未检"
    assert deniers.snapshot_count() == 0


def test_http_concurrent_double_pass_one_winner(silk_db):
    """菱湖双请求的 handler 级镜像：两线程同时 POST 同一检定记录。"""
    from auth import login
    from http_core import handle
    did = add_denier(no="DEN-LH", brush="BRUS-LH")
    token = login("dispatcher", "silkreel")
    cookies = {"silkreel_session": token}
    headers = {"X-Silkreel-Token": token}
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []

    def fire():
        barrier.wait(timeout=10)
        st, body, *_ = handle(
            "POST", f"/api/deniers/{did}/pass", {"status": PASS}, cookies, headers)
        results.append((st, json.loads(body.decode("utf-8"))))

    ts = [threading.Thread(target=fire) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert all(not t.is_alive() for t in ts)
    statuses = sorted(r[0] for r in results)
    assert statuses == [200, 409], results
    assert deniers.passed_count() == 1
    assert raw_count("denier_snapshot") == 1
