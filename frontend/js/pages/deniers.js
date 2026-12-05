/* 缫丝茧检台 · 纤度检定（sr04：通过必须同事务物化只读纤度快照） */
(function () {
  const api = "/api/deniers";
  const title = "纤度检定";
  const PASSED = new Set(["已完成", "正式", "已签发", "通过", "合格"]);
  let canWrite = false;

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (ch) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  function renderRows(rows) {
    const el = document.getElementById("data-table");
    if (!el) return;
    if (!rows || !rows.length) {
      el.innerHTML = '<p class="muted">暂无数据</p>';
      return;
    }
    const cols = ["id", "denier_no", "brush_no", "denier", "status", "note", "updated_at"];
    let html = "<table><thead><tr>" + cols.map((k) => `<th>${k}</th>`).join("") + "<th>操作</th></tr></thead><tbody>";
    for (const r of rows) {
      const passed = PASSED.has(String(r.status || ""));
      const btn = (canWrite && !passed)
        ? `<button type="button" class="btn-pass" data-pass-id="${r.id}" data-actor="${esc(r.actor || "")}">检定通过</button>`
        : (passed
            ? '<span class="chip ok">已通过·快照</span>'
            : (canWrite ? '<span class="muted">—</span>' : '<span class="muted">只读</span>'));
      html += "<tr>" + cols.map((k) => `<td>${esc(r[k] ?? "")}</td>`).join("") + `<td>${btn}</td></tr>`;
    }
    html += "</tbody></table>";
    el.innerHTML = html;
  }

  async function refresh() {
    const rows = await SR.get(api);
    renderRows(rows.items || []);
    const sum = await SR.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  async function refreshCrossIfAny() {
    const refEl = document.getElementById("cross-ref");
    const ref = refEl ? refEl.value.trim() : "";
    if (!ref) return;
    const out = await SR.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
    document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
    SR.renderReadiness(document.getElementById("readiness-box"), out.readiness);
  }

  function bind() {
    SR.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SR.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await SR.post(api, body);
        SR.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
      } catch (ex) { SR.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = () => {
      refreshCrossIfAny().catch((ex) => SR.flash(ex, true));
    };
    // 事件委托：每行「检定通过」→ 快照门闩路由
    document.getElementById("data-table").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-pass-id]");
      if (!btn) return;
      const id = btn.getAttribute("data-pass-id");
      btn.disabled = true;
      const oldText = btn.textContent;
      btn.textContent = "通过中…";
      try {
        const out = await SR.post(`${api}/${id}/pass`, { status: "已完成" });
        const snapNo = out && out.snapshot ? out.snapshot.snap_no : "";
        SR.flash(`检定通过已落账，只读纤度快照 ${snapNo} 同事务物化`, false);
        await refresh();
        await refreshCrossIfAny().catch(() => {});
      } catch (ex) {
        // 拒因（快照未落/并发冲突/权限）原样上屏；后端同时把拒因写入检定详情 note/audit。
        SR.flash(ex && ex.message ? ex.message : String(ex), true);
        btn.disabled = false;
        btn.textContent = oldText;
        await refresh().catch(() => {});
      }
    });
  }

  function start() {
    bind();
    setTimeout(async () => {
      try {
        await SR.boot(title);
        try {
          const me = await SR.get("/api/me");
          canWrite = !!(me && me.user && me.user.role === "dispatcher");
        } catch (_) { canWrite = false; }
        await refresh();
      } catch (e) { SR.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
