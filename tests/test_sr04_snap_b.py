# -*- coding: utf-8 -*-
"""sr04-snap-b · 读轨分轨（tags_svc / reel_gate 不得把活表旧值当成快照齐套假绿）。

任务验收口径：
- 失败测乙：tags 页把活表旧纤度当成「快照齐套」假绿 → 旧 reel_gate 直接
  SELECT denier_test 必然红；修复后下游读集合只来自 denier_snapshot；
- 半修只改 deniers_svc 状态机（活表翻通过、不产快照）时，标签/门闩仍须红；
- 快照冻结值不受活表后续漂移影响；公检标签与小籰页读同一快照集合。

运行：PYTHONPATH=/tmp/pylibs:/workspace/backend python3 -m pytest tests/test_sr04_snap_b.py -q
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
os.environ.setdefault("SILKREEL_DATA", tempfile.mkdtemp(prefix="sr04_b_env_"))
os.environ.setdefault("LAB_FRONTEND", str(Path(__file__).resolve().parents[1] / "frontend"))

import pytest  # noqa: E402

import db  # noqa: E402
from db import connect, now_iso  # noqa: E402
from seed import seed_data  # noqa: E402
from services import deniers_svc as deniers  # noqa: E402
from services import tags_svc  # noqa: E402
from services import reel_gate  # noqa: E402


@pytest.fixture
def silk_db(tmp_path, monkeypatch):
    dbp = tmp_path / "silkreel.sqlite3"
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", dbp)
    db.ensure_db()
    seed_data()
    return dbp


def add_denier(conn, *, no="DEN-B1", brush="BRUS-B1", denier=22.3,
               status="未检", actor="fixture") -> int:
    cur = conn.execute(
        "INSERT INTO denier_test(denier_no, brush_no, denier, status, note, actor, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (no, brush, denier, status, "b-fixture", actor, now_iso(), now_iso()),
    )
    conn.commit()
    return int(cur.lastrowid)


def denier_check(snapshot_payload: dict) -> dict:
    for c in snapshot_payload["readiness"]["checks"]:
        if str(c.get("key") or c.get("title") or "").startswith("denier") or "纤度" in str(c.get("title")):
            return c
    raise AssertionError("readiness.checks 中缺少纤度快照检查项")


# ---------------------------------------------------------------------------
# 1. 空快照集合：活表有旧纤度也必须判阻断，不得假绿
# ---------------------------------------------------------------------------

def test_empty_snapshot_set_is_blocked_even_when_live_table_has_old_denier(silk_db):
    # 种子自带 DENI-04 活表记录（14.0 未检），再补一条旧值记录
    with connect() as conn:
        add_denier(conn, no="DEN-OLD", brush="BRUS-OLD", denier=14.0, status="未检")

    assert deniers.snapshot_count() == 0

    gate = reel_gate.snapshot()
    # 门闩的 deniers 读集合必须是快照轨（空），而不是活表行
    assert gate["pages"]["deniers"] == []
    assert gate["pages"].get("denier_snapshots") == []

    chk = denier_check(gate)
    assert chk["ok"] is False, f"无快照却报齐套假绿: {chk}"

    # tags_svc 的标签读集合同样为空且 ready=False
    assert tags_svc.denier_snapshot_set() == []
    readiness = tags_svc.label_readiness()
    assert readiness["snapshot_count"] == 0
    assert readiness["ready"] is False

    # 阻断队列必须出现纤度快照缺册项
    triage = reel_gate.triage()
    refs = " ".join(str(i.get("ref")) + str(i.get("text")) for i in triage["items"])
    assert "纤度快照" in refs or "denier_snapshot" in refs


def test_half_fix_only_flipping_live_status_still_leaves_tags_red(silk_db):
    """半修回归：只改 deniers_svc 状态机（活表直接标已完成），tags/gate 仍须红。"""
    with connect() as conn:
        did = add_denier(conn, denier=14.0, status="未检")
        # 模拟“只改通过布尔”的半修：活表通过态已写
        conn.execute("UPDATE denier_test SET status='已完成' WHERE id=?", (did,))
        conn.commit()

    assert deniers.passed_count() == 1          # 活表通过计数确实涨了
    assert deniers.snapshot_count() == 0        # 但快照轨零行

    assert tags_svc.denier_snapshot_set() == []
    gate = reel_gate.snapshot()
    assert gate["pages"]["deniers"] == []
    assert denier_check(gate)["ok"] is False
    assert tags_svc.label_readiness()["ready"] is False


# ---------------------------------------------------------------------------
# 2. 正常通过后：标签/小籰读快照冻结值，活表漂移不影响读集合
# ---------------------------------------------------------------------------

def test_tags_and_gate_read_frozen_snapshot_value_after_pass(silk_db):
    with connect() as conn:
        did = add_denier(conn, no="DEN-PASS", brush="BRUS-PASS", denier=22.3)
    deniers.pass_test(did, "inspector-b")

    # 活表旧值/漂移值（交班条故障：标签页曾读到活表旧纤度）
    with connect() as conn:
        conn.execute("UPDATE denier_test SET denier=99.9 WHERE id=?", (did,))
        conn.commit()

    gate = reel_gate.snapshot(ref="BRUS-PASS")
    pack = gate["pages"]["deniers"]
    assert len(pack) == 1
    assert pack[0]["denier_id"] == did
    assert abs(float(pack[0]["denier"]) - 22.3) < 1e-9  # 读到快照冻结值
    assert denier_check(gate)["ok"] is True

    bundle = tags_svc.label_denier_pack(ref="BRUS-PASS")
    assert bundle["ready"] is True
    snaps = bundle["snapshots"]
    assert len(snaps) == 1
    assert abs(float(snaps[0]["denier"]) - 22.3) < 1e-9
    assert snaps[0]["brush_no"] == "BRUS-PASS"

    # 小籰页与标签页共用同一快照集合（reel_gate 联读即小籰页“联读”按钮数据源）
    reels_view = reel_gate.snapshot()
    assert reels_view["pages"]["deniers"][0]["snap_no"] == snaps[0]["snap_no"]


def test_multiple_passes_build_snapshot_collection_keyed_by_batch(silk_db):
    with connect() as conn:
        d1 = add_denier(conn, no="DEN-M1", brush="BRUS-M1", denier=20.1)
        d2 = add_denier(conn, no="DEN-M2", brush="BRUS-M2", denier=21.2)
    deniers.pass_test(d1, "a")
    deniers.pass_test(d2, "b")

    snaps = tags_svc.denier_snapshot_set(limit=500)
    assert {s["denier_no"] for s in snaps} == {"DEN-M1", "DEN-M2"}
    by_brush = tags_svc.denier_snapshot_set(ref="BRUS-M2")
    assert len(by_brush) == 1 and by_brush[0]["denier_no"] == "DEN-M2"


# ---------------------------------------------------------------------------
# 3. HTTP 读轨：/api/gate/snapshot 与 tags 快照接口
# ---------------------------------------------------------------------------

def test_gate_snapshot_http_serves_snapshot_track(silk_db):
    from auth import login
    from http_core import handle
    with connect() as conn:
        did = add_denier(conn)
    deniers.pass_test(did, "a")
    token = login("dispatcher", "silkreel")
    cookies = {"silkreel_session": token}
    headers = {"X-Silkreel-Token": token}

    st, body, _ct, *_ = handle("GET", "/api/gate/snapshot?ref=BRUS-B1", None, cookies, headers)
    assert st == 200, body
    data = json.loads(body.decode("utf-8"))
    assert data["pages"]["deniers"][0]["denier_id"] == did

    st2, body2, *_ = handle("GET", "/api/tags/denier-snapshots", None, cookies, headers)
    assert st2 == 200, body2
    data2 = json.loads(body2.decode("utf-8"))
    assert len(data2["snapshots"]) == 1
    assert data2["ready"] is True


def test_gate_snapshot_http_anonymous_redirect_or_401(silk_db):
    from http_core import handle
    st, _body, _ct, _sc, _dc, redir = handle("GET", "/api/gate/snapshot", None, {}, {})
    assert st == 401 or redir is not None


# ---------------------------------------------------------------------------
# 4. 账实对账：快照轨与活表轨的勾稽
# ---------------------------------------------------------------------------

def test_reconcile_detects_missing_and_orphan_snapshots(silk_db):
    with connect() as conn:
        ok_id = add_denier(conn, no="DEN-REC-OK", status="已完成", denier=22.0)
        # 活表已通过但无快照（账实不符）
        missing_id = add_denier(conn, no="DEN-REC-MISS", status="已完成", denier=23.0)
    # 只给 ok_id 补一窗真实快照
    deniers.materialize_snapshot  # 仅确认 API 存在
    with connect() as conn:
        row = conn.execute("SELECT * FROM denier_test WHERE id=?", (ok_id,)).fetchone()
        deniers.materialize_snapshot(conn, dict(row), "reconcile", "已完成")
        conn.commit()
    # 人工插一窗孤儿快照（指向不存在的 denier_id）
    with connect() as conn:
        conn.execute(
            "INSERT INTO denier_snapshot(snap_no, denier_id, denier_no, brush_no, denier, pass_status, actor, frozen_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("SNAP-ORPHAN", 999999, "DEN-GHOST", "BRUS-GHOST", 1.0, "已完成", "ghost", now_iso()),
        )
        conn.commit()

    rec = deniers.reconcile()
    assert rec["ok"] is False
    missing_ids = {m["denier_id"] for m in rec["missing_snapshot"]}
    assert missing_id in missing_ids
    assert ok_id not in missing_ids
    orphan_ids = {o["denier_id"] for o in rec["orphan_snapshot"]}
    assert 999999 in orphan_ids
    assert rec["snapshot_count"] == 2
    assert rec["passed_live_count"] == 2

    gate_rec = reel_gate.reconcile()
    assert gate_rec["ok"] is False


def test_reconcile_flags_value_drift_as_unbalanced(silk_db):
    """账实对账：活表纤度与冻结快照漂移时，ok/balanced 必须为 False，
    且 gate 红项与 triage「账实不符」必须带出漂移（不能只列 drift 却报平衡）。"""
    with connect() as conn:
        did = add_denier(conn, no="DEN-DRIFT", brush="BRUS-DRIFT", denier=22.3)
    deniers.pass_test(did, "inspector-drift")

    # 刚通过、未漂移：平衡
    rec_ok = deniers.reconcile()
    assert rec_ok["ok"] is True and rec_ok["balanced"] is True
    assert rec_ok["value_drift"] == []

    # 活表旧值/被改值漂移（交班条「窗体对不上」的账实形态）
    with connect() as conn:
        conn.execute("UPDATE denier_test SET denier=99.9 WHERE id=?", (did,))
        conn.commit()

    rec = deniers.reconcile()
    assert rec["drift_count"] == 1
    drift = rec["value_drift"][0]
    assert drift["denier_id"] == did
    assert abs(drift["live_denier"] - 99.9) < 1e-9
    assert abs(drift["snapshot_denier"] - 22.3) < 1e-9
    # 关键回归：有漂移即账实不符，不得再报 ok=True
    assert rec["ok"] is False
    assert rec["balanced"] is False

    # gate 齐套检查必须追加对账红项
    gate = reel_gate.snapshot()
    rec_check = next((c for c in gate["readiness"]["checks"] if c.get("key") == "denier_reconcile"), None)
    assert rec_check is not None and rec_check["ok"] is False
    assert "漂移" in rec_check["detail"]

    # triage 阻断队列必须产出漂移账实项
    triage = reel_gate.triage()
    drift_items = [i for i in triage["items"] if i.get("kind") == "账实不符" and "漂移" in str(i.get("text"))]
    assert len(drift_items) == 1
    assert str(drift_items[0]["ref"]) == f"denier_id={did}"

    # 恢复一致后重新平衡
    with connect() as conn:
        conn.execute("UPDATE denier_test SET denier=22.3 WHERE id=?", (did,))
        conn.commit()
    rec_back = deniers.reconcile()
    assert rec_back["ok"] is True and rec_back["value_drift"] == []
