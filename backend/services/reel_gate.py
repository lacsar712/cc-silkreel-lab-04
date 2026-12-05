# -*- coding: utf-8 -*-
"""联读门闩 · 缫丝茧检台。

sr04 读轨分轨：纤度读集合（pages.deniers / pages.denier_snapshots）只来自
denier_snapshot 只读快照表；活表 denier_test 仅用于账实对账。快照集合为空时
纤度检查项必须判阻断，杜绝「活表有旧值 → 快照齐套假绿」。
"""
from __future__ import annotations
from typing import Any
from db import connect


def snapshot(ref: str = "") -> dict[str, Any]:
    with connect() as conn:
        packs = {
        "cocoons": conn.execute("SELECT * FROM cocoon_intake ORDER BY id DESC LIMIT 8").fetchall(),
        "cooks": conn.execute("SELECT * FROM cook_batch ORDER BY id DESC LIMIT 8").fetchall(),
        "brushings": conn.execute("SELECT * FROM brushing_desk ORDER BY id DESC LIMIT 8").fetchall(),
        "drops": conn.execute("SELECT * FROM drop_end ORDER BY id DESC LIMIT 8").fetchall(),
        "splices": conn.execute("SELECT * FROM splice_desk ORDER BY id DESC LIMIT 8").fetchall(),
        "reels": conn.execute("SELECT * FROM small_reel ORDER BY id DESC LIMIT 8").fetchall(),
        "tags": conn.execute("SELECT * FROM qc_tag ORDER BY id DESC LIMIT 8").fetchall(),
        }
        # 纤度读轨：检定通过同事务物化的只读快照（不再直读 denier_test 活表）。
        denier_snap_rows = conn.execute(
            "SELECT * FROM denier_snapshot ORDER BY id DESC LIMIT 8"
        ).fetchall()
    out = {k: [dict(r) for r in rows] for k, rows in packs.items()}
    denier_snaps = [dict(r) for r in denier_snap_rows]
    out["deniers"] = denier_snaps          # 下游读集合（甲路切换后的口径）
    out["denier_snapshots"] = denier_snaps  # 显式快照键别名

    from services import deniers_svc
    reconciliation = deniers_svc.reconcile()

    checks = []
    for k, rows in out.items():
        if k == "denier_snapshots":
            continue  # 与 deniers 同一读集合，避免重复检查
        if k == "deniers":
            ok = bool(rows)
            if ok:
                detail = f"纤度只读快照已物化 {len(rows)} 窗（标签/小籰读此轨）"
            else:
                detail = ("纤度快照集合为空：检定通过未同事务落快照，"
                          "标签/小籰不得读 denier_test 活表旧值判齐套")
            if ref:
                detail += f" · 引用={ref}"
            checks.append({"key": "denier_snapshot", "title": "纤度快照 denier_snapshot",
                           "ok": ok, "detail": detail, "track": "denier_snapshot"})
            continue
        ok = bool(rows)
        checks.append({
            "key": k,
            "title": k,
            "ok": ok,
            "detail": ("已有记录" if ok else "尚无记录") + (f" · 引用={ref}" if ref else ""),
        })
    # 账实对账异常也进入齐套检查（缺窗/孤儿窗/漂移）。
    if not reconciliation.get("ok"):
        checks.append({
            "key": "denier_reconcile",
            "title": "纤度快照账实对账",
            "ok": False,
            "detail": (f"缺快照 {len(reconciliation.get('missing_snapshot', []))} 条、"
                       f"孤儿窗 {len(reconciliation.get('orphan_snapshot', []))} 条、"
                       f"纤度漂移 {reconciliation.get('drift_count', 0)} 条"),
            "track": "denier_snapshot",
        })
    from services.rules import rules_bundle
    return {
        "ref": ref,
        "pages": out,
        "rules": rules_bundle(),
        "reconciliation": reconciliation,
        "readiness": {
            "summary_zh": "联读齐套概览：纤度以通过同事务物化的只读快照为准，空快照即阻断",
            "checks": checks,
        },
    }


def reconcile() -> dict[str, Any]:
    """快照与活表账实对账（/api/gate/reconcile）。"""
    from services import deniers_svc
    return deniers_svc.reconcile()


def triage() -> dict[str, Any]:
    items = []
    snap = snapshot()
    for c in snap["readiness"]["checks"]:
        if not c["ok"]:
            items.append({"kind": "缺册", "ref": c.get("key") or c["title"], "text": c["detail"]})
    rec = snap.get("reconciliation") or {}
    for m in rec.get("missing_snapshot", []):
        items.append({"kind": "账实不符", "ref": f"denier_id={m.get('denier_id')}",
                      "text": f"活表已通过 {m.get('denier_no')} 但快照表无窗，检定通过应被门闩拒绝"})
    for o in rec.get("orphan_snapshot", []):
        items.append({"kind": "账实不符", "ref": o.get("snap_no"),
                      "text": f"快照窗 {o.get('snap_no')} 指向不存在的检定记录 denier_id={o.get('denier_id')}"})
    for d in rec.get("value_drift", []):
        items.append({"kind": "账实不符", "ref": f"denier_id={d.get('denier_id')}",
                      "text": (f"纤度漂移：活表 {d.get('denier_no')} 纤度={d.get('live_denier')} "
                               f"与冻结快照 {d.get('snapshot_denier')}（{d.get('snap_no')}）不一致；"
                               f"标签/小籰仍读快照冻结值")})
    from services.rules import all_rule_entries
    for e in all_rule_entries():
        if e.get("status") in {"草稿", "试焙", "试煮", "试凝", "试拆", "试配", "失败"}:
            items.append({"kind": "规则提示", "ref": e["slug"], "text": e["hint"]})
    return {"count": len(items), "items": items}


def board() -> dict[str, Any]:
    t = triage()
    from services.rules import rules_bundle
    return {"title": '缫丝茧检台', "triage": t, "chain": '鲜茧点收 → 煮茧锅次 → 索绪台 → 纤度检定 → 切断落绪 → 捻接台 → 小籰成绞 → 公检标签', "rules": rules_bundle()}
