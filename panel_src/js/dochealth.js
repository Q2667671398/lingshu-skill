// 体检历史页签（§4）：/api/doctor-history 早就有了，这里只补前端。
// 设计：不修改 core.js 的 switchTab，独立监听导航按钮点击——少一处改动就少一处回归面。
(function () {
  "use strict";

  const body = () => document.getElementById("dochealth-body");
  const sum = () => document.getElementById("dochealth-sum");
  let loadedAt = 0;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function bar(p, w, f) {
    const t = Math.max(1, p + w + f);
    const colors = { ok: "#5a9d6a", wn: "#c9a227", bd: "#d05c5c" };
    const seg = (n, cls) => n > 0
      ? `<i style="display:inline-block;height:100%;width:${(n / t) * 100}%;background:${colors[cls]}"></i>`
      : "";
    return `<span style="display:inline-flex;width:130px;height:9px;border-radius:5px;overflow:hidden;vertical-align:middle;opacity:.85">${
      seg(p, "ok")}${seg(w, "wn")}${seg(f, "bd")}</span>`;
  }

  const summaryBox = () => document.getElementById("dochealth-summary-box");

  async function loadSummary() {
    const sEl = summaryBox();
    if (!sEl) return;
    sEl.innerHTML = `<div class="sub">正在执行快速分级诊断…</div>`;
    try {
      // LS-083 (v5.63): 体检前端请求统一通过 api() 携带 token 凭据，防止被 403 阻拦
      const data = await api("/api/doctor/summary");
      if (!data || !data.counts) {
        sEl.innerHTML = `<div class="sub">体检摘要获取失败</div>`;
        return;
      }
      const c = data.counts;
      const p0Color = c.p0 > 0 ? "var(--red)" : "inherit";
      const p1Color = c.p1 > 0 ? "var(--amber)" : "inherit";
      
      let p0List = (data.p0 || []).map(x => `<li style="color:var(--red)"><b style="background:rgba(230,100,80,.18);padding:1px 5px;border-radius:4px">P0 阻断</b> <b>${esc(x.name)}</b>: ${esc(x.why || x.detail || "")}</li>`).join("");
      let p1List = (data.p1 || []).map(x => `<li style="color:var(--amber)"><b style="background:rgba(217,164,65,.18);padding:1px 5px;border-radius:4px">P1 退化</b> <b>${esc(x.name)}</b>: ${esc(x.why || x.detail || "")}</li>`).join("");
      let warnList = (data.warns || []).map(x => `<li style="opacity:.8"><b style="background:rgba(200,200,200,.14);padding:1px 5px;border-radius:4px">WARN</b> <b>${esc(x.name)}</b>: ${esc(x.why || x.detail || "")}</li>`).join("");

      sEl.innerHTML = `
        <div class="row" style="gap:12px;margin-bottom:8px;padding:8px 12px;background:var(--surface2);border-radius:8px">
          <div><span class="sub">P0 (致命中断): </span><b style="color:${p0Color}">${c.p0}</b></div>
          <div><span class="sub">P1 (功能受损/漂移): </span><b style="color:${p1Color}">${c.p1}</b></div>
          <div><span class="sub">WARN: </span><b>${c.warn}</b></div>
          <div><span class="sub">PASS: </span><b style="color:var(--teal-text)">${c.pass} / ${c.total}</b></div>
        </div>
        ${(c.p0 > 0 || c.p1 > 0) ? `
          <ul style="margin:8px 0 0 16px;padding:0;font-size:12.5px">${p0List}${p1List}</ul>
        ` : `<div class="sub" style="color:var(--teal-text)">✔ 无 P0/P1 严重故障，系统核心运转正常。</div>`}
        ${c.warn > 0 ? `
          <details style="margin-top:8px"><summary class="sub" style="cursor:pointer">展开 ${c.warn} 项普通 WARN 预警项</summary>
            <ul style="margin:6px 0 0 16px;padding:0;font-size:12px">${warnList}</ul>
          </details>
        ` : ""}
      `;
    } catch (e) {
      sEl.innerHTML = `<div class="sub">诊断失败: ${esc(e.message)}</div>`;
    }
  }

  async function load() {
    loadSummary();
    const el = body();
    if (!el) return;
    try {
      // LS-083/084（v5.69）：统一 API helper 携带 token；items 字段前后端同一契约
      const j = await api("/api/doctor-history?limit=90");
      const hist = Array.isArray(j) ? j : (j.items || j.history || j.rows || []);
      if (sum()) {
        const st = (!Array.isArray(j) && j.stage) || null;
        const g = st ? ` · 成长阶段：${esc(st.name || st.stage || "")}` : "";
        sum().textContent = hist.length
          ? `最近 ${hist.length} 天有记录${g}`
          : "还没有体检记录";
      }
      if (!hist.length) {
        el.className = "empty";
        el.innerHTML = "还没有体检记录——跑一次 <code>brain.py doctor</code> 就有了。";
        return;
      }
      el.className = "";
      el.innerHTML = `<table class="tbl" style="width:100%"><thead><tr>
          <th>日期</th><th>PASS</th><th>WARN</th><th>FAIL</th><th>合计</th><th>占比</th>
        </tr></thead><tbody>${
        hist.slice(-30).map((d) => `<tr>
            <td>${esc(d.date)}</td>
            <td>${d.passes ?? d.pass ?? 0}</td>
            <td>${d.warns ?? d.warn ?? 0}</td>
            <td style="color:${(d.fails ?? d.fail ?? 0) > 0 ? "#e06c6c" : "inherit"}">${d.fails ?? d.fail ?? 0}</td>
            <td>${d.total ?? 0}</td>
            <td>${bar(d.passes ?? d.pass ?? 0, d.warns ?? d.warn ?? 0, d.fails ?? d.fail ?? 0)}</td>
          </tr>`).join("")
      }</tbody></table>`;
      loadedAt = Date.now();
    } catch (e) {
      el.className = "empty";
      el.textContent = "读取失败：" + (e && e.message ? e.message : e);
    }
  }

  document.addEventListener("click", (e) => {
    if (e.target && e.target.id === "dochealth-btn-rescan") {
      load();
      return;
    }
    const b = e.target && e.target.closest && e.target.closest('[data-tab="dochealth"]');
    if (!b) return;
    // 切 tab 的实际动作在 core.js 里同步完成，这里让出一次事件循环再渲染
    setTimeout(() => {
      if (Date.now() - loadedAt > 15000) load();
    }, 0);
  }, true);

  // 首次直接落在该页签（或刷新后浏览器恢复）也能加载
  if (document.readyState !== "loading") {
    if (location.hash === "#dochealth") load();
  }
})();
