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

  async function load() {
    const el = body();
    if (!el) return;
    try {
      const r = await fetch("/api/doctor-history?limit=90", { cache: "no-store" });
      const j = await r.json();
      const hist = Array.isArray(j) ? j : (j.history || j.rows || []);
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
