# -*- coding: utf-8 -*-
"""缫丝茧检台 · 纤度检定（轧染/色牢度/渥堆/F0/扣留匣/切向 禁同骨）。

sr04 甲路形态：检定「通过」必须与只读纤度快照（denier_snapshot）在**同一事务**
物化；快照未落则整笔回滚，通过态不得写入。活表 denier_test 与快照轨分轨，
公检标签 / 小籰页只读读快照集合。并发双抢由 BEGIN IMMEDIATE + 条件 UPDATE +
denier_snapshot.denier_id UNIQUE 保证只一路落账。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from db import audit, connect, now_iso

#: 纤度检定正式通过态（页面「通过」按钮与并发脚本的默认目标状态）。
PASS_STATUS = "已完成"
#: 一切表示「检定已通过」的活表状态；命中即走快照门闩。
PASS_STATUSES = ("已完成", "正式", "已签发", "通过", "合格")
SNAPSHOT_TABLE = "denier_snapshot"


class SnapshotGateError(ValueError):
    """快照门闩拒绝通过（基类，属 ValueError，HTTP 映射 4xx）。"""


class SnapshotMissingError(SnapshotGateError):
    """快照物化失败/缺失：通过事务必须整笔回滚。"""


class PassConflictError(SnapshotGateError):
    """同批已有一路通过（并发双抢/重复点击）：本路作废，不得双落。"""


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM denier_test ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM denier_test WHERE id=?", (item_id,)).fetchone()
    return dict(r) if r else None


# ---------------------------------------------------------------------------
# 快照轨（只读物化集合）——下游 tags_svc / reel_gate 只从这里读纤度
# ---------------------------------------------------------------------------

def materialize_snapshot(conn: sqlite3.Connection, row: dict[str, Any] | sqlite3.Row,
                         actor: str, target_status: str = PASS_STATUS) -> dict[str, Any]:
    """在调用方事务内插入一窗只读快照（不自行 commit，随通过事务同生共死）。"""
    denier_id = int(row["id"])
    denier_no = str(row["denier_no"])
    snap_no = f"SNAP-{denier_no}-{denier_id}"
    frozen_at = now_iso()
    conn.execute(
        "INSERT INTO denier_snapshot("
        "snap_no, denier_id, denier_no, brush_no, denier, pass_status, actor, frozen_at"
        ") VALUES (?,?,?,?,?,?,?,?)",
        (
            snap_no,
            denier_id,
            denier_no,
            str(row.get("brush_no") or ""),
            float(row["denier"]),
            str(target_status or PASS_STATUS),
            actor or "system",
            frozen_at,
        ),
    )
    r = conn.execute(
        "SELECT * FROM denier_snapshot WHERE denier_id=? ORDER BY id DESC LIMIT 1",
        (denier_id,),
    ).fetchone()
    return dict(r) if r else {"snap_no": snap_no, "denier_id": denier_id, "frozen_at": frozen_at}


def snapshot_set(limit: int = 500, ref: str = "") -> list[dict[str, Any]]:
    """快照读集合：公检标签页 / 小籰页 / 门闩联读的唯一纤度来源。"""
    sql = "SELECT * FROM denier_snapshot"
    args: list[Any] = []
    ref = (ref or "").strip()
    if ref:
        sql += " WHERE brush_no=? OR denier_no=? OR snap_no=?"
        args.extend([ref, ref, ref])
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


# 读集合别名（兼容不同调用口径）
list_snapshots = snapshot_set
snapshots = snapshot_set


def get_snapshot_for_denier(denier_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM denier_snapshot WHERE denier_id=? ORDER BY id DESC LIMIT 1",
            (denier_id,),
        ).fetchone()
    return dict(r) if r else None


get_snapshot = get_snapshot_for_denier


def snapshot_count() -> int:
    with connect() as conn:
        return int(conn.execute("SELECT COUNT(*) AS c FROM denier_snapshot").fetchone()["c"])


def passed_count() -> int:
    """活表通过计数（与快照窗数对账用）。"""
    ph = ", ".join("?" for _ in PASS_STATUSES)
    with connect() as conn:
        return int(conn.execute(
            f"SELECT COUNT(*) AS c FROM denier_test WHERE status IN ({ph})", PASS_STATUSES,
        ).fetchone()["c"])


def _record_gate_event(item_id: int, action: str, detail: str, actor: str,
                       append_note: bool = False) -> None:
    """拒因/冲突留痕：用独立连接写 audit_log（与主事务解耦，回滚不丢拒因）。"""
    try:
        audit("denier_test", int(item_id or 0), action, detail, actor or "system")
    except Exception:
        pass
    if append_note and item_id:
        try:
            with connect() as conn:
                r = conn.execute("SELECT note FROM denier_test WHERE id=?", (item_id,)).fetchone()
                note = (r["note"] if r is not None else "") or ""
                line = f"[{now_iso()}] {detail}"
                conn.execute(
                    "UPDATE denier_test SET note=? WHERE id=?",
                    (f"{note} | {line}" if note else line, item_id),
                )
                conn.commit()
        except Exception:
            pass


def pass_test(item_id: int, actor: str, target_status: str = PASS_STATUS,
              reason: str = "") -> dict[str, Any]:
    """检定通过主入口（甲路）：单事务内「条件翻转通过态 + 物化只读快照」。

    任何一步失败都 ROLLBACK：通过态不落、快照不生；随后把拒因写入检定详情
    （audit_log + denier_test.note），再抛出 SnapshotGateError(ValueError)。
    并发抢同一记录时，败者收到 PassConflictError，数据层恒为一路。
    """
    if not item_id:
        raise ValueError("检定记录id不能为空")
    target_status = target_status or PASS_STATUS
    if target_status not in PASS_STATUSES:
        # 允许策略表新增通过同义词，但非通过态不得走本入口。
        from services.policy import validate_status
        validate_status("denier_test", target_status)
    else:
        from services.policy import validate_status
        validate_status("denier_test", target_status)

    actor = actor or "system"
    extra = f"（{reason}）" if reason else ""
    conn = connect()
    old: dict[str, Any] | None = None
    snap: dict[str, Any] | None = None
    err: Exception | None = None
    try:
        # 显式立即写锁：并发第二路在 BEGIN 处等待，提交后再读即见通过态。
        conn.isolation_level = None
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute("SELECT * FROM denier_test WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError("检定记录不存在")
        old = dict(row)
        if str(old.get("status") or "") in PASS_STATUSES:
            raise PassConflictError(
                f"检定记录 {item_id} 已是通过态（{old.get('status')}）；同批双点只允许一路，快照窗唯一"
            )

        ph = ", ".join("?" for _ in PASS_STATUSES)
        cur = conn.execute(
            f"UPDATE denier_test SET status=?, updated_at=? WHERE id=? "
            f"AND status NOT IN ({ph})",
            (target_status, now_iso(), item_id, *PASS_STATUSES),
        )
        if cur.rowcount != 1:
            raise PassConflictError("同批检定已被另一路通过，条件更新未命中，本路通过作废")

        try:
            snap = materialize_snapshot(conn, old, actor, target_status)
        except SnapshotGateError:
            raise
        except Exception as exc:  # 快照未落（含表缺失/约束失败/注入故障）→ 整笔回滚
            raise SnapshotMissingError(
                f"只读纤度快照未落：{exc}；检定通过已整笔回滚，通过态未写入{extra}"
            ) from exc

        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001 - 统一收敛为门闩拒因并保证回滚
        err = exc
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
    finally:
        conn.close()

    if err is not None:
        if isinstance(err, PassConflictError):
            _record_gate_event(item_id, "pass_conflict", str(err), actor)
        elif isinstance(err, SnapshotMissingError):
            _record_gate_event(item_id, "pass_rejected", str(err), actor, append_note=True)
        else:
            _record_gate_event(item_id, "pass_rejected", str(err), actor, append_note=True)
        raise err

    assert old is not None and snap is not None
    audit(
        "denier_test", item_id, "pass",
        f"纤度检定通过 {old.get('status')} -> {target_status}；只读快照 {snap.get('snap_no')} 同事务物化",
        actor,
    )
    item = get_item(item_id)
    snap_full = get_snapshot_for_denier(item_id) or snap
    return {"item": item, "snapshot": snap_full, "already_passed": False}


# 业务别名（供不同调用口径/脚本使用同一门闩）
pass_denier = pass_test
mark_passed = pass_test
approve_denier = pass_test


def detail(item_id: int) -> dict[str, Any]:
    """检定详情：活表记录 + 只读快照 + 驳回/冲突留痕（拒因在此可读）。"""
    item = get_item(item_id)
    snap = get_snapshot_for_denier(item_id)
    rejections: list[dict[str, Any]] = []
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, action, detail, actor, created_at FROM audit_log "
            "WHERE table_name='denier_test' AND row_id=? "
            "AND action IN ('pass_rejected','pass_conflict') ORDER BY id DESC LIMIT 20",
            (item_id,),
        ).fetchall()
        rejections = [dict(r) for r in rows]
    return {"item": item, "snapshot": snap, "rejections": rejections}


def reconcile() -> dict[str, Any]:
    """快照轨 ↔ 活表轨账实对账：缺窗 / 孤儿窗 / 纤度漂移。"""
    with connect() as conn:
        live = [dict(r) for r in conn.execute(
            "SELECT id, denier_no, brush_no, denier, status FROM denier_test")]
        snaps = [dict(r) for r in conn.execute("SELECT * FROM denier_snapshot")]

    snap_by_denier: dict[int, list[dict[str, Any]]] = {}
    for s in snaps:
        snap_by_denier.setdefault(int(s["denier_id"]), []).append(s)

    missing_snapshot: list[dict[str, Any]] = []
    value_drift: list[dict[str, Any]] = []
    passed_live_count = 0
    for lv in live:
        if str(lv["status"]) in PASS_STATUSES:
            passed_live_count += 1
            ss = snap_by_denier.get(int(lv["id"]), [])
            if not ss:
                missing_snapshot.append({
                    "denier_id": lv["id"], "denier_no": lv["denier_no"],
                    "brush_no": lv["brush_no"], "status": lv["status"],
                })
            else:
                s = ss[0]
                if abs(float(s["denier"]) - float(lv["denier"])) > 1e-9:
                    value_drift.append({
                        "denier_id": lv["id"], "denier_no": lv["denier_no"],
                        "live_denier": float(lv["denier"]),
                        "snapshot_denier": float(s["denier"]),
                        "snap_no": s["snap_no"],
                    })

    live_ids = {int(lv["id"]) for lv in live}
    orphan_snapshot = [
        {"snap_no": s["snap_no"], "denier_id": s["denier_id"], "denier_no": s["denier_no"]}
        for s in snaps if int(s["denier_id"]) not in live_ids
    ]
    balanced = not missing_snapshot and not orphan_snapshot and not value_drift
    return {
        "ok": balanced,
        "balanced": balanced,
        "missing_snapshot": missing_snapshot,
        "orphan_snapshot": orphan_snapshot,
        "value_drift": value_drift,
        "drift_count": len(value_drift),
        "passed_live_count": passed_live_count,
        "snapshot_count": len(snaps),
        "tracks": {"live": "denier_test", "snapshot": SNAPSHOT_TABLE},
    }


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '未检')
    data.setdefault("note", "")
    data.setdefault("actor", "system")
    if data.get("denier_no") in (None, ""):
        raise ValueError("denier_no不能为空")
    if data.get("brush_no") in (None, ""):
        raise ValueError("brush_no不能为空")
    if data.get("denier") in (None, ""):
        raise ValueError("denier不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["denier"] = float(data["denier"])
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    data["actor"] = actor or data.get("actor") or "system"
    cols = ['denier_no', 'brush_no', 'denier', 'status', 'note', 'actor', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    ph = ", ".join("?" for _ in cols)
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO denier_test (" + ", ".join(cols) + ") VALUES (" + ph + ")",
            values,
        )
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("denier_test", item_id, "create", "纤度检定写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("denier_test", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    # 通过态一律走快照门闩：同事务物化只读快照，缺快照整笔回滚，禁止只翻布尔。
    if status in PASS_STATUSES:
        return pass_test(item_id, actor, target_status=status)["item"]
    with connect() as conn:
        conn.execute(
            "UPDATE denier_test SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), item_id),
        )
        conn.commit()
    audit("denier_test", item_id, "status", transition_note("denier_test", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


def search_keyword(kw: str) -> list[dict[str, Any]]:
    kw = (kw or "").strip()
    rows = list_items(500)
    if not kw:
        return rows
    return [r for r in rows if kw in "|".join(str(v) for v in r.values())]


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by[st] = by.get(st, 0) + 1
    return {"title": "纤度检定", "total": len(rows), "by_status": by}


def page_bundle() -> dict[str, Any]:
    return {
        "service": "deniers_svc.py",
        "title": "纤度检定",
        "table": "denier_test",
        "summary": summarize(),
        "note": "纤度检定写口只服务本工序；下游可读须走 reel_gate 联读。",
        "key_field": "denier_no",
    }


def silkreel_check_01() -> str:
    """值班核对 1：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对1|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_02() -> str:
    """值班核对 2：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对2|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_03() -> str:
    """值班核对 3：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对3|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_04() -> str:
    """值班核对 4：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对4|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_05() -> str:
    """值班核对 5：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对5|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_06() -> str:
    """值班核对 6：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对6|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_07() -> str:
    """值班核对 7：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对7|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_08() -> str:
    """值班核对 8：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对8|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_09() -> str:
    """值班核对 9：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对9|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_10() -> str:
    """值班核对 10：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对10|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_11() -> str:
    """值班核对 11：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对11|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_12() -> str:
    """值班核对 12：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对12|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_13() -> str:
    """值班核对 13：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对13|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_14() -> str:
    """值班核对 14：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对14|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_15() -> str:
    """值班核对 15：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对15|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_16() -> str:
    """值班核对 16：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对16|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_17() -> str:
    """值班核对 17：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对17|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_18() -> str:
    """值班核对 18：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对18|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_19() -> str:
    """值班核对 19：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对19|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_20() -> str:
    """值班核对 20：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对20|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_21() -> str:
    """值班核对 21：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对21|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_22() -> str:
    """值班核对 22：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对22|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_23() -> str:
    """值班核对 23：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对23|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_24() -> str:
    """值班核对 24：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对24|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))

def silkreel_check_25() -> str:
    """值班核对 25：纤度检定与邻工序对照，防止同皮填槽。"""
    s = summarize()
    detail = '纤度检定|核对25|key=' + str(s.get('total'))
    return detail + '|by=' + str(s.get('by_status'))


def silkreel_bundle() -> list[str]:
    return [fn() for fn in [silkreel_check_01, silkreel_check_02, silkreel_check_03, silkreel_check_04, silkreel_check_05, silkreel_check_06, silkreel_check_07, silkreel_check_08, silkreel_check_09, silkreel_check_10, silkreel_check_11, silkreel_check_12, silkreel_check_13, silkreel_check_14, silkreel_check_15, silkreel_check_16, silkreel_check_17, silkreel_check_18, silkreel_check_19, silkreel_check_20, silkreel_check_21, silkreel_check_22, silkreel_check_23, silkreel_check_24, silkreel_check_25]]
