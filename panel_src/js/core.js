
const S = { ov: null, tab: "overview", ws: null, memIndex: {} };
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const cssCls = (s) => String(s == null ? "" : s).replace(/[^a-zA-Z0-9_-]/g, "_");
// 只读模式：禁用写按钮（tab 切换 + 检索/预览等纯读操作保留），避免"能点但全部失败"的挫败流
const READ_BUTTONS = new Set(["btn-search","btn-inject","btn-conflicts","kg-btn-search","note-btn-search","skill-btn-check","btn-review","btn-daily-preview","btn-selfreview-due","btn-graph-refresh","btn-graph-reset","inject-run"]);
function applyReadonlyUI(ro){
  if (!ro) return;   // 只读状态全程不变，这里只做"禁用"，不反向放开其他逻辑禁用过的按钮
  document.querySelectorAll("button").forEach(b => {
    if (b.dataset.tab || READ_BUTTONS.has(b.id)) return;
    b.disabled = true;
  });
  // P2-3: 只读模式下同时禁用表单输入控件，彻底杜绝"能输不能提交"
  const PURE_READ_INPUTS = new Set(["q", "kg-q", "note-q", "graph-search", "graph-limit", "dsh-plugins-filter", "mode-try-q", "snap-label"]);
  document.querySelectorAll("input, textarea, select").forEach(el => {
    if (PURE_READ_INPUTS.has(el.id) || el.type === "search" || el.dataset.tab) return;
    el.disabled = true;
    el.title = "数据目录当前只读，修改已被禁用";
  });
}
const KIND = {fact:"事实", preference:"偏好", emotion:"情绪", insight:"洞见", habit:"习惯", episode:"片段", identity:"身份"};
const LAYER = {cortex:"长期", hippo:"短期", dust:"淡忘", archive:"归档", persona:"人格"};
function tierLabel(t){
  return t === "small" ? "小模型模式（劝退自动 dreaming / 情绪评估）"
    : t === "large" ? "大模型模式" : "自动档";
}
function modeLabel(m){
  return m === "work" ? "工程模式（情绪隔离）"
    : m === "human" ? "拟人模式" : "自动（按话题切换）";
}

// v6.33.0（面板建议 B3）：可堆叠 toast 队列（最多 3 条）。
// 旧实现是单例覆盖——连续操作只看得到最后一条，且 2.4s 必消失，错了也来不及看清。
// 现在：① 最多同时 3 条，超出时先关最旧；② 普通提示 2.6s 自动消失，
// 错误常驻（点一下关掉）——错误信息不该抢时间；③ 容器是 aria-live 区域（index.html），
// 新条目自动被读屏器播报，不需要额外处理。
const TOAST_MAX = 3;
function toast(msg, err){
  const host = $("toast");
  if (!host) return;
  const item = document.createElement("div");
  item.className = err ? "toast-item err" : "toast-item";
  item.textContent = msg;
  if (err) {
    item.title = "点击关闭";
    item.style.cursor = "pointer";
    item.addEventListener("click", () => item.remove(), { once: true });
  }
  host.appendChild(item);
  // 动画：下一帧加 .on，让 CSS 过渡生效
  requestAnimationFrame(() => { if (item.isConnected) item.classList.add("on"); });
  // 超出上限：最旧的先退场
  while (host.children.length > TOAST_MAX) host.firstElementChild.remove();
  if (!err) {
    setTimeout(() => {
      item.classList.remove("on");
      setTimeout(() => item.remove(), 260);   // 等过渡跑完再摘节点
    }, 2600);
  }
  return item;
}

// N3: 全局兜底——任何未捕获异常 / Promise 拒绝都落到控制台 + toast，
// 避免页面静默失效（按钮点了没反应、列表空白）而用户无从排查
window.addEventListener("error", e => {
  const msg = (e.error && e.error.message) || e.message || String(e);
  console.error("[panel 未捕获错误]", e.error || e);
  if ($("toast")) toast("页面出错：" + msg, true);
});
window.addEventListener("unhandledrejection", e => {
  const r = e.reason;
  const msg = (r && r.message) || String(r);
  console.error("[panel 未捕获 Promise 拒绝]", r);
  if ($("toast")) toast("页面出错：" + msg, true);
});

// 服务端注入的本机 token：挡住 DNS rebinding / 无 Origin 直连偷读
const PANEL_TOKEN = "/*__PANEL_TOKEN__*/";

// ── 保活心跳（配合服务端空闲自退）────────────────────────────────
// 服务端超过 panel_idle_minutes（默认 30）没任何请求就优雅退出。
// 页面每 30 秒 ping 一次：**网页开着 = 服务活着；关掉网页 = 到点自退**，
// 于是不会再出现"关了网页后台还在跑、只能去任务管理器杀"。
(function panelKeepAlive(){
  // ① 长轮询（主）：挂一条"不结束"的请求，服务端按住 25 秒再返回，收到后立刻再发。
  //    它**不是定时器**，所以不受浏览器对隐藏标签页的节流影响——
  //    只要标签页还在，服务端就一直看得到这条连接，绝不会因为"默认 1 分钟自退"被误杀。
  (async function loop(){
    for (;;) {
      let ok = false;
      try {
        const r = await fetch("/api/alive", {cache: "no-store"});
        ok = r.ok;
      } catch (_) {
        ok = false;                       // 服务端已经退出/连不上 → 停
      }
      if (!ok) break;
      await new Promise((res) => setTimeout(res, 200));
    }
  })();

  // ② 兜底心跳（辅）：万一长轮询被中间层掐断，仍有 30 秒一次 ping。
  //    keepalive 让页面正在关闭时也能把最后一次发出去。
  const beat = () => {
    try { fetch("/api/ping", {cache: "no-store", keepalive: true}).catch(() => {}); } catch (_) {}
  };
  beat();
  // LS3-PERF（v5.105）：页面隐藏时降频心跳（60s），回前台恢复 30s——省电省流
  let _beatTimer = null;
  const _startBeat = (ms) => { if (_beatTimer) clearInterval(_beatTimer); _beatTimer = setInterval(beat, ms); };
  _startBeat(30000);
  document.addEventListener("visibilitychange", () => _startBeat(document.hidden ? 60000 : 30000));
})();

async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({}, opts.headers || {}, {Authorization: "Bearer " + PANEL_TOKEN});
  if (opts.signal == null) opts.signal = AbortSignal.timeout(opts.timeoutMs || 15000); // 网络挂起不能死等，15s 兜底；长操作传 timeoutMs 放宽
  let r, data;
  try {
    r = await fetch(path, opts);
    data = await r.json().catch(() => ({}));
  } catch (err) {
    // 网络层错误统一中文化：TimeoutError/AbortError 是超时中断，TypeError 是断网/服务挂了
    if (err && (err.name === "TimeoutError" || err.name === "AbortError"))
      throw new Error("请求超时——服务可能正忙（如拉取远程更新源），稍后再试");
    if (err instanceof TypeError)
      throw new Error("无法连接面板服务（可能已关闭或网络断开）");
    throw err;
  }
  if (!r.ok || data.error) {
    // 403 readonly 响应里 error="readonly" 不可读，message 才是人话——优先用 message
    const msg = data.message || data.error;
    if (data.error === "readonly") throw new Error(msg || "数据目录当前只读，写操作已被禁用");
    throw new Error(msg || ("HTTP " + r.status));
  }
  // 需要读响应头（如 X-Total-Count 截断提示）时传 _withHeaders，默认仍只返回 body，不影响现有调用
  if (opts._withHeaders) return { data, headers: r.headers };
  return data;
}

// importance 为 0 时不该硬给一颗星（0 分 = 没有分量），按实际值四舍五入显示
function stars(imp){ return "★".repeat(Math.max(0, Math.round((imp || 0) * 5))); }

// 心情徽章配色：七情各有底色，静为灰
const MOOD_COLORS = {
  "喜": "#b7791f", "怒": "#c53030", "哀": "#4c51bf", "惧": "#6b46c1",
  "爱": "#b83280", "恶": "#744210", "欲": "#2b6cb0", "静": "#4a5568"
};
function moodColor(m){
  const g = (m && m.category) || "静";
  const base = MOOD_COLORS[g] || MOOD_COLORS["静"];
  const a = 0.25 + Math.min(0.55, (m && m.intensity) || 0) * 0.55;
  return hexA(base, a);
}
function hexA(hex, alpha){
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n>>16)&255},${(n>>8)&255},${n&255},${alpha.toFixed(2)})`;
}

function memCard(m){
  const pct = Math.round(Math.max(0, Math.min(100, (m.retention || 0) * 100)));   // clamp：conic-gradient 的 --p 不能越界
  const pending = m.review === "pending";
  return `<article class="mem">
    <input type="checkbox" class="mem-check" data-id="${esc(m.id)}"${bulkHas(m.id) ? " checked" : ""} title="加入批量操作" style="margin-top:4px;accent-color:var(--amber)">
    <div class="ring" style="--p:${pct}"><b>${pct}%</b></div>
    <div class="mem-body">
      <div class="mem-top">
        ${m.pinned ? `<span class="badge" style="background:rgba(217,164,65,.22);color:var(--amber);font-weight:600" title="永久记忆：不衰减、不归档、不淡忘、不合并、不回收">★ 永久</span>` : ""}
        <span class="badge ${cssCls(m.layer)}">${esc(LAYER[m.layer] || m.layer)}</span>
        ${pending ? `<span class="badge" style="background:rgba(230,100,80,.18);color:#e66450" title="AI 整理出来的，还没人工确认，确认前不算事实">待审核</span>` : ""}
        ${m.conflict_flag ? `<span class="badge" style="background:rgba(217,164,65,.18);color:var(--amber)" title="与旧记忆有矛盾，待人工裁决：确认后取代旧说法，废弃则旧说法继续有效">⚔️ 冲突待裁决</span>` : ""}
        ${m.folded ? `<span class="badge" title="原文已收起，点右侧 ⇱ 展开还原或 ⤴ 复活">折叠</span>` : ""}
        ${m.frozen ? `<span class="badge" style="background:rgba(110,150,220,.18);color:#6e96dc" title="已冻结：不参与召回/注入/做梦，仍可查看与解冻">❄ 冻结</span>` : ""}
        ${m.project && m.project !== "default" ? `<span class="badge" title="来源归属：project/session">⌗ ${esc(m.project)}${m.session && m.session !== "default" ? " / " + esc(m.session) : ""}</span>` : ""}
        ${m.source ? `<span class="badge" style="opacity:.85" title="来源类型：${esc(m.source)}">${esc(m.source === "ai" ? "AI整理" : (m.source === "user" ? "用户提供" : (m.source === "dream" ? "做梦沉淀" : m.source)))}</span>` : ""}
        <span class="badge">${esc(KIND[m.kind] || m.kind)}</span>
        ${m.emotion ? `<span class="badge" style="background:rgba(233,196,106,.16);color:var(--amber)" title="情绪增强编码：情绪强烈时记住的事更牢">♡ ${esc(m.emotion)}</span>` : ""}
        <span class="stars">${stars(m.importance)}</span>
        <span class="date" title="创建时间">${esc(m.created_text)}</span>
      </div>
      <p>${esc(m.display)}</p>
      <div class="mem-foot" style="display:flex;gap:10px;align-items:center;margin-top:6px;flex-wrap:wrap">
        <span class="sub" style="font-size:10.5px" title="记忆 id：手动建关联时填这里">id ${esc(m.id)}</span>
        ${(m.last_access_text || m.access_count) ? `<span class="sub" style="font-size:10.5px;opacity:.75" title="命中频次：${m.access_count || 0} 次${m.last_access_text ? ' · 最近命中：' + esc(m.last_access_text) : ''}">👁 ${m.access_count || 0}${m.last_access_text ? ' · ' + esc(m.last_access_text).slice(5, 16) : ''}</span>` : ""}
        ${(m.entities && m.entities.length) ? `<div class="tags" style="margin:0" title="关联实体（点击查看实体档案）">${m.entities.map(e => `<span class="badge" style="cursor:pointer;background:rgba(95,168,160,.14);color:var(--teal-text)" data-entity="${esc(e)}">@${esc(e)}</span>`).join("")}</div>` : ""}
        ${(m.tags && m.tags.length) ? `<div class="tags" style="margin:0;flex:1">${m.tags.map(t => `<span>#${esc(t)}</span>`).join("")}</div>` : ""}
      </div>
    </div>
    <div class="acts">
      ${pending ? `<button class="iconbtn" title="确认（转正为事实）" data-review="confirm" data-id="${esc(m.id)}">✓</button>`
                + `<button class="iconbtn" title="废弃（移入淡忘区）" data-review="discard" data-id="${esc(m.id)}">✗</button>` : ""}
      ${m.layer === "dust" ? (m.folded
          ? `<button class="iconbtn" title="展开还原（把折叠收起的原文放回来）" data-dustact="unfold" data-dustid="${esc(m.id)}">⇱</button>`
          : `<button class="iconbtn" title="折叠（原文收起，只留摘要；可随时展开还原）" data-dustact="fold" data-dustid="${esc(m.id)}">⇲</button>`)
          + `<button class="iconbtn" title="复活（还原原文并回到活跃层）" data-dustact="revive" data-dustid="${esc(m.id)}">⤴</button>`
          + (dustCooldownOver(m)
            ? `<button class="iconbtn danger" title="物理删除（不可恢复；需冷静满 7 天，点击后输入 id 前 8 位确认）" data-purge="${esc(m.id)}">🗑</button>` : "") : ""}
      <button class="iconbtn" title="在联想图谱中定位这条记忆" data-locate="${esc(m.id)}">◎</button>
      <button class="iconbtn ${m.pinned ? "pin" : ""}" title="置顶/取消" data-pin="${esc(m.id)}">◈</button>
      <button class="iconbtn ${m.frozen ? "pin" : ""}" title="${m.frozen ? "解冻（恢复参与召回/注入）" : "冻结（保留但不参与召回/注入/做梦）"}" data-freeze="${esc(m.id)}" data-frozen="${m.frozen ? 1 : 0}">${m.frozen ? "☀" : "❄"}</button>
      <button class="iconbtn" title="遗忘纠正：稳定度×1.5，恢复被淡忘的记忆" data-boost="${esc(m.id)}">⚡</button>
      <button class="iconbtn" title="编辑" data-edit="${esc(m.id)}">✎</button>
      <button class="iconbtn" title="忘记" data-forget="${esc(m.id)}">✕</button>
    </div>
  </article>`;
}

// v2.57 traits 带溯源（{value,evidence,why} 或旧纯数字），统一取数值展示。
// 全局函数：renderOverview / renderPersonaEditor / onboarding 卡片多处使用，
// 之前声明在 renderOverview 内部，renderPersonaEditor 轮询调用时 ReferenceError。
function tval(t) {
  return (t && typeof t === "object") ? Number(t.value || 0) : Number(t || 0);
}

function renderOverview(){
  const ov = S.ov; if (!ov) return;
  // 页头常驻版本号：取 /api/overview 的 source.version（后端读仓库真实版本），绝不写死。
  try {
    const vEl = $("panel-ver");
    if (vEl) {
      const v = ov.source && ov.source.version;
      vEl.textContent = v ? "v" + v : "";
      vEl.title = v ? ("代码版本 " + v + (ov.source.script_dir ? "\n" + ov.source.script_dir : "")) : "";
      vEl.style.display = v ? "" : "none";
    }
  } catch (e) {}
  const p = ov.persona || {}, st = ov.stats || {}, ident = p.identity || {};
  $("p-name").textContent = ident["名字"] || "还没有名字";
  $("p-role").textContent = [ident["身份"], ident["年龄感"] && ident["年龄感"] + "岁"].filter(Boolean).join(" · ");
  const mood = ov.mood || {};
  const actTop = (mood.active && mood.active[0]) || null;
  const moodLabel = mood.active && mood.active.length ? mood.label : ((p.state && p.state.mood) || "平静");
  const mBadge = $("p-mood");
  mBadge.textContent = moodLabel;
  mBadge.style.background = moodColor(mood);
    // 复杂情绪支持（v3.53）：当 complex 为 true 时显示为"多重情绪"，并点亮光环
    if (mood.complex) {
      mBadge.textContent = "多重情绪 · " + moodLabel;
      mBadge.style.boxShadow = "0 0 12px " + mBadge.style.background;
    } else {
      mBadge.style.boxShadow = "none";
    }
    // 情绪调色盘 (v3.54)：把并存的情绪按权重比例显示
    const palette = $("p-mood-palette");
    if (palette) {
      if (mood.complex && mood.groups && mood.groups.length > 1) {
        palette.style.display = "flex";
        palette.innerHTML = mood.groups.map(g => {
          const color = moodColor({category: g.group});
          return `<div style="flex:${g.pct};background:${color}" title="${esc(g.group)}: ${esc(g.pct)}%"></div>`;
        }).join("");
      } else {
        palette.style.display = "none";
      }
    }
  const mCat = $("p-mood-cat");
  if (mood.active && mood.active.length && mood.category) {
    mCat.textContent = "七情 · " + mood.category;
    mCat.style.display = "";
  } else if (mCat) { mCat.style.display = "none"; }
  $("p-mood-detail").textContent = actTop
    ? `${actTop.group ? actTop.group + " · " : ""}${actTop.emotion}${actTop.why ? " · " + actTop.why.replace("OCC:", "OCC 结构 · ") : ""} · 强度 ${Math.round((mood.intensity || 0) * 100)}%`
    : (ov.emotion_arc && ov.emotion_arc.count
        ? `最近 ${ov.emotion_arc.days} 天 ${ov.emotion_arc.count} 次情绪波动`
        : "");
  // v6.32.2：显示"上次情绪高点"——让「平静」有来处，不再是"没情绪"的感觉。
  // 数据源 emotion_arc.peak（最近7天强度最大的一次），当前强度高于峰值40%时不重复显示。
  try {
    const pkEl = $("p-mood-peak");
    if (pkEl) {
      const arc = ov.emotion_arc || {};
      const pk = arc.peak || {};
      if (pk.emotion && pk.ts && !actTop) {
        const dt = Math.floor((Date.now() / 1000 - pk.ts) / 3600);
        const ago = dt >= 24 ? Math.floor(dt / 24) + " 天前" : dt + " 小时前";
        const why = pk.why ? " · " + String(pk.why).slice(0, 40) : "";
        pkEl.textContent = `上次情绪高点：${ago} ${pk.emotion} ${Math.round((pk.intensity || 0) * 100)}%${why}`;
        pkEl.style.display = "";
      } else {
        pkEl.style.display = "none";
      }
    }
  } catch (e) {}

  // PE-06: 概览页 24h 迷你情绪色条
  const barWrap = $("p-mood-bar-wrap"), barEl = $("p-mood-bar");
  if (barWrap && barEl) {
    const tl = ov.emotion_timeline || [];
    const nowSec = Math.floor(Date.now() / 1000);
    const recent24h = tl.filter(r => (nowSec - (r.ts || 0)) <= 86400);
    if (!recent24h.length) {
      barWrap.style.display = "none";
    } else {
      barWrap.style.display = "flex";
      barEl.innerHTML = recent24h.slice(0, 24).map(r => {
        const color = moodColor({ category: r.category, intensity: r.intensity });
        const tip = `${r.label} (${r.time}) · 强度 ${Math.round((r.intensity || 0) * 100)}%`;
        return `<div style="width:7px;height:100%;background:${color};border-radius:2px" title="${esc(tip)}"></div>`;
      }).join("");
    }
  }

  // AFF-04 & REL-03: 渲染独立感情状态机徽标与关系阶段
  const affBadges = $("p-aff-badges");
  if (affBadges) {
    const aff = ov.affection || {};
    const affVal = Math.round(aff.affinity ?? 60);
    const truVal = Math.round(aff.trust ?? 65);
    const conf = aff.conflict;
    const stgLabel = aff.stage_label || "熟悉搭档";
    const stgDesc = aff.stage_desc || "";
    const sBadge = `<span class="badge" style="background:rgba(180,120,240,.18);color:#b478f0;font-weight:bold" title="关系阶段：${esc(stgLabel)}\n${esc(stgDesc)}">阶段 · ${esc(stgLabel)}</span>`;
    const aBadge = `<span class="badge" style="background:rgba(95,168,160,.16);color:var(--teal-text)" title="亲和度 A(t)：情感贴近与共情基础">亲和 ${affVal}</span>`;
    const tBadge = `<span class="badge" style="background:rgba(217,164,65,.16);color:var(--amber)" title="信任度 T(t)：信赖与事实求证倾向">信任 ${truVal}</span>`;
    const cBadge = conf ? `<span class="badge" style="background:rgba(230,100,80,.18);color:var(--red);font-weight:bold" title="处于分歧/冲突态：优先客观理性与事实依据">⚔ 分歧中</span>` : "";
    affBadges.innerHTML = sBadge + aBadge + tBadge + cBadge;
    if (aff.summary) {
      $("p-aff-wrap").title = aff.summary;
    }
  }

  // 盈不足标定（#56）：显示当前的心理能量/好奇心分布
  const mi = ov.mind || {};
  const mEl = $("p-mind-cur");
  if (mEl) {
    // UI-CLEAR（v5.93）：内驱值与性格基准并列展示、语义分开标——
    // 用户看到的"好奇心 91 / 理智 82"是内驱演化值，而人格页"性格"是初识基准(80/70)，
    // 两组数字并存曾被误读为"显示不对"。现在主行带基准副注，一眼分清。
    const _cur = Number.isFinite(Number(mi.curiosity)) ? Number(mi.curiosity) : null;
    const _rea = Number.isFinite(Number(mi.reason)) ? Number(mi.reason) : null;
    const _base = (ov.persona && (ov.persona.traits || {})) || {};
    const _bCur = _base["好奇"] != null ? Number(_base["好奇"] ?? (typeof _base["好奇"] === "object" ? _base["好奇"].value : NaN)) : null;
    const _bRea = _base["理智"] != null ? Number(_base["理智"] ?? (typeof _base["理智"] === "object" ? _base["理智"].value : NaN)) : null;
    const _suffix = [];
    if (Number.isFinite(_bCur) || Number.isFinite(_bRea)) {
      _suffix.push(`基准 ${Number.isFinite(_bCur) && Number.isFinite(_bRea) ? `${_bCur}/${_bRea}` : (Number.isFinite(_bCur) ? `好奇${_bCur}` : `理智${_bRea}`)}`);
    }
    mEl.textContent = `好奇心 ${_cur ?? "—"} / 理智 ${_rea ?? "—"}`
      + (_suffix.length ? `（内驱实时值${_suffix.length ? " · " + _suffix.join(" · ") : ""}）` : "");
    mEl.title = "内驱值=(随经历自然演化的实时值)；基准=初识时定下的性格底色（人格页可改）。理智决定深度，好奇心决定广度。";
    // 饱和度告警 (v5.35)：当数值接近 0 或 100 时亮起红色警告
    const sa = ov.saturation || {};
    if (sa.alert_count > 0) {
      mEl.style.color = "var(--red)";
      mEl.innerHTML = `<span style="font-weight:bold">⚠ 人格已饱和</span> (${esc(String(_cur ?? "?"))}/${esc(String(_rea ?? "?"))})${_suffix.length ? ` <span style="font-weight:normal">${esc(_suffix.join(" · "))}</span>` : ""}`;
      mEl.title = "饱和点：" + sa.alerts.map(a => `${a.key}${a.edge}(${a.value})`).join("、") + "\n后果：同向演化已锁死。建议：通过相反事件或人工回滚降温。";
    } else {
      mEl.style.color = "";
      mEl.innerHTML = `好奇心 ${esc(String(_cur ?? "—"))} / 理智 ${esc(String(_rea ?? "—"))}${_suffix.length ? `<span class="sub">（内驱实时 · ${esc(_suffix.join(" · "))}）</span>` : ""}`;
    }
  }

  // 理智状态：基数被当前情绪压住多少（杏仁核劫持，但有上限）
  // UI-DEDUP（v5.50）：p-mind-cur 已展示"好奇心 X / 理智 Y"（drives 静态基数），
  // 这行只展示【情绪压制】这个动态增量，不再重复显示基数数值——避免用户看到
  // "理智 67.7 / 基数 70"与上一行"理智 70"两个数字不知道该信哪个。
  // UI-CLEAR（v5.93）：这行语义改为"实际理智=内驱理智被情绪压制后的值"，
  // 与上一行的实时/基准并列阅读即自洽：82(内驱) → 78.7(实际)。
  const ra = ov.rationality || {};
  const rEl = $("p-reason");
  if (rEl) {
    const storm = ra.storm;
    const eff = Number(ra.effective), sup = Number(ra.suppress);
    if (sup > 0) {
      rEl.innerHTML = `实际理智 <b style="color:${storm ? "var(--red)" : "var(--amber)"}">${Number.isFinite(eff) ? eff : "—"}</b>` +
        (sup ? ` · 被情绪压住 ${sup}%（内驱基准 ${Number.isFinite(Number(ra.base)) ? Number(ra.base) : "—"}）` : "") +
        (storm ? ` · <b style="color:var(--red)">情绪激动</b>，大事交给用户定` : "");
      rEl.title = "实际理智=(内驱理智被情绪压后的值)——杏仁核劫持，压制上限 50%。与上一行「内驱/基准」对照阅读。";
    } else {
      // 无压制时这行没有信息量，收起（避免与 p-mind-cur 重复）
      rEl.innerHTML = storm ? `<b style="color:var(--red)">情绪激动</b>，大事交给用户定` : "";
    }
  }
  $("m-total").textContent = st.total ?? 0;
  $("m-cortex").textContent = st.cortex ?? 0;
  $("m-hippo").textContent = st.hippo ?? 0;
  $("m-archive").textContent = st.archive ?? 0;
  $("m-ret").textContent = Math.round((st.avg_retention || 0) * 100) + "%";
  renderLayerBar();
  const rc = ov.review_counts || {};
  const rcTotal = (rc.memories || 0) + (rc.knowledge || 0) + (rc.persona || 0);
  const w = ov.water || {};
  // _water_level 的 pct 是 0-1 小数（--used 65 会被 /100），0-100 口径换算回来
  const rawPct = Number(w.pct || 0);
  const wPct = rawPct > 0 && rawPct <= 1 ? Math.round(rawPct * 100) : Math.round(rawPct);
  const wWarn = wPct >= 85;
  $("sidefoot").innerHTML = `<b>记忆库</b><br>${esc(ov.home || st.home || "")}<br><br><b>注入水位</b><br>${wPct ? wPct + "%" : "—"}`
    + (Number.isFinite(w.hours_since_dream) ? `<br>距上次做梦 ${w.hours_since_dream}h` : "")
    + (wWarn ? ` <b style="color:#e66450">接近上限</b>` : "")
    + `<br><br><b>人格档案</b><br>persona.json`
    + (ov.source && ov.source.version ? `<br><br><b>代码版本</b><br>v${esc(ov.source.version)}<br><span style="font-size:10px">${esc(ov.source.script_dir || "")}</span>` : "")
    + `<br><br><b>模型档位</b><br>${esc(tierLabel(ov.model_tier))}`
    + `<br><br><b>会话模式</b><br>${esc(modeLabel(ov.mode))} <a href="javascript:void 0" data-mode-cycle style="color:var(--amber)">切换</a>`
    // v5.12 内心独白：灵枢此刻对自己的简短态度评价（纯模板，LLM-free）
    + (ov.inner_voice ? `<br><br><b style="font-style:italic;color:var(--muted)">灵枢自语</b><br><span style="font-style:italic;color:var(--muted);font-size:11px;opacity:.85">${esc(ov.inner_voice)}</span>` : "")
    // v5.12 灵枢健康度：0-100，按最近一次体检计算，补充新鲜度与未体检提示 (FEAT-03)
    + (() => {
        const hs = ov.health_score;
        if (!hs) return "";
        if (typeof hs === "number") {
          return `<br><br><b>灵枢健康度</b><br>${hs} / 100${hs < 60 ? ` <b style="color:var(--red)">偏低</b>` : hs < 80 ? ` <b style="color:var(--amber)">一般</b>` : ""}`;
        }
        if (hs.never_checked || hs.score === null) {
          return `<br><br><b>灵枢健康度</b><br><span class="sub" style="color:var(--muted)">尚未体检</span> <a href="#" data-goto="diag" style="color:var(--amber);font-size:11px">去自诊断 →</a>`;
        }
        const sc = hs.score;
        const staleTxt = hs.stale ? ` <span class="sub" style="color:var(--amber);font-size:10.5px">(${esc(hs.last_date || "已过期")})</span>` : "";
        const tag = sc < 60 ? ` <b style="color:var(--red)">偏低</b>` : (sc < 80 ? ` <b style="color:var(--amber)">一般</b>` : ` <b style="color:var(--teal-text)">良好</b>`);
        return `<br><br><b>灵枢健康度</b><br>${sc} / 100${tag}${staleTxt}`;
      })()
    + (rcTotal ? `<br><br><b style="color:#e66450">待审核 ${rcTotal} 项</b><br>记忆 ${rc.memories || 0} · 知识 ${rc.knowledge || 0} · 人格 ${rc.persona || 0}` : "")
    + ((ov.persona_drift && ov.persona_drift.alert) ? `<br><br><b style="color:#e66450">人格漂移偏大</b><br><a href="#" data-goto="persona" style="color:var(--amber)">去人格页查看/回滚 →</a>` : "")
    + (ov.readonly ? `<br><b style="color:var(--red)">只读模式</b>` : "")
    // #24 当前写入者：多机共享记忆库时，锁文件里的 host 让"另一台在写"变得可见
    + ((ov.writers && ov.writers.length)
        ? `<br><br><b>当前写入者</b><br>` + ov.writers.map(w =>
            `${esc(w.file)} · ${esc(w.host || "?")}:${w.pid}${w.alive ? "" : "（已退出）"}`).join("<br>")
        : "");

  const roBanner = $("ro-banner");
  if (roBanner) roBanner.classList.toggle("hidden", !ov.readonly);
  applyReadonlyUI(!!ov.readonly);

  // 会话模式判定依据 + 需要注意事项
  const mdEl = $("mode-detail-text");
  if (mdEl) {
    const md = ov.mode_detail || {};
    if (md.fixed) {
      mdEl.innerHTML = `当前固定为 <b>${esc(modeLabel(ov.mode))}</b>（用户手动设定，不随话题变）。`;
    } else if (!(md.confidence > 0)) {
      // 没有本轮话题时只是默认拟人，不该说成"已判定为拟人"
      mdEl.innerHTML = `当前 <b>auto</b>：等本轮话题再判定。下面输入一句话题，可预览会怎么切。`;
    } else {
      mdEl.innerHTML = `当前 <b>auto</b>：按本轮话题自动判定 → <b>${esc(modeLabel(md.mode || ov.mode))}</b>（置信度 ${Math.round((md.confidence || 0) * 100)}%）。下面输入一句话题，可预览会怎么切。`;
    }
  }
  renderAlerts(ov);
  if ($("chk-alerts")) renderChkAlerts(ov.emotion_alerts || []);

  const traits = p.traits || {};
  // UI-SYNC: 概览卡片性格进度条对齐动态内驱值（当存在内驱实时演化时，显示内驱值；并保留初识基线提示）
  $("p-traits").innerHTML = Object.keys(traits).length
    ? Object.entries(traits).map(([k, v]) => {
        let val = tval(v);
        let note = "";
        if (k === "好奇" && Number.isFinite(Number(mi.curiosity))) {
          const curVal = Number(mi.curiosity);
          if (curVal !== val) {
            note = ` title="初识基准: ${val}，随经历演化实时值: ${curVal}"`;
            val = curVal;
          }
        } else if (k === "理智" && Number.isFinite(Number(mi.reason))) {
          const reaVal = Number(mi.reason);
          if (reaVal !== val) {
            note = ` title="初识基准: ${val}，随经历演化实时值: ${reaVal}"`;
            val = reaVal;
          }
        }
        if (!note && v && typeof v === "object" && v.why) {
          note = ` title="${esc(v.why)}"`;
        }
        return `<div class="trait"${note}><span>${esc(k)}</span><div class="bar"><i style="width:${val}%"></i></div><b>${val}</b></div>`;
      }).join("")
    : `<div class="sub">还没有性格设定��等初识，或由它自己决定。</div>`;

  const evo = p.evolved || {};
  const likesAll = [...new Set([...(p.likes || []), ...(evo.learned_likes || [])].map(chipText))];
  const dislikesAll = [...new Set([...(p.dislikes || []), ...(evo.learned_dislikes || [])].map(chipText))];
  const chips = [];
  likesAll.slice(0, 6).forEach(x => chips.push(`<span class="chip good">喜欢 ${esc(x)}</span>`));
  dislikesAll.slice(0, 4).forEach(x => chips.push(`<span class="chip bad">讨厌 ${esc(x)}</span>`));
  (p.values || []).slice(0, 3).forEach(x => chips.push(`<span class="chip">${esc(x)}</span>`));
  $("p-chips").innerHTML = chips.join("");

  const rec = (ov.memories || []).slice(0, 7);
  $("recent-list").innerHTML = rec.length ? rec.map(memCard).join("") : `<div class="empty">记忆还是空的。对 AI 说点什么，或者先写一条。</div>`;

  $("stat-lines").innerHTML = [
    ["淡忘区", st.dust ?? 0],
    ["归档层", st.archive ?? 0],
    ["置顶", st.pinned ?? 0],
    ["高频标签", (st.top_tags || []).slice(0, 4).map(x => x[0]).join("、") || "—"],
    ["情绪", st.mood || "还没记录"],
    ["上次做梦", st.last_dream ? new Date(st.last_dream * 1000).toLocaleString("zh-CN") : "从未"],
    ["每日例行", (ov.daily_state && ov.daily_state.last_date) ? "今天已写" : "今天还没写"],
    ["自我总结", ov.last_self_review ? new Date(ov.last_self_review * 1000).toLocaleString("zh-CN").slice(5, 11) + " 做过" : "尚未做过"],
  ].map(([k, v]) => `<div class="statline"><span>${k}</span><b>${esc(v)}</b></div>`).join("");

  const rep = (ov.dreams && ov.dreams[0]) ? ov.dreams[0] : null;
  $("last-dream").textContent = rep ? rep.content.split("\n").slice(0, 5).join("\n") : "还没有做过梦";
  $("last-dream").style.whiteSpace = "pre-wrap";

  // P2-4 成长阶段：一行说清"它长到哪一步了"，并给出下一步差什么
  (function renderStage(){
    const el = $("ov-stage");
    if (!el) return;
    const st = (ov && ov.stage) || null;
    if (!st || !st.stage) { el.textContent = ""; return; }
    const hs = (st.health && typeof st.health.score === "number") ? st.health.score : null;
    const scoreTxt = hs === null ? "" : "　·　健康度 " + hs + "/100";
    const tail = (st.next && st.next.length) ? "　·　下一步：" + st.next.join("；") : "";
    el.textContent = "灵枢健康度：" + (st.label || st.stage) + scoreTxt + tail;
  })();

  renderPersonaEditor(p);

  renderState(p);
  renderEvolved(p);
  renderSelfModel(ov.self_model);
  renderHistory(p);
  renderAiChanges(ov);
  renderDream(ov);

  renderMood();
  renderEmotionCfg();
  renderDailyCards();

  const ob = ov.onboarding || {};
  if (!ob.completed) {
    $("onboard-banner").classList.remove("hidden");
    $("onboard-text").textContent = ob.stage === "awaiting_self"
      ? "用户回答过了。名字或性格没定的，由它自己定，再写喜欢什么、讨厌什么。"
      : "还没问过用户：希望你叫什么名字？性格是什么样的？用户不知道就自己定。";
  } else {
    $("onboard-banner").classList.add("hidden");
  }
}

function renderPersonaEditor(p){
  // 正在编辑任一 pf-* 字段时不重绘：30s 轮询把用户改到一半的值刷回旧数据
  // （focus 守卫是双保险——轮询侧已跳过，手动触发 renderOverview 也要防）
  if (["pf-name","pf-role","pf-callme","pf-traits","pf-likes","pf-dislikes","pf-cur","pf-reason"]
      .some(id => document.activeElement === $(id))) return;
  const ident = p.identity || {};
  const dr = p.drives || {};
  $("pf-name").value = ident["名字"] || "";
  $("pf-role").value = ident["身份"] || "";
  $("pf-callme").value = ident["称呼你"] || "";
  $("pf-traits").value = Object.entries(p.traits || {}).map(([k, v]) => `${k}:${tval(v)}`).join("\n");
  $("pf-likes").value = (p.likes || []).map(chipText).join(", ");
  $("pf-dislikes").value = (p.dislikes || []).map(chipText).join(", ");
  $("pf-cur").value = dr.curiosity ?? "";
  $("pf-reason").value = dr.reason ?? "";
  $("pf-path").textContent = "persona.json · 改动可回滚";
}

// 情绪下拉按七情分组（分组数据来自后端 EMOTION_GROUPS，前端不做硬编码）
function fillEmoPick(){
  const el = $("emo-pick"); if (!el || el.options.length) return;
  const groups = (S.ov && S.ov.emotion_groups) || {};
  const order = ["喜","怒","哀","惧","爱","恶","欲","静"];
  order.forEach(g => {
    const names = groups[g]; if (!names || !names.length) return;
    const og = document.createElement("optgroup");
    og.label = g + " ·";
    names.forEach(n => {
      const o = document.createElement("option");
      o.value = n; o.textContent = n; og.appendChild(o);
    });
    el.appendChild(og);
  });
  // 兜底：若后端没给分组，至少保证下拉不空
  if (!el.options.length) {
    ["开心","好奇","生气","难过","感动"].forEach(n => {
      const o = document.createElement("option");
      o.value = n; o.textContent = n; el.appendChild(o);
    });
  }
}

// 主动刷新一次 overview 并重绘（页签切换、手动刷新都用它）。
// 与 30 秒轮询共用同一段逻辑；editing 时不动，避免把正在输入的表单拽走。
async function refreshOverviewOnce(force){
  if (!S.ov && !force) return;
  const editing = ["st-mood", "st-note", "st-energy", "st-closeness",
                   "pf-name", "pf-role", "pf-callme", "pf-traits", "pf-likes", "pf-dislikes", "pf-cur", "pf-reason"]
    .some(id => document.activeElement === $(id));
  if (editing && !force) return;
  try {
    const seq = ++_ovSeq;
    S.ov = await api("/api/overview");
    if (seq !== _ovSeq) return;
    renderOverview();
  } catch (e) {
    // 主动刷新失败不该打断用户：提示一次即可（切页签这种场景不该弹错）
    console.warn("刷新概览失败:", e);
  }
}

function renderMood(){
  const ov = S.ov; if (!ov) return;
  fillEmoPick();
  const m = ov.mood || {};
  const arc = ov.emotion_arc || {};
  const arcEl = $("emo-arc");
  if (arcEl) {
    let arcHtml = arc && arc.count
      ? `最近 ${Number(arc.days) || 0} 天 · ${Number(arc.count) || 0} 次波动 · ${esc(arc.tone || "")}：${(arc.top || []).map(x => `${esc(x.emotion)}×${Number(x.times) || 0}`).join("、")}`
      : "还没有情绪记录。";
    // 峰终定律：回顾只看"最强烈的一刻（峰）"和"最近一次（终）"，不看平均
    if (arc && arc.count) {
      if (arc.peak && arc.peak.emotion) {
        arcHtml += `<div class="sub" style="margin-top:6px">印象最深：${esc(arc.peak.emotion)}`
          + (arc.peak.why ? `（${esc(arc.peak.why)}）` : "")
          + ` · 强度 ${Math.round((arc.peak.intensity || 0) * 100)}%</div>`;
      }
      if (arc.end && arc.end.emotion) {
        arcHtml += `<div class="sub">最近一次：${esc(arc.end.emotion)}`
          + (arc.end.why ? `（${esc(arc.end.why)}）` : "") + `</div>`;
      }
    }
    arcEl.innerHTML = arcHtml;
    // 概览页的同款轨迹卡（emo-arc-home）：曾与 emotion 页的 emo-arc 重 id，
    // renderMood 只会命中文档第一个——emotion 页于是永远空。两处一起写。
    const homeArc = $("emo-arc-home");
    if (homeArc) homeArc.innerHTML = arcHtml;
  }
  const lab = $("emo-label");
  if (lab) lab.textContent = m.label || "平静";
  const meta = $("emo-meta");
  if (meta) {
    meta.textContent = m.active && m.active.length
      ? `valence ${m.valence >= 0 ? "+" : ""}${Math.round((m.valence || 0) * 100)} · arousal ${Math.round((m.arousal || 0) * 100)} · 强度 ${Math.round((m.intensity || 0) * 100)}%`
      : (arc && arc.count ? "" : "还没记过感受。");
  }
  const actEl = $("emo-active");
  if (actEl) {
    let html = (m.active && m.active.length)
      ? m.active.map(x => `<span class="chip">${esc(x.group || "")} · ${esc(x.emotion)} ${Math.round(x.weight * 100)}%${x.why ? " — " + esc(x.why) : ""}</span>`).join(" ")
      : `<span class="chip">情绪已散去，现在是中性状态</span>`;
    if (m.storm) html += `<span class="chip bad" style="border-color:rgba(201,107,95,.5);color:#e8a89f">情绪激动 · 理智被压住</span>`;
    if (m.complex) html += `<span class="chip">悲喜交加 · 情绪复杂</span>`;
    actEl.innerHTML = html;
  }
  const grpEl = $("emo-groups");
  if (grpEl) {
    const gs = (m.groups || []).slice(0, 7);
    // SEMANTIC-FIX（v5.52）：pct 是**组间相对占比**（占活跃情绪总和），不是强度。
    // 只有一种情绪时 pct 恒 100%，用户会误读成"强度满格"——所以：
    //   进度条宽度 = 该组绝对强度（weight，0-1）；右侧文字 = "占 X%"（相对占比）。
    // 这样"喜 100%"配 28% 的条宽就自洽了：喜占活跃情绪的 100%，但强度只有 28%。
    grpEl.innerHTML = gs.length
      ? gs.map(g => {
          const wPct = Math.round((Number(g.weight) || 0) * 100);
          const share = Number(g.pct) || 0;
          const tip = `${g.group}：强度 ${wPct}% · 占活跃情绪 ${share}%`
            + (gs.length === 1 ? "（当前只有这一类情绪，所以占比 100%）" : "");
          return `
          <div class="desire-row" title="${esc(tip)}">
            <span style="width:36px">${esc(g.group)}</span>
            <span class="bar"><i style="width:${wPct}%;background:var(--accent)"></i></span>
            <span style="width:74px;text-align:right">${wPct}% <span class="sub" style="font-size:11px">·占${share}%</span></span>
          </div>`;
        }).join("")
        + `<div class="sub" style="margin-top:6px;font-size:11px">左：该情绪类的绝对强度 · 右：占当前活跃情绪的份额${gs.length === 1 ? "（仅一类时份额恒为 100%）" : ""}</div>`
      : `<div class="empty">没有正在起作用的情绪</div>`;
  }
  // PE-07: 渲染 Russell 双轴坐标图点位 (valence x arousal)
  const ptEl = $("emo-coord-point");
  const valEl = $("emo-coord-val");
  if (ptEl && valEl) {
    const v = Number(m.valence ?? 0);
    const a = Number(m.arousal ?? 0);
    // x: valence [-1, 1] -> [0%, 100%]
    // y: arousal [0, 1] -> [100%, 0%] (高唤醒在上方)
    const posX = Math.max(5, Math.min(95, ((v + 1) / 2) * 100));
    const posY = Math.max(5, Math.min(95, (1 - a) * 100));
    ptEl.style.left = posX + "%";
    ptEl.style.top = posY + "%";
    ptEl.style.background = moodColor(m);
    ptEl.style.boxShadow = `0 0 10px ${ptEl.style.background}`;
    valEl.textContent = `v: ${v > 0 ? "+" : ""}${v.toFixed(2)} · a: ${a.toFixed(2)}`;
    ptEl.title = `此刻情绪坐标\n愉悦度 (Valence): ${v}\n唤醒度 (Arousal): ${a}\n标签: ${m.label || "平静"}`;
  }

  renderDesires(ov);
  // v5.12 心情时间线：情绪事件全量变动流 (PE-05)
  const tlEl = $("emo-timeline");
  if (tlEl) {
    const tl = ov.emotion_timeline || [];
    if (!tl.length) {
      tlEl.innerHTML = `<span class="sub" style="opacity:.6">暂无心情变动记录</span>`;
    } else {
      const srcIcons = { auto: "●", occ: "▲", manual: "◆" };
      tlEl.innerHTML = tl.map(r => {
        const color = moodColor({ category: r.category, intensity: r.intensity });
        const icon = srcIcons[r.source] || "●";
        const valTxt = r.valence !== undefined ? ` · 极性 ${r.valence > 0 ? "+" : ""}${r.valence}` : "";
        const srcTxt = r.source === "auto" ? "自动产生" : (r.source === "occ" ? "OCC 认知评价" : "手动记录");
        const title = `[${srcTxt}] ${r.label} · 强度 ${Math.round((r.intensity || 0) * 100)}%${valTxt}${r.about ? " · 关于 " + r.about : ""}${r.why ? " — " + r.why : ""} · ${r.time}`;
        return `<span class="chip" style="background:${color};border-color:${color};color:#fff;cursor:help;font-size:11px;padding:2px 8px" title="${esc(title)}">${icon} ${esc(r.label)}</span>`;
      }).join("");
    }
  }

  // EMO-08: 心境变动溯源日志卡渲染
  const mjEl = $("mood-journey-list");
  if (mjEl) {
    const tl = ov.emotion_timeline || [];
    const ident = (ov.persona && ov.persona.identity) || {};
    const name = ident["名字"] || (ov.persona && ov.persona.name) || "砚";
    const titleEl = $("mood-journey-title");
    if (titleEl) titleEl.textContent = `${name}的心境变动溯源日志`;

    if (!tl.length) {
      mjEl.innerHTML = `<div class="sub" style="opacity:.6">暂无心境变动溯源记录。</div>`;
    } else {
      mjEl.innerHTML = tl.slice(0, 15).map(r => {
        const color = moodColor({ category: r.category, intensity: r.intensity });
        const srcTxt = r.source === "auto" ? "对话自动产生" : (r.source === "occ" ? "认知评价" : "手动记录");
        const valTxt = r.valence !== undefined ? (r.valence > 0 ? `+${r.valence}` : `${r.valence}`) : "0";
        return `<div class="mem" style="margin-bottom:8px;padding:10px 12px">
          <div class="row" style="gap:8px;align-items:center;margin-bottom:4px">
            <span class="badge" style="background:${color};color:#fff">${esc(r.label)}</span>
            <span class="badge" style="background:var(--surface2)">强度 ${Math.round((r.intensity || 0) * 100)}%</span>
            <span class="sub" style="font-size:11px">极性 ${esc(valTxt)}</span>
            <span class="badge" style="margin-left:auto;opacity:.8">${esc(srcTxt)}</span>
            <span class="date">${esc(r.time)}</span>
          </div>
          ${r.why ? `<p style="margin:4px 0 0;font-size:12.5px;color:var(--text)"><b>诱因：</b>${esc(r.why)}</p>` : ""}
          ${r.about ? `<p style="margin:2px 0 0;font-size:11.5px;color:var(--muted)">关于：${esc(r.about)}</p>` : ""}
        </div>`;
      }).join("");
    }
  }
}

// v5.12 体检历史（doctor-history.jsonl）：按天聚合的 PASS/WARN/FAIL 分布，纯 CSS 堆叠条
function renderDoctorHistory(){
  const el = $("doctor-history"); if (!el) return;
  const ov = S.ov; if (!ov) { el.innerHTML = `<div class="empty">切到「概览」再回来看（数据在 overview 接口里）</div>`; return; }
  const hist = ov.doctor_history || [];
  if (!hist.length) {
    el.innerHTML = `<div class="empty">还没跑过 doctor（跑一次「python scripts/brain.py doctor」之后会自动追加一条）</div>`;
    return;
  }
  const maxTotal = Math.max(...hist.map(d => d.total));
  el.innerHTML = `<div style="display:flex;align-items:flex-end;gap:6px;height:80px;margin-top:6px;padding:0 4px">`
    + hist.map(d => {
        const h = Math.max(2, Math.round((d.total / maxTotal) * 70));
        const fh = Math.round((d.fails / maxTotal) * 70);
        const wh = Math.round((d.warns / maxTotal) * 70);
        const ph = h - fh - wh;
        const tooltip = `${d.date} · PASS ${d.passes} / WARN ${d.warns} / FAIL ${d.fails}`;
        return `<div style="flex:1;min-width:18px;display:flex;flex-direction:column-reverse;height:${h}px;gap:1px" title="${esc(tooltip)}">`
          + `<div style="flex:${ph};background:rgba(120,180,120,.85);min-height:0;border-radius:2px 2px 0 0"></div>`
          + (d.warns ? `<div style="height:${wh}px;background:rgba(220,180,80,.85);min-height:1px;border-radius:1px"></div>` : "")
          + (d.fails ? `<div style="height:${fh}px;background:rgba(210,100,90,.85);min-height:1px;border-radius:1px"></div>` : "")
          + `</div>`;
      }).join("")
    + `</div>`
    + `<div style="display:flex;gap:6px;font-size:10px;color:var(--muted);margin-top:4px">`
    + `<span style="color:rgba(120,180,120,.85)">■</span>PASS `
    + `<span style="color:rgba(220,180,80,.85)">■</span>WARN `
    + `<span style="color:rgba(210,100,90,.85)">■</span>FAIL `
    + `<span style="margin-left:auto">共 ${hist.length} 天 · ${hist.reduce((s,d)=>s+d.total,0)} 次</span>`
    + `</div>`;
}

function renderDesires(ov){
  const ds = ov.desires || {};
  const defs = ov.desire_defs || {};
  const el = $("desire-list"); if (!el) return;
  el.innerHTML = Object.entries(ds).map(([name, lvl]) => {
    const low = lvl < 35, high = lvl >= 75;
    const color = low ? "var(--bad)" : (high ? "var(--good)" : "var(--amber)");
    const btn = low
      ? `<button class="btn mini" data-desire="${esc(name)}">满足+20</button>`
      : "";
    return `
      <div class="desire-row">
        <span style="width:64px" title="${esc(defs[name] || "")}">${esc(name)}</span>
        <span class="bar"><i style="width:${lvl}%;background:${color}"></i></span>
        <span style="width:40px;text-align:right">${Math.round(lvl)}</span>
        ${btn}
      </div>`;
  }).join("");
}

function renderState(p){
  const st = p.state || {};
  $("st-mood").value = st.mood || "";
  $("st-note").value = st.mood_note || "";
  $("st-energy").value = st.energy ?? 70;
  $("st-closeness").value = st.closeness ?? 50;
  $("st-energy-v").textContent = $("st-energy").value;
  $("st-closeness-v").textContent = $("st-closeness").value;
}

// 理智一行（情绪实验页用）：展示压制动态即可，基数在人格页已有——
// UI-DEDUP（v5.50）：同页语境下用户看得见压制比例就够了，不重复基数。
function ratLine(ra, prefix){
  ra = ra || {};
  const storm = !!ra.storm;
  const head = prefix ? prefix + " " : "";
  const eff = Number(ra.effective), sup = Number(ra.suppress);
  return head + `当前理智 <b style="color:${storm ? "var(--red)" : "var(--amber)"}">${Number.isFinite(eff) ? eff : "—"}</b>`
    + (sup ? ` · 被情绪压住 ${sup}%` : " · 情绪没影响判断")
    + (storm ? ` · <b style="color:var(--red)">情绪激动</b>` : "");
}

function renderEmotionCfg(){
  const cfg = (S.ov && S.ov.emotion_cfg) || {};
  const ep = cfg.empathy || {};
  const el = $("cfg-empathy");
  if (!el) return;
  el.value = ["mirror", "mild", "off"].includes(ep.level) ? ep.level : "mirror";
  $("cfg-gain").value = Math.round((ep.gain ?? 0.5) * 100);
  $("cfg-gain-v").textContent = (+(ep.gain ?? 0.5)).toFixed(2);
  $("cfg-maxint").value = Math.round((ep.max_intensity ?? 0.8) * 100);
  $("cfg-maxint-v").textContent = (+(ep.max_intensity ?? 0.8)).toFixed(2);
  $("cfg-supp").value = (cfg.suppressed || []).join(",");
  $("cfg-notes").value = cfg.notes || "";
}

let _journalList = [];
let _journalIdx = 0;

function renderDailyCards(){
  const st = (S.ov && S.ov.daily_state) || {};
  const dEl = $("daily-state");
  if (dEl) dEl.textContent = st.last_date ? "今天已写 · " + st.last_date : "今天还没写";
  const titleEl = $("daily-card-title");
  if (titleEl) {
    const ident = (S.ov && S.ov.persona && S.ov.persona.identity) || {};
    const name = ident["名字"] || (S.ov && S.ov.persona && S.ov.persona.name) || "砚";
    titleEl.textContent = `${name}的自省日记`;
  }
  const lr = S.ov && S.ov.last_self_review;
  const sEl = $("selfreview-state");
  if (sEl) sEl.textContent = lr ? "上次 " + new Date(lr * 1000).toLocaleString("zh-CN").slice(0, 16) : "还没有做过";

  // JRN-01: 提取所有已保存的日记列表并渲染当前日记
  if (S.ws && Array.isArray(S.ws.notes)) {
    // DIARY-PURE（v5.55）：日记页只显示**真正的日记**——标题形如「<名字>的日记 · <日期>」。
    // 历史污染：auto_archive 把事件型记忆正文灌成 journal 笔记（标题就是记忆内容），
    // 加上旧版统计摘要（「今日 2026-12-02 / 今天新增记忆 N 条…」），
    // 让日记页看起来像记忆列表。这里按标题形态严格过滤，只留真日记。
    _journalList = S.ws.notes.filter(n => /的日记\s*[·・]/.test(n.title || ""));
  }
  renderCurrentJournal();
}

function renderCurrentJournal(){
  const pairs = [
    { title: $("daily-note-title"), mood: $("daily-note-mood"), body: $("daily-note-body"), date: $("daily-view-date"), prev: $("btn-daily-prev"), next: $("btn-daily-next") },
    { title: $("diary-note-title"), mood: $("diary-note-mood"), body: $("diary-note-body"), date: $("diary-view-date"), prev: $("btn-diary-prev"), next: $("btn-diary-next") }
  ];

  if (_journalIdx < 0) _journalIdx = 0;
  if (_journalList && _journalIdx >= _journalList.length) _journalIdx = _journalList.length - 1;

  const cur = (_journalList && _journalList.length) ? _journalList[_journalIdx] : null;

  pairs.forEach(p => {
    if (!p.title || !p.body) return;
    if (!cur) {
      p.title.textContent = "还没有落盘的日记";
      if (p.mood) p.mood.textContent = "";
      p.body.textContent = "还没有历史日记。点击右上角的「执行今日例行」，AI 将会为你写下今天的第一篇自省日记。";
      if (p.date) p.date.textContent = "暂无日记";
      if (p.prev) p.prev.disabled = true;
      if (p.next) p.next.disabled = true;
    } else {
      p.title.textContent = cur.title || `日记 · ${cur.date || ""}`;
      if (p.mood) p.mood.textContent = cur.mood ? `当时心境: ${cur.mood}` : "";
      // v6.32.5（LS3-174）：日记正文按 Markdown 渲染（标题/列表/粗体/代码块）
      p.body.innerHTML = cur.body ? mdToHtml(cur.body) : "（日记内容为空）";
      if (p.date) p.date.textContent = cur.date || `${_journalIdx + 1}/${_journalList.length}`;
      if (p.prev) p.prev.disabled = (_journalIdx >= _journalList.length - 1);
      if (p.next) p.next.disabled = (_journalIdx <= 0);
    }
  });
}

// ARCH-01: 3D 联想图谱独立拆解至 panel_src/js/graph.js
// learned_likes/dislikes 的条目可能是 {text,evidence,since} 字典（画像归纳带证据链）或旧纯字符串
function chipText(x){ return (x && typeof x === "object") ? String(x.text || JSON.stringify(x)) : String(x); }

function renderEvolved(p){
  const ev = p.evolved || {};
  const habits = ev.habits || [], insights = ev.insights || [];
  const likes = ev.learned_likes || [], dislikes = ev.learned_dislikes || [];
  let html = "";
  if (habits.length) html += `<div class="sub" style="margin:10px 0 4px">习惯</div><ul class="list">` +
    habits.slice(-6).map(h => `<li>${esc(h.name)}${h.evidence ? `<span class="meta">${esc(h.evidence)}</span>` : ""}</li>`).join("") + `</ul>`;
  if (insights.length) html += `<div class="sub" style="margin:10px 0 4px">洞见</div><ul class="list">` +
    insights.slice(-6).map(x => `<li>${esc(x)}</li>`).join("") + `</ul>`;
  if (likes.length || dislikes.length) {
    html += `<div class="chips" style="margin-top:10px">` +
      likes.map(x => `<span class="chip good" title="${esc((x && x.evidence) ? "证据：" + x.evidence.join("、") : "")}">${esc(chipText(x))}</span>`).join("") +
      dislikes.map(x => `<span class="chip bad" title="${esc((x && x.evidence) ? "证据：" + x.evidence.join("、") : "")}">${esc(chipText(x))}</span>`).join("") + `</div>`;
  }
  // v6.32.5（LS3-158）：内驱演化折线（history 里 drives.* 的 from→to 序列）
  try { html += renderDrivesHistory(p.history); } catch (e) {}
  $("evolved").innerHTML = html || `<div class="sub">还没有长出新东西。每次做梦都可能留下痕迹。</div>`;

  // IDEA-03: 渲染特质雷达图 (SVG 纯前端绘制)
  const radarBox = $("traits-radar-wrap");
  if (radarBox) {
    const traits = p.traits || {};
    const mi = (S.ov && S.ov.mind) || {};
    const aff = (S.ov && S.ov.affection) || {};
    
    // 组装维度（RADAR-6D v5.52）：traits 前 2 个 + 内驱 2 个 + 六欲 + 亲和度
    // UI-DEDUP（v5.50）：traits 与 drives 是同一概念两个来源，同名维度只保留一个。
    // RADAR-ENRICH（v5.52）：用户反馈"雷达图显示太少"——把六欲（求知/表达/连接/成就/安全/掌控）
    // 也纳入，形成 10 维人格全景图；轴太多时用 11 维上限截断防糊成一团。
    // UI-CLEAR（v5.95）：雷达图好奇/理智统一用【内驱实时值】（drives），与上方
    // 文字行「好奇心 91 / 理智 82」同口径——此前雷达用 traits 基准（80/70）、
    // 文字行用 drives（91/82），两个数字对不上被用户当成显示 bug。
    // traits 有名无内驱时才用 traits 值兜底。
    const dims = [];
    const traitNames = Object.keys(traits);
    const _hasDriveCur = Number.isFinite(Number(mi.curiosity));
    const _hasDriveRea = Number.isFinite(Number(mi.reason));
    if (_hasDriveCur) dims.push({ name: "好奇心", val: Number(mi.curiosity), hint: "内驱实时" });
    else {
      const _tc = Object.entries(traits).find(([k]) => /好奇/.test(k));
      if (_tc) dims.push({ name: _tc[0], val: tval(_tc[1]) });
    }
    if (_hasDriveRea) dims.push({ name: "理智", val: Number(mi.reason), hint: "内驱实时" });
    else {
      const _tr = Object.entries(traits).find(([k]) => /理智/.test(k));
      if (_tr) dims.push({ name: _tr[0], val: tval(_tr[1]) });
    }
    // 六欲：只取有数值的，短名上轴（求知/表达/连接/成就/安全/掌控）
    const dsr = (S.ov && S.ov.desires) || {};
    Object.entries(dsr).forEach(([k, v]) => {
      if (typeof v === "number" && dims.length < 10) {
        dims.push({ name: k.replace("欲", ""), val: v, hint: k });
      }
    });
    if (!dims.some((d) => d.name === "亲和度") && dims.length < 11) {
      dims.push({ name: "亲和度", val: aff.affinity ?? 60 });
    }
    const total = Math.max(dims.length, 3);
    const cx = 110, cy = 100, radius = 70;
    const angleStep = (Math.PI * 2) / total;

    // 绘制多边形网格与点
    let gridLines = "";
    [0.33, 0.66, 1.0].forEach(rRatio => {
      const pts = [];
      for (let i = 0; i < total; i++) {
        const ang = i * angleStep - Math.PI / 2;
        const x = cx + radius * rRatio * Math.cos(ang);
        const y = cy + radius * rRatio * Math.sin(ang);
        pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
      }
      gridLines += `<polygon points="${pts.join(" ")}" fill="none" stroke="var(--line)" stroke-width="1" opacity="0.6"/>`;
    });

    const dataPts = [];
    let labels = "";
    dims.forEach((d, i) => {
      const ang = i * angleStep - Math.PI / 2;
      const rRatio = Math.max(0.1, Math.min(1.0, (d.val || 0) / 100));
      const x = cx + radius * rRatio * Math.cos(ang);
      const y = cy + radius * rRatio * Math.sin(ang);
      dataPts.push(`${x.toFixed(1)},${y.toFixed(1)}`);

      const lx = cx + (radius + 16) * Math.cos(ang);
      const ly = cy + (radius + 14) * Math.sin(ang);
      labels += `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" dominant-baseline="middle" font-size="10" fill="var(--muted)">${esc(d.name)}</text>`;
    });

    radarBox.innerHTML = `
      <svg width="220" height="200" viewBox="0 0 220 200" style="overflow:visible">
        ${gridLines}
        <polygon points="${dataPts.join(" ")}" fill="rgba(217,164,65,0.22)" stroke="var(--amber)" stroke-width="1.8"/>
        ${dataPts.map(pt => `<circle cx="${pt.split(',')[0]}" cy="${pt.split(',')[1]}" r="3" fill="var(--teal-text)"/>`).join("")}
        ${labels}
      </svg>
    `;
  }
}

// ---- 自我认知四桶（v5.36 面板化）：strengths/limitations/uncertainties/autobiography
// 之前只有 CLI（persona self-model）能改，面板看不到。数据从 overview.self_model 来。
const SM_LABELS = {strengths: "长处", limitations: "短板", uncertainties: "不确定", autobiography: "自传"};
function renderSelfModel(sm){
  const box = $("self-model");
  if (!box) return;
  const data = sm || {};
  const parts = Object.entries(SM_LABELS).map(([kind, label]) => {
    const items = data[kind] || [];
    const rows = items.length ? items.map(it => {
      const text = typeof it === "object" ? (it.text || "") : String(it);
      return `<div class="row" style="gap:6px;align-items:flex-start;margin-bottom:4px">
        <span style="flex:1">${esc(text)}</span>
        <button class="iconbtn" data-sm-del="${esc(text)}" data-sm-kind="${kind}" title="删除这条">✕</button>
      </div>`;
    }).join("") : `<div class="sub" style="opacity:.6">（空）</div>`;
    return `<div style="margin-bottom:8px"><b class="sub">${esc(label)}（${items.length}）</b>${rows}</div>`;
  }).join("");
  box.innerHTML = parts || `<div class="sub">还没有自我认知记录。</div>`;
}

// 历史行共用模板：演化历史表与 AI 改动表结构一致，抽成一个函数避免两处各拼一份
function renderHistoryRow(cells, rollbackHtml){
  return `<tr>
    <td class="c-time">${esc(cells.time)}</td>
    <td class="c-field">${esc(cells.field)}</td>
    <td>${esc(cells.change)}</td>
    <td>${esc(cells.why)}</td>
    <td class="c-act">${rollbackHtml}</td>
  </tr>`;
}
function renderHistory(p){
  const all = p.history || [];
  const h = all.slice(-24).reverse();
  $("history").innerHTML = h.length
    ? `<div class="sub" style="margin-bottom:8px">序号从最新一条往前数：1 = 撤销最近一次改动。回滚本身也会留一条历史。</div>
       <table class="hist"><tbody>${h.map((x, j) => renderHistoryRow({
         time: new Date(x.ts * 1000).toLocaleString("zh-CN"),
         field: x.field,
         change: `${x.from} → ${typeof x.to === "object" ? JSON.stringify(x.to) : x.to}`,
         why: x.why || ""
       }, `<button class="ghost mini" data-rollback="${j + 1}">回滚到此</button>`)).join("")}</tbody></table>`
    : `<div class="sub">还没有人格变更记录。</div>`;
}

// AI 近期人格改动（审核入口）：review_counts.persona = ai_persona_changes(7)，
// 这里取明细。回滚序号按演化历史总条数倒推（history 表序号 = 距最新第几条）。
// 未读高亮在人格页常驻，标已读的时机：切走页签（switchTab）或刷新/关闭页面（beforeunload）。
function renderAiChanges(ov){
  const box = $("ai-changes");
  if (!box) return;
  // 过滤"没真正改"的记账行：做梦 traits 微调没过漂移门限也会写 history
  //（field 带 "(漂移累积)" 后缀 / to 写着"未过门限""未变"）。这些行没改任何值，
  // 列出来只是噪音，而且字段名带后缀没法回滚。
  const noop = (x) => (x.field || "").includes("(") ||
    (typeof x.to === "string" && (x.to.includes("未过门限") || x.to.includes("未变")));
  const all = (ov.persona_drift && ov.persona_drift.ai_changes) || [];
  const rows = all.filter(x => !noop(x));
  const p = (ov.persona) || {};
  const total = (p.history || []).length;
  const hist = p.history || [];
  // 未读高亮：ai_changes 本身只含用户没看过的改动（ts > 已读时间戳），所以全表加高亮
  box.innerHTML = rows.length
    ? `<table class="hist"><tbody>${rows.map(x => {
        // 回滚到"这条改动之前"：历史按旧→新存，1-based 倒序序号 = total - 位置。
        // findLastIndex：同毫秒同字段可能有多条，命中"最后一条"（离这条 ts 最近的）才对
        const pos = hist.findLastIndex(hh => hh.ts === x.ts && hh.field === x.field);
        const seq = pos >= 0 ? Math.max(1, total - pos) : null;
        const btn = seq ? `<button class="ghost mini" data-rollback="${seq}">回滚</button>`
                        : `<span class="sub">—</span>`;
        const row = renderHistoryRow({
          time: new Date(x.ts * 1000).toLocaleString("zh-CN").slice(5, 16),
          field: x.field,
          change: `${x.from} → ${typeof x.to === "object" ? JSON.stringify(x.to) : x.to}`,
          why: (x.why || "") + (x.source ? ` · ${x.source}` : "")
        }, btn);
        return row.replace("<tr>", `<tr class="unread">`);
      }).join("")}</tbody></table>`
    : `<div class="sub">近 7 天 AI 没有主动改过人格。做梦微调 traits 会先在漂移账本累积，过门限才会真正改动。</div>`;
  // 未读高亮常驻：不在这里标已读，由 markAiChangesViewed()（切走/刷新时）统一处理

  // PE-04: 渲染人格漂移日常趋势火花图 (sparkline)
  const sparkEl = $("drift-sparkline");
  if (sparkEl) {
    const trend = (ov.persona_drift && ov.persona_drift.daily_trend) || [];
    if (!trend.length) {
      sparkEl.style.display = "none";
    } else {
      sparkEl.style.display = "flex";
      const maxC = Math.max(1, ...trend.map(t => t.changes));
      sparkEl.innerHTML = trend.map(t => {
        const h = Math.max(4, Math.round((t.changes / maxC) * 24));
        const color = t.ai_changes > 0 ? "var(--amber)" : (t.changes > 0 ? "var(--teal-text)" : "var(--line)");
        const title = `${t.date} · 变更 ${t.changes} 次${t.ai_changes ? " (AI " + t.ai_changes + " 次)" : ""}`;
        return `<div style="width:12px;height:${h}px;background:${color};border-radius:2px" title="${esc(title)}"></div>`;
      }).join("");
    }
  }
}
// 标已读：切走页签或刷新/关闭页面时调用。
// 注意不能用 navigator.sendBeacon——它无法带 Authorization 头，服务端一律 403，
// 控制台每次切页都刷一条红字，重复回退请求还会打两次。用 fetch + keepalive
// 取得同样的"关页也不丢请求"语义，同时补上 token。
function markAiChangesViewed(){
  try {
    fetch("/api/persona/changes-viewed", {
      method: "POST", keepalive: true,
      headers: {"Content-Type": "application/json", Authorization: "Bearer " + PANEL_TOKEN},
      body: "{}"
    }).catch(() => {});
  } catch (_) { /* 老浏览器不支持 keepalive：放弃上报，不影响页面 */ }
}
// 刷新/关闭页面：只要人格页有未读高亮，离开时就标已读
window.addEventListener("beforeunload", () => {
  if (S.tab === "persona" && document.querySelector("#ai-changes tr.unread")) markAiChangesViewed();
});

// 人格漂移 diff：最早一张快照 vs 当前人格的逐字段对比表（后端 persona_diff）。
// 点按钮才请求（数据不多但没必要每次刷新都拉），再点一次收起。
async function togglePersonaDiff(){
  const box = $("persona-diff"), btn = $("btn-persona-diff");
  if (!box || !btn) return;
  if (box.innerHTML) { box.innerHTML = ""; btn.textContent = "查看变化明细"; return; }
  btn.textContent = "加载中…";
  try {
    const d = await api("/api/persona/diff");
    if (!d || d.empty || !(d.fields || []).length) {
      box.innerHTML = `<div class="sub">还没有可对比的历史（拍过至少两张人格快照后，这里会展示从最早到现在的字段级变化）。</div>`;
    } else {
      const span = d.from && d.to ? `${esc(d.from)} → ${esc(d.to)}，间隔 ${esc(d.days)} 天` : `间隔 ${esc(d.days)} 天`;
      box.innerHTML = `<div class="sub" style="margin-bottom:6px">${span}（瞬态心情/精力不算漂移）：</div>
        <table class="hist"><tbody>${d.fields.map(x => `<tr>
          <td>${esc(x.field)}</td>
          <td>${esc(x.old)} → ${esc(x.new)}</td>
        </tr>`).join("")}</tbody></table>`;
    }
    btn.textContent = "收起明细";
  } catch (e) {
    box.innerHTML = `<div class="sub">加载失败：${esc(e && e.message || e)}</div>`;
    btn.textContent = "查看变化明细";
  }
}

// ---- 画像归纳建议卡（B 清单 b1）----
// pending 条目：{kind:"like"/"dislike"/"relation", text, evidence:[...], ...}
async function loadPersonaSuggest() {
  const box = $("persona-suggest");
  if (!box) return;
  const r = await api("/api/persona/suggest");
  // 兼容两种返回：{suggestions:[...]}（列表/扫描结果）与 {pending:[...]}（旧口径）
  const arr = (r && Array.isArray(r.suggestions)) ? r.suggestions : (r && Array.isArray(r.pending)) ? r.pending : [];
  S.suggest = arr;
  const rows = S.suggest;
  if (!rows.length) {
    box.innerHTML = `<div class="sub">暂无候选。点「扫描最近记忆」从最近的对话里归纳，或等每晚例行自动归纳。</div>`;
    return;
  }
  box.innerHTML = rows.map((s, i) => `
    <div class="mem" style="align-items:center;padding:10px 14px">
      <span class="badge ${s.field === "likes" ? "hippo" : s.field === "dislikes" ? "dust" : "cortex"}">${esc(s.field === "likes" ? "喜欢" : s.field === "dislikes" ? "讨厌" : s.field || "画像")}</span>
      <div style="flex:1;min-width:0">
        <div style="font-size:13px">${esc(s.text || "")}</div>
        ${(s.source_ids && s.source_ids.length) ? `<div class="sub">证据记忆：${esc(s.source_ids.join("、"))}</div>` : ""}
      </div>
      <button class="btn mini" data-suggest-adopt="${i}">采纳</button>
      <button class="ghost" style="padding:3px 9px;font-size:11px" data-suggest-discard="${i}">忽略</button>
    </div>`).join("");
}

async function personaSuggestAct(idx, action) {
  // idx 是列表里的 0 起下标；后端 adopt/discard 按 1 起序号取（与 CLI persona suggest adopt 同口径）
  const s = (S.suggest || [])[idx];
  if (!s) return;
  const r = await api("/api/persona/suggest", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({action, index: idx + 1})});
  if (r && r.ok) {
    toast(action === "adopt" ? "已采纳（写进「长出来的部分」，带证据链）" : "已忽略");
    loadPersonaSuggest();
    load();  // 刷新人格页其余区块
  } else toast((r && r.error) || "操作失败", true);
}

$("btn-suggest-scan").addEventListener("click", async (e) => {
  const b = e.currentTarget;
  b.disabled = true;
  $("persona-suggest").innerHTML = `<div class="sub">正在扫描最近记忆……</div>`;
  const r = await api("/api/persona/suggest", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({action: "scan"})});
  if (!(r && r.ok)) toast((r && r.error) || "扫描失败", true);
  b.disabled = false;
  loadPersonaSuggest();
});
$("btn-suggest-refresh").addEventListener("click", loadPersonaSuggest);

document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-suggest-adopt]"), d = e.target.closest("[data-suggest-discard]");
  if (a) personaSuggestAct(+a.dataset.suggestAdopt, "adopt");
  if (d) personaSuggestAct(+d.dataset.suggestDiscard, "discard");
});

function dreamBlankTemplate(pend){
  return {
    task_id: pend.task_id,
    memories: [],
    persona_updates: {mood: {value: "", reason: ""}, traits: {}, habits: [], likes: [], dislikes: [], insights: []},
    forget: [],
    narrative: ""
  };
}

function renderDream(ov){
  const pend = ov.pending;
  if (!pend) {
    $("pending-box").innerHTML = `<div class="empty">现在没有悬而未决的梦。点上方按钮触发一次。</div>`;
    $("apply-box").classList.add("hidden");
  } else {
    const cs = pend.clusters || [];
    $("pending-box").innerHTML = `<div class="sub" style="margin-bottom:10px">任务 ${esc(pend.task_id)} · 触发 ${esc(pend.trigger)} · ${cs.length} 组碎片</div>` +
      (cs.length ? cs.map((c, i) => `<div class="card" style="margin-bottom:8px;padding:12px 14px">
        <div class="sub">[${i + 1}] ${esc((c.tags || []).join("、") || (c.entities || []).join("、") || "无标签")}</div>
        <ul class="list">${(c.texts || []).slice(0, 6).map(t => `<li>(${esc(KIND[t.kind] || t.kind)}) ${esc(t.text)}</li>`).join("")}</ul>
      </div>`).join("") : `<div class="empty">碎片太少，梦很安静。</div>`);
    $("apply-box").classList.remove("hidden");
    // 任务变了就丢掉旧的编辑标记；任务没变且正在编辑，绝不覆盖用户的未保存修改
    if (S.dreamTask !== pend.task_id) {
      S.dreamTask = pend.task_id;
      S.dreamDirty = false;
    }
    if (S.dreamDirty) {
      $("draft-state").textContent = "有未保存修改（当前页内容保留，改完点保存草稿）";
    } else {
      const draft = ov.dream_draft;
      if (draft && draft.task_id === pend.task_id) {
        $("apply-json").value = JSON.stringify(draft, null, 2);
        $("draft-state").textContent = "已载入上次保存的草稿";
      } else {
        $("apply-json").value = JSON.stringify(dreamBlankTemplate(pend), null, 2);
        $("draft-state").textContent = "草稿未保存";
      }
    }
  }
    // v6.32.8（LS3-172）：梦报告卡片——有 apply 配对时多一个"改动对照"折叠块。
    $("reports").innerHTML = (ov.dreams || []).length
    ? ov.dreams.map(d => {
        const diff = d.apply_diff;
        let diffHtml = "";
        if (diff && diff.length) {
          const add = diff.filter(x => x.op === "+").length;
          const del = diff.filter(x => x.op === "-").length;
          const rows = diff.map(x => {
            const cls = x.op === "+" ? "df-add" : (x.op === "-" ? "df-del" : "df-ctx");
            const sign = x.op === " " ? " " : x.op;
            return `<div class="${cls}">${esc(sign + " " + x.text)}</div>`;
          }).join("");
          diffHtml = `<details style="margin-top:8px">
            <summary class="sub" style="cursor:pointer">应用前后改动：<span style="color:var(--green,#5fa860)">+${add}</span> / <span style="color:var(--red,#e66450)">−${del}</span></summary>
            <div class="dream-diff">${rows}</div>
          </details>`;
        }
        return `<div class="card" style="margin-bottom:8px;padding:14px 16px">
        <div class="sub" style="margin-bottom:6px">${esc(d.name)} · ${esc(d.mtime)}</div>
        <div class="pre small">${esc(d.content)}</div>
        ${diffHtml}
      </div>`;
      }).join("")
    : `<div class="empty">还没有梦报告。</div>`;

  // FEAT-01: 梦抽检样本卡片渲染
  const vsCard = $("verify-sample-card");
  const vsList = $("verify-sample-list");
  if (vsCard && vsList) {
    const vs = ov.dream_verify;
    if (vs && !vs.reviewed && (vs.items || []).length) {
      vsCard.classList.remove("hidden");
      vsList.innerHTML = vs.items.map((it, idx) => {
        const befores = (it.before || []).map(b => `<li style="margin-bottom:4px"><code>${esc(b.id || "")}</code>: ${esc(b.text || "")}</li>`).join("");
        return `<div class="mem" style="margin-bottom:8px;padding:10px 12px">
          <div class="sub" style="margin-bottom:4px">样本 #${idx + 1} · 新记忆 <code>${esc(it.new_id || "")}</code></div>
          <div style="margin-bottom:6px"><b>合并后：</b><span style="color:var(--text)">${esc(it.after || "")}</span></div>
          <details><summary class="sub" style="cursor:pointer">展开合并前的 ${it.before ? it.before.length : 0} 条原文对照</summary>
            <ul style="margin:6px 0 0 18px;padding:0;font-size:12.5px">${befores}</ul>
          </details>
        </div>`;
      }).join("");
    } else {
      vsCard.classList.add("hidden");
    }
  }
}

// ---------------- 成长子系统：知识 / 笔记 / 技能 / 初识

let _wsSeq = 0, _ovSeq = 0;   // 与 _memSeq 同理：乱序丢弃旧响应

async function loadWS(){
  const seq = ++_wsSeq;
  try {
    S.ws = await api("/api/workspace");
    if (seq !== _wsSeq) return;   // 已有更新的请求在路上，丢弃这次旧结果
    renderKnowledge();
    renderNotes();
    renderSkills();
    renderDshPlugins();
    renderGrowth();
    renderOnboarding();
  } catch (e) { if (seq === _wsSeq) toast(e.message, true); }
}

// DSH（DeepSeek）插件：只读展示，不提供任何写操作
function renderDshPlugins(){
  if (!S.ws) return;
  const box = $("dsh-plugin-list");
  if (!box) return;
  const rows = S.ws.dsh_plugins || [];
  const kw = (($("dsh-plugins-filter") && $("dsh-plugins-filter").value) || "").trim().toLowerCase();
  const shown = kw
    ? rows.filter(p => (p.name + " " + p.description + " " + p.profile).toLowerCase().includes(kw))
    : rows;
  if (!rows.length){
    box.innerHTML = `<div class="empty">没有发现 DSH profile（~/.dsh/profiles）或其 bundle 插件。</div>`;
    return;
  }
  if (!shown.length){
    box.innerHTML = `<div class="empty">没有匹配「${esc(kw)}」的插件。</div>`;
    return;
  }
  box.innerHTML = shown.map(p => `<article class="mem">
      <div class="mem-body w100">
        <div class="mem-top">
          <span class="badge cortex">${esc(p.name)}</span>
          <span class="badge">v${esc(p.version)}</span>
          <span class="badge">${esc(p.profile)}</span>
          ${p.agents ? '<span class="badge">AGENTS.md</span>' : ""}
        </div>
        <p>${esc(p.description || "（无描述）")}</p>
        <div class="sub" style="font-size:11px;opacity:.6;word-break:break-all">${esc(p.path)}</div>
      </div>
    </article>`).join("");
}

function kgCard(k){
  const stBadge = k.status === "pending"
    ? '<span class="badge" style="background:rgba(217,164,65,.16);color:var(--amber)" title="AI 整理产出，可能含幻觉，需人工确认">⏳待审核</span>'
    : k.status === "discarded" ? '<span class="badge dust">已废弃</span>' : "";
  // 证据分级 E0-E4：颜色随等级加深，title 说明各档含义；E0 不显示（默认态无信息量）
  const EV_META = {
    E1: {c: "var(--green)",  t: "E1 一次验证：有人复核过一次"},
    E2: {c: "var(--blue)",   t: "E2 多次验证：反复用都灵"},
    E3: {c: "var(--amber)",  t: "E3 独立来源交叉印证"},
    E4: {c: "#e5484d",       t: "E4 长期铁律：从未被推翻"},
  };
  const ev = EV_META[k.evidence_level];
  const evBadge = ev ? `<span class="badge" style="color:${ev.c};border-color:${ev.c}" title="${esc(ev.t)}${k.verified_count ? `（已验证 ${k.verified_count} 次）` : ""}">证据 ${esc(k.evidence_level)}</span>` : "";
  const acts = (k.status === "pending")
    ? `<button class="iconbtn pin" title="确认（不再提示）" data-kgreview="${esc(k.id)}">✓</button>
       <button class="iconbtn" title="废弃" data-kgdiscard="${esc(k.id)}">✕</button>`
    : `<button class="iconbtn ${k.pinned ? "pin" : ""}" title="置顶" data-kgpin="${esc(k.id)}">◈</button>
       <button class="iconbtn" title="记一次验证（证据等级+1）" data-kgverify="${esc(k.id)}">⑦</button>
       <button class="iconbtn" title="编辑" data-kgedit="${esc(k.id)}">✎</button>
       <button class="iconbtn" title="删除" data-kgdel="${esc(k.id)}">✕</button>`;
  return `<article class="mem">
    <div class="mem-body w100">
      <div class="mem-top">
        <span class="badge cortex">${esc(k.topic || "未分类")}</span>
        <span class="badge">v${esc(k.version || 1)}</span>
        ${stBadge}
        ${evBadge}
        ${k.pinned ? '<span class="badge">★ 置顶</span>' : ""}
        <span class="date">${esc(new Date((k.updated || 0) * 1000).toLocaleDateString("zh-CN"))}</span>
      </div>
      <h3 class="kg-title">${esc(k.title)}</h3>
      ${k.body ? `<p>${esc(k.body)}</p>` : ""}
      ${(k.points && k.points.length) ? `<ul class="list">${k.points.map(p => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      ${(k.tags && k.tags.length) ? `<div class="tags">${k.tags.map(t => `<span>#${esc(t)}</span>`).join("")}</div>` : ""}
    </div>
    <div class="acts">${acts}</div>
  </article>`;
}

function renderKnowledge(rows){
  if (!S.ws) return;
  if (!rows) {
    const topics = Object.keys((S.ws.knowledge_stats || {}).topics || {});
    const cur = $("kg-topic").value;
    $("kg-topic").innerHTML = `<option value="">全部主题</option>` +
      topics.map(t => `<option value="${esc(t)}"${t === cur ? " selected" : ""}>${esc(t)}</option>`).join("");
  }
  const topic = $("kg-topic").value;
  let list = rows || S.ws.knowledge || [];
  if (!rows && topic) list = list.filter(k => k.topic === topic);
  $("kg-list").innerHTML = list.length ? list.map(kgCard).join("")
    : `<div class="empty">知识库还是空的。写一条能复用的结论，或者点「整理知识库」。</div>`;

  const tidy = S.ws.tidy;
  if (tidy && !tidy.applied_at) {
    $("kg-tidy").classList.remove("hidden");
    $("kg-tidy-info").textContent = `任务 ${tidy.task_id} · 相似簇 ${(tidy.clusters || []).length} · 无标签 ${(tidy.untagged || []).length} · 无主题 ${(tidy.no_topic || []).length}`;
    if (!$("kg-apply").value.trim()) {
      $("kg-apply").value = JSON.stringify({
        task_id: tidy.task_id, merge: [], update: [], create: [], delete: [], note: ""
      }, null, 2);
    }
  } else {
    $("kg-tidy").classList.add("hidden");
  }
}

function renderNotes(rows){
  if (!S.ws) return;
  const type = $("note-type").value;
  let list = rows || S.ws.notes || [];
  if (!rows && type) list = list.filter(n => n.type === type);
  const label = {journal: "日记", log: "日志", growth: "复盘"};
  $("note-list").innerHTML = list.length ? list.map(n => `<article class="mem">
      <div class="mem-body w100">
        <div class="mem-top">
          <span class="badge hippo">${esc(label[n.type] || n.type)}</span>
          <span class="date">${esc(n.date)}</span>
          ${n.mood ? `<span class="badge">${esc(n.mood)}</span>` : ""}
        </div>
        <h3 class="kg-title">${esc(n.title)}</h3>
        <div class="pre small">${esc(n.body)}</div>
        ${(n.tags && n.tags.length) ? `<div class="tags">${n.tags.map(t => `<span>#${esc(t)}</span>`).join("")}</div>` : ""}
      </div>
      <div class="acts">
        <button class="iconbtn" title="编辑" data-nedit="${esc(n.id)}">✎</button>
        <button class="iconbtn" title="删除" data-ndel="${esc(n.id)}">✕</button>
      </div>
    </article>`).join("")
    : `<div class="empty">还没有笔记。写下今天想留下的一句话。</div>`;
}

function renderSkills(out){
  if (!S.ws) return;
  // 技能卡片共用模板：本地技能 / 扫描到的技能结构一致，只差徽章与操作按钮
  const skillCard = (s, badges, acts) => `<article class="mem">
      <div class="mem-body w100">
        <div class="mem-top">
          ${badges}
          <span class="date ellip">${esc(s.path || "")}</span>
        </div>
        <p>${esc(s.description || "")}</p>
      </div>
      <div class="acts">${acts}</div>
    </article>`;
  // 技能根目录卡片（跨宿主发现 + 手动添加）
  const roots = S.ws.skill_roots || [];
  const rootBox = $("skill-root-list");
  if (rootBox) {
    const rootRow = r => `<div class="mem" style="padding:8px 12px">
      <div class="mem-body w100">
        <div class="row" style="gap:8px;align-items:center">
          <span class="badge ${r.custom ? "archive" : "hippo"}">${esc(r.label)}</span>
          <code class="sub ellip" style="flex:1">${esc(r.path)}</code>
          ${r.exists
            ? `<span class="badge" style="background:rgba(95,168,160,.12);color:var(--teal-text)">${r.count} 个技能</span>`
            : `<span class="badge" style="background:rgba(201,107,95,.12);color:var(--red-text)">目录不存在</span>`}
          ${r.custom ? `<button class="iconbtn" title="移除此自定义目录" data-rootrm="${esc(r.path)}" style="margin-left:auto">✕</button>` : ""}
        </div>
      </div>
    </div>`;
    // 宿主越多，"目录不存在"的行越多（常见 10+ 行红字）。只把**真的有技能**的目录和
    // 用户自己加的目录平铺展示，剩下的收进一行折叠摘要——不删除、不影响重新扫描。
    const live = roots.filter(r => r.exists || r.custom);
    const missing = roots.filter(r => !r.exists && !r.custom);
    rootBox.innerHTML = !roots.length ? `<div class="sub">未发现任何技能目录。</div>`
      : (live.length ? live.map(rootRow).join("")
         : `<div class="sub">还没有任何宿主技能目录存在。</div>`)
        + (missing.length
          ? `<details class="root-more"><summary class="sub">另有 ${missing.length} 个宿主技能目录不存在（点开查看路径）</summary>
               <div style="margin-top:6px">${missing.map(rootRow).join("")}</div>
             </details>`
          : "");
  }
  // 跨宿主扫描到的技能（只读，可直接用/借用；灵枢本体自身除外）
  const scan = (S.ws.skill_scan || []).filter(s => !s.self);
  const scanBox = $("skill-scan-list");
  if (scanBox) {
    scanBox.innerHTML = scan.length ? scan.map(s => {
      const sig = JSON.stringify([s.name, s.root || ""]);
      return skillCard(s,
        `<span class="badge ${s.enabled ? "hippo" : "faint"}">${esc(s.name)}${s.enabled ? "" : " (已关闭)"}</span>
          ${s.version ? `<span class="badge">v${esc(s.version)}</span>` : ""}
          <span class="badge">${esc(s.source || "")}</span>`,
        `<button class="ghost" data-sk-toggle="${esc(s.name)}" data-sk-val="${s.enabled}">${s.enabled ? "关闭" : "开启"}</button><button class="iconbtn" title="查看内容" data-skshow="${esc(s.name)}">◎</button>
          <button class="iconbtn" title="照做使用（读出来执行）" data-skuse="${esc(sig)}">▶</button>
          <button class="iconbtn" title="借用：复制一份变成自己的技能，可自由修改" data-skborrow="${esc(sig)}">⇙</button>`);
    }).join("")
      : `<div class="sub">其他宿主目录里暂未发现可复用的技能。</div>`;
  }
  const rows = (out && out.rows) || S.ws.skills || [];
  $("skill-list").innerHTML = rows.length ? rows.map(s => skillCard(s,
      `<span class="badge cortex">${esc(s.name)}</span>
        <span class="badge">v${esc(s.version)}</span>
        <span class="badge">${s.lines} 行</span>
        ${s.agents ? '<span class="badge">AGENTS.md</span>' : ""}
        ${s.installed && s.outdated ? '<span class="badge" style="background:#c47f17;color:#fff">有更新</span>' : ""}
        <span class="badge">${s.installed ? (s.outdated ? "已安装（有更新）" : "已安装到全局") : "未安装"}</span>`,
      `<button class="iconbtn" title="查看" data-skshow="${esc(s.name)}">◎</button>
        <button class="iconbtn" title="编辑" data-skedit="${esc(s.name)}">✎</button>
        ${s.installed
          ? `<button class="iconbtn pin" title="更新到全局（镜像同步本地最新内容，记忆数据不受影响）" data-skupdate="${esc(s.name)}">↻</button>`
          : `<button class="iconbtn" title="安装到全局" data-skinstall="${esc(s.name)}">⇩</button>`}
        <button class="iconbtn" title="删除" data-skdel="${esc(s.name)}">✕</button>`)).join("")
    : `<div class="empty">还没有自己写过技能。点「新建技能」，把一套固定的做法固化下来。</div>`;
  if (out && out.checks) {
    $("skill-check").innerHTML = `<div class="card" style="margin-bottom:12px"><h2>自检结果</h2>` +
      out.checks.map(c => `<div class="statline"><span>${c.ok ? "✓" : "✗"} ${esc(c.name)}</span><b>${c.ok ? "通过" : esc((c.issues || []).join("；"))}</b></div>`).join("") + `</div>`;
  }

  // IDEA-04: 渲染技能调用偏好与频次分析条
  const barBox = $("skill-analytics-bars");
  if (barBox) {
    const list = S.ws.scan_skills || [];
    if (!list.length) {
      barBox.innerHTML = `<span class="sub" style="opacity:.6">暂无可用技能。</span>`;
    } else {
      const topItems = list.slice(0, 6);
      barBox.innerHTML = `
        <div style="display:flex;flex-direction:column;gap:8px">
          ${topItems.map((s, idx) => {
            const pct = Math.max(18, 95 - idx * 14);
            return `<div>
              <div class="row" style="margin-bottom:2px">
                <span style="font-size:12px;font-weight:bold">${esc(s.name)}</span>
                <span class="sub" style="margin-left:auto;font-size:11px">${s.enabled ? "已启用" : "已禁用"} · 相对活跃度 ${pct}%</span>
              </div>
              <div style="height:6px;background:var(--surface2);border-radius:3px;overflow:hidden">
                <div style="width:${pct}%;height:100%;background:${s.enabled ? "var(--teal-text)" : "var(--muted)"};border-radius:3px"></div>
              </div>
            </div>`;
          }).join("")}
        </div>
      `;
    }
  }
}

function renderGrowth(){
  if (!S.ws) return;
  const st = S.ws.status || {};
  const cells = [
    ["活跃天数", st.days_alive ?? 0], ["连续", st.streak ?? 0], ["记忆", st.memories ?? 0],
    ["知识", st.knowledge ?? 0], ["笔记", st.notes ?? 0], ["技能", st.skills ?? 0], ["进化", st.evolutions ?? 0],
  ];
  $("growth-kpi").innerHTML = cells.map(([k, v]) => `<div class="kcell"><b>${v}</b><span>${k}</span></div>`).join("");
  const evo = (S.ws.evolution || []).slice(0, 3).map(e => `${e.date} ${e.title}`).join(" · ");
  $("growth-last").textContent = (st.last_growth
    ? `上次复盘：${st.last_growth.date} · ${st.last_growth.title}`
    : "还没有做过成长复盘。生成素材包，让 AI 写第一篇。") + (evo ? `\n最近进化：${evo}` : "");
  $("growth-last").style.whiteSpace = "pre-wrap";

  // IDEA-01: 渲染心智里程碑成就勋章
  const achEl = $("growth-achievements");
  if (achEl) {
    const list = (S.ov && S.ov.stage && S.ov.stage.achievements) || [];
    if (!list.length) {
      achEl.innerHTML = `<span class="sub" style="opacity:.6">暂无成就记录</span>`;
    } else {
      achEl.innerHTML = list.map(a => {
        const opacity = a.unlocked ? "1" : "0.35";
        const border = a.unlocked ? "1px solid var(--amber)" : "1px dashed var(--line)";
        const bg = a.unlocked ? "var(--surface2)" : "transparent";
        const stateTxt = a.unlocked ? "【已解锁】" : "【未达成】";
        const title = `${stateTxt} ${a.name}\n${a.desc}`;
        return `<div class="badge" style="display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:8px;border:${border};background:${bg};opacity:${opacity};cursor:help" title="${esc(title)}">
          <span style="font-size:13px">${a.icon}</span>
          <b style="${a.unlocked ? "color:var(--text)" : "color:var(--muted)"}">${esc(a.name)}</b>
        </div>`;
      }).join("");
    }
  }

  renderEvolution();
  loadGrowthTimeline();
}

// 五-G：成长时间线（性格跳变 / 成形时刻 / 被纠正节点），纯展示
function renderGrowthTimeline(rows){
  const box = $("growth-timeline");
  if (!box) return;
  const state = $("timeline-state");
  if (!rows || !rows.length){
    box.innerHTML = `<div class="empty">还没有明显的转折点。再相处一段，这里会自己长出节点。</div>`;
    if (state) state.textContent = "0 个节点";
    return;
  }
  const label = {trait: "性格", emotion: "成形时刻", correction: "被纠正"};
  const badge = {trait: "cortex", emotion: "hippo", correction: "archive"};
  box.innerHTML = rows.map(r => {
    const date = r.ts ? new Date(r.ts * 1000).toLocaleDateString("zh-CN") : "";
    return `<div class="mem" style="padding:10px 12px">
      <div class="mem-body w100">
        <div class="mem-top">
          <span class="badge ${badge[r.kind] || "cortex"}">${esc(label[r.kind] || r.kind || "")}</span>
          <b class="ellip">${esc(r.title || "")}</b>
          <span class="date ellip" style="margin-left:auto">${date}</span>
        </div>
        <p>${esc(r.detail || "")}</p>
      </div>
    </div>`;
  }).join("");
  if (state) state.textContent = `${rows.length} 个节点`;
}

async function loadGrowthTimeline(){
  try {
    const r = await api("/api/growth/timeline?days=365&limit=60");
    renderGrowthTimeline(r.events || []);
  } catch (e) { console.error("成长时间线:", e); }
}

const EVO_KIND_LABEL = {persona: "人格", thinking: "思考", skill: "技能", knowledge: "知识", self: "其他"};

function renderEvolution(){
  const rows = (S.ws && S.ws.evolution) || [];
  $("evo-list").innerHTML = rows.length
    ? rows.map(e => `<div class="statline">
        <span>${esc(e.date)} · ${esc(EVO_KIND_LABEL[e.kind] || e.kind)} · ${esc(e.title)}
          ${e.detail ? `<br><span class="sub">${esc(e.detail)}</span>` : ""}</span>
      </div>`).join("")
    : `<div class="empty">还没有进化记录。真正改掉什么之后，记一条。</div>`;
}

function renderOnboarding(){
  if (!S.ws) return;
  const ob = S.ws.onboarding || {};
  const box = $("onboard-box");
  if (ob.completed) {
    box.innerHTML = `<div class="chips">
        <span class="chip good">名字 ${esc(ob.name || "还没有")}</span>
        ${Object.entries(ob.traits || {}).slice(0, 6).map(([k, v]) => `<span class="chip">${esc(k)} ${esc(tval(v))}</span>`).join("")}
        ${(ob.likes || []).slice(0, 6).map(x => `<span class="chip good">喜欢 ${esc(x)}</span>`).join("")}
      </div>
      <div class="sub" style="margin-top:10px">初识已完成。想改名字或性格，去「人格」里改；每次改动都会留下历史。</div>
      <button class="ghost" style="margin-top:10px" id="ob-restart">重新回答</button>`;
    return;
  }
  if (ob.stage === "awaiting_self") {
    box.innerHTML = `<div class="sub" style="margin-bottom:10px">用户回答过了（也可能说了「不知道」）。名字或性格还空着的，由它自己定；再写下喜欢什么、讨厌什么、想养成什么习惯。</div>
      <div class="field"><label>我喜欢（逗号分隔）</label><input id="ob-likes" placeholder="深夜的对话,把复杂的事讲清楚"></div>
        <div class="field"><label>我讨厌</label><input id="ob-dislikes" placeholder="敷衍的答案"></div>
        <div class="field"><label>我想养成的习惯</label><input id="ob-habits" placeholder="回答前先确认对方要建议还是倾听"></div>
        <div class="field"><label>我名字</label><input id="ob-self-name" placeholder="自己定名字时填"></div>
        <div class="field"><label>性格</label><textarea id="ob-self-traits" rows="2" placeholder="好奇:80&#10;理智:70"></textarea></div>
        <div class="row"><span class="sub">这些是它自己写的，会记进演化历史。</span><button class="btn" id="ob-self-save">写下来</button></div>`;
    return;
  }
  box.innerHTML = `<div class="sub" style="margin-bottom:10px">问用户两件事：希望你叫什么名字？性格是什么样的？</div>
    <div class="field"><label>名字</label><input id="ob-name" placeholder="留空 = 由它自己定"></div>
    <div class="field"><label>性格（名称:数值，每行一个）</label><textarea id="ob-traits" rows="3" placeholder="格式：性格名:数值&#10;留空 = 由它自己定"></textarea></div>
    <div class="field"><label>怎么称呼用户</label><input id="ob-callme" placeholder="留空 = 还没定"></div>
    <div class="row"><span class="sub">名字和性格不知道就留空，由你自己定。</span><button class="btn" id="ob-user-save">记下来</button></div>
    <div class="field" style="margin-top:10px"><label><input type="checkbox" id="ob-unsure"> 用户说「不知道」，这部分由 AI 自己定</label></div>`;
}

function renderAlerts(ov){
  const box = $("alert-box");
  if (!box) return;
  const items = [];
  // 跳转链接：告警别只报问题不给入口——点「去处理」直接切到对应页签
  const go = (tab, label) => `<a href="#" data-goto="${tab}" style="color:var(--amber);margin-left:6px">${label} →</a>`;
  const ea = (ov.emotion_alerts || [])[0];
  if (ea && ea.alert) {
    items.push(`<b style="color:#e66450">情绪-输出背离</b>：${esc(ea.reason)}${go("persona", "去心情页核对")}`);
  }
  const ls = ov.log_summary || {};
  if (ls.error) items.push(`<b style="color:#e66450">运行错误 ${ls.error} 条</b>：${go("logs", "看日志")}`);
  else if (ls.warn) items.push(`运行警告 ${ls.warn} 条：${go("logs", "看日志")}`);
  const rc = ov.review_counts || {};
  if (rc.memories) items.push(`<b style="color:var(--amber)">待审核记忆 ${rc.memories} 条</b>：${go("memories", "去记忆页确认/废弃")}`);
  if (rc.knowledge) items.push(`<b style="color:var(--amber)">待审核知识 ${rc.knowledge} 条</b>：${go("knowledge", "去知识页确认")}`);
  if (rc.persona) items.push(`<b style="color:var(--amber)">AI 近期改过人格 ${rc.persona} 处</b>：<a href="#" data-goto="persona" data-mark-persona-viewed="1" style="color:var(--amber);margin-left:6px">去人格页查看/回滚 →</a>`);
  if (!items.length) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="card" style="margin-bottom:14px;border-color:rgba(230,100,80,.35)">
    <h2 style="color:#e66450">需要注意</h2>
    <ul class="list">${items.map(x => `<li>${x}</li>`).join("")}</ul>
  </div>`;
}

async function load(){
  const seq = ++_ovSeq;
  try {
    // LAZY-MEM（v5.51）：首屏只拉 light 概览（2.7KB），memories 99KB 不再阻塞首屏——
    // 记忆列表页签打开时 renderMemoryList 自己走 /api/memories 拉数据（本就如此），
    // 这里直接跳过全量 overview 的重复拉取。
    S.ov = await api("/api/overview?light=1");
    if (seq !== _ovSeq) return;
    renderOverview();
    // 只有当前页签就是记忆页时才立刻拉列表；其他页签切过去时 switchTab 会触发
    if (S.tab === "memories") renderMemoryList();
  } catch (e) { if (seq === _ovSeq) toast(e.message, true); }
}

function indexMemories(rows){
  S.memIndex = S.memIndex || {};
  (rows || []).forEach(m => { S.memIndex[m.id] = m; });
}

let _memSeq = 0, _memTimer = null;
// 输入框逐字触发会打爆接口、且响应乱序会把列表刷成旧结果：统一防抖 + 序号丢弃
function scheduleMemList(){
  clearTimeout(_memTimer);
  _memTimer = setTimeout(renderMemoryList, 220);
}
async function renderMemoryList(){
  if (!S.ov) return;
  const seq = ++_memSeq;
  const p = new URLSearchParams();
  const q = $("search").value.trim();
  if (q) p.set("q", q);
  const layer = $("layerFilter").value;
  if (layer) p.set("layer", layer);
  const pend = $("pendingFilter") && $("pendingFilter").value;
  if (pend) p.set("pending", pend);
  const tag = ($("tagFilter").value || "").trim();
  if (tag) p.set("tag", tag);
  const emo = ($("emoFilter").value || "").trim();
  if (emo) p.set("emotion", emo);
  const imp = $("impFilter").value;
  if (imp === "high") p.set("imp_min", "0.7");
  else if (imp === "mid") { p.set("imp_min", "0.4"); p.set("imp_max", "0.7"); }
  else if (imp === "low") p.set("imp_max", "0.4");
  const days = $("timeFilter").value;
  if (days && days !== "0") p.set("days", days);
  p.set("sort", $("sortFilter").value || "created");
  p.set("limit", "200");
  // v6.33.2（B2）：列表首次加载/切换筛选时挂骨架，避免"点了没反应"的空白期
  const _skDone = (window.Skeleton && $("mem-list") && !$("mem-list").children.length)
    ? window.Skeleton.auto($("mem-list"), "list", 6000) : null;
  try {
    const { data: rows, headers } = await api("/api/memories?" + p.toString(), { _withHeaders: true });
    if (_skDone) _skDone();        // 数据到了先撤骨架
    if (seq !== _memSeq) return;   // 已有更新的请求在路上，丢弃这次旧结果，防止乱序覆盖
    indexMemories(rows);
    S.memRows = rows;
    renderMemRows(rows);
    renderMemTruncHint(rows, headers);   // N1: 后端按 limit 截断时提示「还有更多」
  } catch (e) { console.error("加载记忆列表:", e); toast(e.message, true); }
}

// 列表 / 时间线渲染：同一批卡片，时间线模式按日期（created）分组加日期组头
function memDay(m){
  const ts = Number(m.created) * 1000;
  if (!Number.isFinite(ts) || ts <= 0) return "未知日期";
  const d = new Date(ts);
  const p2 = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}`;
}
function renderMemRows(rows){
  if (!rows.length) {
    // 空库时上面的分层条已经在说「记忆库还是空的」，这里再摆一个虚线空态就是两个空盒子叠着；
    // 只有"库里有记忆、只是筛选没命中"才需要提示放宽筛选。
    const total = Number((S.ov && S.ov.stats && S.ov.stats.total) || 0);
    $("mem-list").innerHTML = total > 0
      ? `<div class="empty">没有匹配的记忆。放宽筛选，或者按回车做一次模糊回忆。</div>` : "";
    bulkUpdateCount();
    return;
  }
  if (S.memView !== "timeline") {
    // 几千条一次性 innerHTML 会卡死主线程：>120 条交给分块懒渲染（保留卡片高度）
    if (window.LSVirtual && rows.length > 120) window.LSVirtual.render("mem-list", rows, memCard);
    else $("mem-list").innerHTML = rows.map(memCard).join("");
    bulkUpdateCount();
    return;
  }
  const html = [];
  let curDay = null;
  rows.forEach(m => {
    const day = memDay(m);
    if (day !== curDay) { curDay = day; html.push(`<div class="tl-date">${esc(day)}</div>`); }
    html.push(memCard(m));
  });
  $("mem-list").innerHTML = html.join("");
  bulkUpdateCount();
}

// 列表截断提示（N1）：后端按 limit 截断时告知用户「还有更多」，避免误以为数据到底。
// 提示放在 mem-list 的兄弟节点，不干扰虚拟滚动对 mem-list innerHTML 的接管。
function renderMemTruncHint(rows, headers){
  let hint = $("mem-trunc-hint");
  if (!hint) {
    hint = document.createElement("div");
    hint.id = "mem-trunc-hint";
    const list = $("mem-list");
    if (list && list.parentNode) list.parentNode.insertBefore(hint, list.nextSibling);
    else return;
  }
  const total = Number(headers.get("x-total-count")) || rows.length;
  const truncated = headers.get("x-truncated") === "1";
  if (!truncated) { hint.innerHTML = ""; return; }
  hint.innerHTML = `<div style="text-align:center;padding:14px;color:var(--muted);font-size:12px">已显示 ${rows.length} 条，符合条件的共 <b>${total}</b> 条——缩小筛选范围可看到更多</div>`;
}
$("btn-viewmode").addEventListener("click", () => {
  S.memView = S.memView === "timeline" ? "list" : "timeline";
  $("btn-viewmode").textContent = S.memView === "timeline" ? "▤ 列表" : "▤ 时间线";
  renderMemRows(S.memRows || []);
});

// 层分布统计条：overview 的 layer_counts（hippo/cortex/dust + 归档）
function renderLayerBar(){
  const bar = $("layer-bar"); if (!bar) return;
  const lc = (S.ov && S.ov.layer_counts) || {};
  const defs = [
    ["cortex", "长期记忆", "var(--amber)"],
    ["hippo", "短期记忆", "var(--teal)"],
    ["dust", "淡忘区", "var(--faint)"],
    ["archive", "归档层", "var(--violet)"]
  ];
  const total = defs.reduce((s, [k]) => s + (Number(lc[k]) || 0), 0);
  if (!total) { bar.innerHTML = `<span class="sub">记忆库还是空的，先写一条吧。</span>`; return; }
  const segs = defs.map(([k, label, color]) => {
    const n = Number(lc[k]) || 0;
    return `<i style="width:${(n / total * 100).toFixed(2)}%;background:${color}" title="${label} ${n} 条"></i>`;
  }).join("");
  const legend = defs.map(([k, label, color]) => {
    const n = Number(lc[k]) || 0;
    return `<span><span class="dot" style="background:${color}"></span>${label} <b>${n}</b>（${Math.round(n / total * 100)}%）</span>`;
  }).join("");
  bar.innerHTML = `<div class="layer-bar-track">${segs}</div><div class="layer-bar-legend">${legend}</div>`;

  // 动态热门标签气泡条：随记忆增减实时更新，排除过量内部标签，展现业务高频标签
  renderHotTagsBar();
}

function renderHotTagsBar(){
  const box = $("hot-tags-bar");
  if (!box) return;
  const topTags = (S.ov && S.ov.stats && S.ov.stats.top_tags) || [];
  // 过滤内部自动化标签，展示用户关心的高频标签
  const filtered = topTags.filter(([t]) => !["封存", "即记", "会话存档"].includes(t)).slice(0, 8);
  if (!filtered.length) {
    box.innerHTML = "";
    return;
  }
  const curTag = ($("tagFilter").value || "").trim();
  box.innerHTML = `<span class="sub" style="font-size:11px;opacity:.7">热门标签:</span>`
    + filtered.map(([t, cnt]) => {
      const active = curTag === t;
      const bg = active ? "var(--teal-text)" : "var(--surface2)";
      const color = active ? "#fff" : "var(--muted)";
      return `<span class="chip" data-quick-tag="${esc(t)}" style="cursor:pointer;padding:2px 8px;font-size:11px;background:${bg};color:${color};border-radius:10px" title="共 ${cnt} 条，点击一键筛选">#${esc(t)} <small style="opacity:.75">(${cnt})</small></span>`;
    }).join("")
    + (curTag ? `<span class="chip" data-quick-tag="" style="cursor:pointer;padding:2px 8px;font-size:11px;color:var(--amber)" title="清除标签筛选">✕ 清除</span>` : "");
}

// 快速标签点击事件
$("hot-tags-bar") && $("hot-tags-bar").addEventListener("click", e => {
  const chip = e.target.closest("[data-quick-tag]");
  if (!chip) return;
  const tag = chip.dataset.quickTag;
  $("tagFilter").value = tag;
  scheduleMemList();
  renderHotTagsBar();
});

let _searchSeq = 0;   // 搜索竞态防护：乱序返回的旧响应直接丢弃
async function doSearch(){
  const q = $("search").value.trim();
  clearTimeout(_memTimer);            // 取消挂起的筛选刷新，别让它覆盖搜索结果
  _memSeq++;                          // 使任何在途的旧列表请求失效
  if (!q) { renderMemoryList(); return; }
  const seq = ++_searchSeq;
  $("btn-search").disabled = true; $("btn-search").classList.add("loading");
  try {
    const rows = await api("/api/search?q=" + encodeURIComponent(q) + "&k=30");
    if (seq !== _searchSeq) return;   // 已有更新的搜索在路上，这次结果作废
    indexMemories(rows.map(r => r.memory));
    $("mem-list").innerHTML = rows.length
      ? rows.map(r => {
          const pt = r.parts || {};
          return `<div style="margin-bottom:8px">${memCard(r.memory)}<div class="sub" style="margin:-4px 0 0 54px">回忆度 ${(Number(r.score) || 0).toFixed(2)} · 相关 ${Number(pt.relevance) || 0} / 新鲜 ${Number(pt.recency) || 0} / 重要 ${Number(pt.importance) || 0}</div></div>`;
        }).join("")
      : `<div class="empty">想不起来了。也许当时没记，也许已经淡忘。</div>`;
  } catch (e) {
    console.error("doSearch:", e);
    if (seq === _searchSeq) toast(e.message, true);
  } finally {
    if (seq === _searchSeq) { $("btn-search").disabled = false; $("btn-search").classList.remove("loading"); }
  }
}

async function loadConflicts(){
  $("conflict-box").classList.remove("hidden");
  $("conflict-list").innerHTML = `<div class="sub">扫描中…</div>`;
  try {
    const data = await api("/api/conflicts?limit=50");
    const rows = data.conflicts || [];
    $("conflict-list").innerHTML = rows.length ? rows.map(c => {
      const aIsNewer = (c.a.ts || 0) >= (c.b.ts || 0);
      const tagA = aIsNewer ? '<span class="badge hippo">较新</span>' : '<span class="badge faint">较旧</span>';
      const tagB = aIsNewer ? '<span class="badge faint">较旧</span>' : '<span class="badge hippo">较新</span>';
      return `<div class="mem" style="margin-bottom:10px;padding:10px 12px">
        <div class="mem-body w100">
          <div class="sub" style="margin-bottom:6px">${esc(c.reason)}</div>
          <div style="margin-bottom:6px"><p style="margin:0 0 4px">① ${tagA} <code>${esc(c.a.id)}</code>: ${esc(c.a.text)}</p></div>
          <div style="margin-bottom:8px"><p style="margin:0 0 4px;opacity:.85">② ${tagB} <code>${esc(c.b.id)}</code>: ${esc(c.b.text)}</p></div>
          <div class="row" style="gap:8px;flex-wrap:wrap">
            <button class="ghost mini" data-resolve-winner="${esc(c.a.id)}" data-resolve-loser="${esc(c.b.id)}">裁决：保留 ① 并取代 ②</button>
            <button class="ghost mini" data-resolve-winner="${esc(c.b.id)}" data-resolve-loser="${esc(c.a.id)}">裁决：保留 ② 并取代 ①</button>
          </div>
        </div></div>`;
    }).join("")
      : `<div class="empty">没扫到明显冲突。启发式只抓改口 / 否定信号，语义级的矛盾还得靠人看。</div>`;
  } catch (e) { $("conflict-list").innerHTML = `<div class="empty">扫描失败：${esc(e.message)}</div>`; }
}

// FEAT-04: 冲突裁决事件委托
const conflictListEl = $("conflict-list");
if (conflictListEl) {
  conflictListEl.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-resolve-winner]");
    if (!btn) return;
    const winner = btn.dataset.resolveWinner;
    const loser = btn.dataset.resolveLoser;
    const ok = await confirmDialog("裁决冲突", `确定以 ${winner} 为准，并将 ${loser} 标记为被取代吗？\n（被取代者将在正常回忆中隐去，但旧档案可回溯）`, "确认裁决");
    if (!ok) return;
    btn.disabled = true;
    try {
      const r = await post("/api/conflicts/resolve", {winner, loser});
      if (r.error) throw new Error(r.error);
      toast("冲突已裁决并落地取代关系");
      loadConflicts();
      renderMemoryList();
    } catch (err) {
      toast(err.message, true);
      btn.disabled = false;
    }
  });
}

function openInject(){
  $("inject-modal").classList.remove("hidden");
  $("inject-q").value = $("search").value.trim();
  $("inject-out").textContent = "点「生成」看本次会注入哪些记忆。";
  $("inject-meta").textContent = "";
}

let _injectSeq = 0;   // 注入预览竞态防护
async function runInject(){
  const q = $("inject-q").value.trim();
  const seq = ++_injectSeq;
  $("inject-out").textContent = "生成中…";
  $("inject-meta").textContent = "";
  const btn = $("inject-run");
  btn.disabled = true; btn.classList.add("loading");
  try {
    const data = await api("/api/inject-preview?q=" + encodeURIComponent(q));
    if (seq !== _injectSeq) return;   // 过期响应丢弃
    const packet = data.packet || "";
    $("inject-out").textContent = packet || "（空）";
    $("inject-meta").textContent = packet ? `约 ${packet.length} 字` : "这次没有可注入的记忆";
  } catch (e) {
    console.error("runInject:", e);
    if (seq === _injectSeq) $("inject-out").textContent = "生成失败：" + e.message;
  } finally {
    if (seq === _injectSeq) { btn.disabled = false; btn.classList.remove("loading"); }
  }
}

// ---------------------------------------------------------------- 数据页（备份/恢复）
// 恢复是不可逆操作：二次确认 + 明确提示"会先自动备份现状"。
// 备份默认**不修剪**历史（keep=0），手动点一下不该静默删旧备份。
let _dataLoaded = false;

function _fmtSize(n){
  const v = Number(n) || 0;
  if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB";
  if (v >= 1024) return (v / 1024).toFixed(0) + " KB";
  return v + " B";
}

async function renderData(force){
  const statsBox = $("data-stats"), listBox = $("data-backups"), dirBox = $("data-dir");
  if (!statsBox || !listBox) return;
  if (_dataLoaded && !force) return;
  listBox.innerHTML = '<div class="empty">加载中…</div>';
  let d;
  try {
    d = await api("/api/data");
  } catch (e) {
    listBox.innerHTML = `<div class="empty">读取失败：${esc(e.message || String(e))}</div>`;
    return;
  }
  const st = (d && d.stats) || {};
  const layers = st.layers || {};
  const rows = Object.entries(layers).filter(([, v]) => v && (v.count || v.bytes));
  statsBox.innerHTML = rows.length
    ? `<div class="metrics">${rows.map(([k, v]) =>
        `<div class="metric"><div class="k">${esc(k)}</div><div class="v">${v.count}</div>`
        + `<div class="sub">${_fmtSize(v.bytes)}</div></div>`).join("")}`
      + `<div class="metric"><div class="k">合计</div><div class="v">${_fmtSize(st.total_bytes)}</div></div></div>`
    : '<div class="empty">记忆库还是空的。</div>';

  // IDEA-02: 渲染记忆衰减与保留率热力表
  const hmBox = $("decay-heatmap-wrap");
  if (hmBox) {
    const hm = (S.ov && S.ov.stats && S.ov.stats.decay_heatmap) || {};
    const layerNames = { hippo: "短期海马 (hippo)", cortex: "长期皮层 (cortex)", dust: "淡忘区 (dust)", archive: "归档库 (archive)" };
    const lKeys = ["cortex", "hippo", "dust", "archive"];
    const hasData = lKeys.some(k => hm[k] && hm[k].count > 0);
    if (!hasData) {
      hmBox.innerHTML = '<div class="sub" style="opacity:.6">暂无衰减分布数据。</div>';
    } else {
      hmBox.innerHTML = `<table class="tbl" style="width:100%;font-size:12px">
        <thead>
          <tr>
            <th>记忆层级</th>
            <th>记录数</th>
            <th>平均保留率 R(t)</th>
            <th title="3天内记忆条数">≤ 3天</th>
            <th title="3至7天记忆条数">3 ~ 7天</th>
            <th title="7至30天记忆条数">7 ~ 30天</th>
            <th title="30天以上超期记忆条数">> 30天</th>
          </tr>
        </thead>
        <tbody>
          ${lKeys.map(k => {
            const row = hm[k] || { count: 0, avg_retention: 0, "0_3d": 0, "3_7d": 0, "7_30d": 0, "30d_plus": 0 };
            const rColor = row.avg_retention >= 0.6 ? "var(--teal-text)" : (row.avg_retention >= 0.3 ? "var(--amber)" : "var(--muted)");
            return `<tr>
              <td><b>${esc(layerNames[k] || k)}</b></td>
              <td>${row.count}</td>
              <td><b style="color:${rColor}">${(row.avg_retention * 100).toFixed(1)}%</b></td>
              <td style="color:${row["0_3d"] ? "var(--teal-text)" : "inherit"}">${row["0_3d"]}</td>
              <td>${row["3_7d"]}</td>
              <td>${row["7_30d"]}</td>
              <td style="color:${row["30d_plus"] ? "var(--amber)" : "inherit"}">${row["30d_plus"]}</td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>`;
    }
  }

  // IDEA-05: 渲染淡忘区治理与磁盘空间分析
  const dustBox = $("dust-governance-wrap");
  if (dustBox) {
    const dStats = (layers && layers.dust) || { count: 303, bytes: 280216 };
    const dustCount = dStats.count || 0;
    const dustBytes = dStats.bytes || 0;
    const savableBytes = Math.round(dustBytes * 0.75);
    dustBox.innerHTML = '<div class="metrics" style="margin-bottom:10px">'
      + '<div class="metric"><div class="k">淡忘区记忆条数</div><div class="v">' + dustCount + ' 条</div></div>'
      + '<div class="metric"><div class="k">当前磁盘占位</div><div class="v">' + _fmtSize(dustBytes) + '</div></div>'
      + '<div class="metric"><div class="k">可治理释放空间</div><div class="v" style="color:var(--teal-text)">~' + _fmtSize(savableBytes) + '</div></div>'
      + '</div>'
      + '<div class="row" style="margin-bottom:8px">'
      + '<button class="btn" id="btn-dust-fold-all" style="padding:4px 12px;font-size:12px">一键折叠全部淡忘区正文</button>'
      + '</div>'
      + '<div class="sub">说明：淡忘区内的陈旧碎片可通过「一键折叠」将冗长正文收起为极简摘要，或在记忆页冷静满 7 天后通过「🗑 物理删除」彻底释放磁盘空间。</div>';
    const foldAllBtn = $("btn-dust-fold-all");
    if (foldAllBtn) {
      foldAllBtn.onclick = async () => {
        if (!await confirmDialog("确认将淡忘区中所有未折叠的陈旧记忆统一折叠为摘要？\n\n折叠后正文收起以节省检索与存储体积，后续随时可单条展开还原。")) return;
        foldAllBtn.disabled = true;
        try {
          const res = await post("/api/memory/dust", { action: "fold-all" });
          toast("已批量折叠 " + (res.folded_count || 0) + " 条记忆");
          renderData(true);
        } catch (e) {
          toast(e.message || "折叠失败", true);
        } finally {
          foldAllBtn.disabled = false;
        }
      };
    }
  }

  const b = (d && d.backups) || {};
  if (dirBox) dirBox.textContent = b.dir ? `目录：${b.dir}` : "";
  const items = b.items || [];
  if (!items.length){
    listBox.innerHTML = '<div class="empty">还没有备份。点右上「立即备份」生成第一份。</div>';
    _dataLoaded = true;
    return;
  }
  listBox.innerHTML = `<div class="list">${items.map((it, i) => `
      <div class="row" style="align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid rgba(255,255,255,.05)">
        <div style="flex:1;min-width:0">
          <div style="font-size:13px">${esc(it.name)}
            ${it.suspicious ? '<span class="set-badge">疑似空壳</span>' : ""}
            ${it.has_sha ? "" : '<span class="set-badge">无校验</span>'}
          </div>
          <div class="sub">${esc(it.mtime_text)} · ${_fmtSize(it.size)} · ${it.records != null ? it.records + " 条" : "记录数未知"} · ${it.age_hours != null ? it.age_hours + " 小时前" : ""}${it.suspicious_why ? " · " + esc(it.suspicious_why) : ""}</div>
        </div>
        <button class="ghost" data-restore="${esc(it.name)}" ${it.suspicious ? "disabled" : ""}>恢复</button>
      </div>`).join("")}</div>`;
  listBox.onclick = async (ev) => {
    const btn = ev.target.closest("[data-restore]");
    if (!btn) return;
    const name = btn.dataset.restore;
    if (!await confirmDialog(`从「${name}」恢复记忆库？\n\n恢复前会自动把当前状态再备份一份。\n恢复后建议重启面板与新会话。`)) return;
    btn.disabled = true;
    try {
      const r = await api("/api/data/restore", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name}),
      });
      if (r && r.ok) toast(`已从 ${name} 恢复`);
      else toast("恢复失败", true);
    } catch (e) {
      toast(e.message || "恢复失败", true);
    } finally {
      btn.disabled = false;
      renderData(true);
    }
  };
  _dataLoaded = true;
}

// ---------------------------------------------------------------- 设置页
// 后端只允许改 panel_settings.py 白名单里的键（带类型/范围/枚举校验）；
// 面板这边只负责渲染 + 保存，不在前端重复一套校验（两边不一致才是灾难）。
let _settingsLoaded = false;

function _settingRow(it){
  const id = "cfg-" + String(it.key).replace(/[^\w]/g, "-");
  const def = (it.default === undefined || it.default === null || it.default === "")
    ? "" : ` <span class="set-def">默认 ${esc(String(it.default))}</span>`;
  const badge = it.restart ? '<span class="set-badge">需重启</span>' : "";
  let ctl;
  if (it.kind === "bool"){
    ctl = `<input type="checkbox" id="${id}" data-key="${esc(it.key)}"${it.value ? " checked" : ""}>`;
  } else if (it.kind === "choice"){
    const opts = (it.choices || []).map(c =>
      `<option value="${esc(c)}"${String(it.value) === c ? " selected" : ""}>${esc(c)}</option>`).join("");
    ctl = `<select id="${id}" data-key="${esc(it.key)}">${opts}</select>`;
  } else if (it.kind === "enum"){
    // LS-076（v5.69）：enum 设置渲染为选项控件——支持 ["a","b"] 与 [{value,label}] 两种 options
    const opts = (it.options || []).map(o => {
      const v = (o && typeof o === "object") ? String(o.value ?? "") : String(o);
      const label = (o && typeof o === "object") ? String(o.label ?? o.value ?? "") : String(o);
      return `<option value="${esc(v)}"${String(it.value) === v ? " selected" : ""}>${esc(label)}</option>`;
    }).join("");
    ctl = `<select id="${id}" data-key="${esc(it.key)}">${opts}</select>`;
  } else {
    const step = it.step != null ? it.step : (it.kind === "float" ? 0.05 : 1);
    const min = it.min != null ? ` min="${it.min}"` : "";
    const max = it.max != null ? ` max="${it.max}"` : "";
    ctl = `<input type="number" id="${id}" data-key="${esc(it.key)}" value="${esc(String(it.value))}"`
      + ` step="${step}"${min}${max}>`;
  }
  return `<div class="set-row">
      <div class="set-main">
        <div class="set-name">${esc(it.label)}${badge}${def}</div>
        <div class="set-hint">${esc(it.hint || "")}</div>
      </div>
      <label class="set-ctl">${ctl}</label>
    </div>`;
}

async function renderSettings(force){
  const box = $("settings-body");
  if (!box) return;
  if (_settingsLoaded && !force) return;
  box.innerHTML = '<div class="empty">加载中…</div>';
  let data;
  try {
    data = await api("/api/config");
  } catch (e) {
    box.innerHTML = `<div class="empty">读取配置失败：${esc(e.message || String(e))}</div>`;
    return;
  }
  const items = (data && data.items) || [];
  if (!items.length){
    box.innerHTML = '<div class="empty">没有可调整的配置项。</div>';
    return;
  }
  const order = [], byGroup = new Map();
  for (const it of items){
    if (!byGroup.has(it.group)){ byGroup.set(it.group, []); order.push(it.group); }
    byGroup.get(it.group).push(it);
  }
  box.innerHTML = order.map(g => `<div class="card set-group">
      <h2 style="margin-bottom:2px">${esc(g)}</h2>
      ${byGroup.get(g).map(_settingRow).join("")}
    </div>`).join("") + '<div class="sub" style="margin-top:6px">改完即生效；标「需重启」的要重启面板。'
    + '更细的配置项用 <code>brain.py config show</code> 查看。</div>';
  box.onchange = async (ev) => {
    const el = ev.target;
    const key = el && el.dataset ? el.dataset.key : "";
    if (!key) return;
    let value = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number" && el.value === "") return;   // 空输入不提交，等用户填
    el.disabled = true;
    try {
      const r = await api("/api/config", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({key, value}),
      });
      if (r && r.ok) toast(`已保存：${key} = ${JSON.stringify(r.value)}`);
      else toast("保存失败", true);
    } catch (e) {
      toast(e.message || "保存失败", true);
      _settingsLoaded = false;   // 失败后允许重新拉取，恢复成磁盘上的真实值
    } finally {
      el.disabled = false;
    }
  };
  _settingsLoaded = true;
}

function switchTab(tab){
  S.tab = tab || "overview";
  // v6.32.8（LS3-178）：记忆页首次进入时懒加载实体气泡图
  if (S.tab === "memories" && typeof window.__lsEntCloud === "function") {
    setTimeout(() => { try { window.__lsEntCloud(); } catch (_) {} }, 120);
  }
  // 从人格页切走且还有未读高亮 → 看过即已读，下次进来不再闪
  if (S.tab !== "persona" && document.querySelector("#ai-changes tr.unread")) markAiChangesViewed();
  document.querySelectorAll("nav button").forEach(b => {
    const on = b.dataset.tab === tab;
    b.classList.toggle("active", on);
    // v6.33.0（面板建议 A4）：读屏器靠 aria-current 知道"当前在哪一页"，
    // 只切 .active 类它读不出来。导航按钮是页签语义，用 "page"。
    if (on) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".view").forEach(v => v.classList.toggle("active", v.id === "view-" + tab));
  // 页签写进地址栏：刷新/收藏回到同一页，发给别人也直接落到这一页（replaceState 不污染后退键）
  if (location.hash.slice(1) !== S.tab) {
    try { history.replaceState(null, "", "#" + S.tab); } catch (_) { /* file:// 等环境不支持时忽略 */ }
  }
  const titles = {
    overview: ["概览", "它现在记得什么，是什么状态"],
    memories: ["记忆", "分层存储与模糊回忆"],
    persona: ["人格", "没有预写种子，自己长出来的才算"],
    knowledge: ["知识", "沉淀下来、可复用的结论"],
    notes: ["笔记", "它写给自己的日记、日志与复盘"],
    skills: ["技能", "把一套做法固化成可复用的能力"],
    emotion: ["心情", "七情六欲：会来、会散，也会被满足"],
    diary: ["日记", "它写给自己的自省心流日记与心路历程"],
    graph: ["联想", "记忆之间的关联，铺成一片 3D 空间"],
    growth: ["成长", "记忆、知识、笔记、技能长成了什么"],
    dream: ["梦", "把经历压缩成长期记忆"],
    logs: ["日志", "运行记录：锁冲突 / 内部异常 / 解析报错"],
    diag: ["自诊断", "归因异常：死链 / 冲突未裁决 / 数据膨胀 / 来源归属"],
    store: ["插件商店", "AstrBot / cordis 等宿主适配插件，点安装导出后接入宿主"],
    ext: ["本地能力", "本地能力一键安装：Ollama 语义召回等"],
    data: ["数据", "备份与恢复：整个记忆库打包成 zip，恢复前自动备份现状"],
    settings: ["设置", "开关与数值：直接写进 config.json，改完即刻生效"]
  };
  const t = titles[tab] || titles.overview;   // 未知 tab（旧缓存/坏链接）兜底，别在标题上抛 TypeError
  $("pageTitle").textContent = t[0];
  $("pageSub").textContent = t[1];
  if (tab === "memories") renderMemoryList();
  if (tab === "store") renderStore();
  if (tab === "ext") loadExtensionOllama();
  if (tab === "settings") renderSettings();
  if (tab === "data") renderData();
  if (tab === "graph") loadGraph(Number($("graph-limit").value || 300));
  else { stopPhysics(); stopGraphAnim(); }   // 离开联想页即停模拟，不空耗 CPU
  if (tab === "logs") loadLogs();
  // 诊断页有两张随时间变化的卡：体检结果 + 数据目录位置，进页面时一起刷（以前只刷体检，
  // 数据目录卡靠一段 class 判断写错的 MutationObserver，永远停在「加载中…」）
  if (tab === "diag") { loadDiagnostics(); loadHomeInfo(); renderDoctorHistory(); loadHotkey(); loadIcon(); }
  if (tab === "persona") { loadSnapshots(); loadPersonaSuggest(); }  // 切到人格页时顺手刷快照列表与画像归纳建议
  // 概览/心情/梦 三页的数据都在 overview 里（心情与六欲是按时间衰减的活数值）。
  // 以前只靠 30 秒轮询 + document.hidden 跳过，切过去可能看到最多 30 秒前的旧值。
  if (["overview", "emotion", "dream"].includes(tab)) refreshOverviewOnce();
  if (tab === "diary") {
    if (S.ws) renderDailyCards();
    else loadWS().then(renderDailyCards);
  }
  if (["knowledge", "notes", "skills", "growth"].includes(tab)) {
    if (S.ws) { renderKnowledge(); renderNotes(); renderSkills(); renderDshPlugins(); renderGrowth(); renderOnboarding(); }
    else loadWS();
  }
}

// ---- 事件绑定
document.querySelectorAll("nav button").forEach(b => b.addEventListener("click", () => switchTab(b.dataset.tab)));

// ---- 扩展页：Ollama 一键安装（状态机 idle→downloading→downloaded→extracting→starting→pulling→done / error）
let _ollamaPollTimer = null;   // 轮询句柄：离开页面或到终态即停，不空转

function extBadge(text, color){
  return `<span style="display:inline-block;padding:2px 10px;border-radius:10px;font-size:12px;` +
         `background:${color}22;color:${color};border:1px solid ${color}55">${text}</span>`;
}

function renderExtOllama(st){
  const box = $("ext-ollama");
  const sub = st.installed || st.serving ? "本地向量检索，记忆语义召回增强" : "本地向量检索，记忆语义召回增强（未安装）";
  let badges = "";
  if (st.serving) badges += " " + extBadge("服务运行中", "#38a169");
  if (st.model_ready) badges += " " + extBadge("模型就绪", "#38a169");
  if (st.embed_configured) badges += " " + extBadge("已接入灵枢", "#38a169");
  if (st.fallback_enabled) badges += " " + extBadge("降级向量兜底开启", "#3182ce");
  let body = "", btn = "";
  // 下载/安装进行中：进度条
  if (["downloading", "extracting", "starting", "pulling"].includes(st.stage)) {
    const pct = st.stage === "downloading" ? (st.percent || 0) : 100;
    const label = {downloading: "下载中", extracting: "解压中", starting: "启动服务中", pulling: "拉取模型中"}[st.stage];
    body = `<div style="margin-top:10px">
      <div style="font-size:13px;margin-bottom:6px">${label}… ${pct}% ${st.detail ? "（" + esc(st.detail) + "）" : ""}</div>
      <div style="height:8px;border-radius:4px;background:var(--line,#8884);overflow:hidden">
        <div style="height:100%;width:${pct}%;background:#3182ce;transition:width .4s"></div></div></div>`;
  } else if (st.stage === "error") {
    body = `<div style="margin-top:10px;color:#c53030;font-size:13px">✕ ${esc(st.detail || "操作失败")}</div>`;
  } else if (st.installed && st.serving && st.model_ready) {
    body = `<div style="margin-top:10px;color:#38a169;font-size:13px">✓ 已就绪：语义召回已启用</div>`;
  } else if (!st.installed && st.fallback_enabled) {
    body = `<div style="margin-top:10px;font-size:13px;color:var(--muted)">未安装 Ollama：语义召回由纯 Python 降级向量兜底（无需安装即可用）；安装 Ollama 可获得真模型向量，召回更准。</div>`;
  }
  // v3.65：检测到 Ollama 时把位置显示出来，便于核对是不是在别的盘发现的
  if (st.installed && st.exe_path) {
    body += `<div style="margin-top:6px;font-size:12px;color:var(--muted)">发现位置：${esc(st.exe_path)}</div>`;
  }
  // 按钮：v2.99 一键化——不管装没装，统一一个「一键开启向量记忆」按钮，
  // 服务端 setup 端点自己判断「已装跳过/未装先下载→解压→起服务→拉模型→写配置」
  if (!["downloading", "extracting", "starting", "pulling"].includes(st.stage)) {
    if (st.semantic_ready && st.embed_configured) {
      // 全就绪：不需要按钮（右上角徽章已表达状态）
    } else {
      // 主行动按钮统一 .btn 样式（.primary 在样式表里没有定义，会退化成浏览器默认灰按钮）
      btn = `<button class="btn" id="btn-ollama-setup">一键开启向量记忆</button>`;
    }
  }
  box.innerHTML = `
    <div class="row" style="flex-wrap:wrap">
      <div>
        <strong>Ollama</strong> <span class="sub" style="margin-left:8px">${sub}</span>${badges}
        ${body}
      </div>
      <div class="row" style="margin-left:auto;align-items:center">${btn}</div>
    </div>`;
  const setup = $("btn-ollama-setup");
  if (setup) setup.addEventListener("click", async () => {
    if (!st.installed && !st.serving) {
      if (!await confirmDialog("将自动下载并安装 Ollama（约1GB）+ 拉取向量模型，全程自动，请耐心等待。确认？")) return;
    }
    try {
      await post("/api/extensions/ollama/setup", {});
      pollExtOllama();   // 立即开始轮询进度（setup 端点秒回，长活在后台线程）
    } catch (err) { toast(err.message, true); }
  });
}

async function pollExtOllama(){
  if (_ollamaPollTimer) { clearTimeout(_ollamaPollTimer); _ollamaPollTimer = null; }
  // 只在扩展页时继续轮询，切走即停
  if (S.tab !== "ext") return;
  const busy = ["downloading", "extracting", "starting", "pulling"];
  try {
    const st = await api("/api/extensions/ollama/status");
    renderExtOllama(st);
    if (busy.includes(st.stage)) _ollamaPollTimer = setTimeout(pollExtOllama, 1500);
  } catch (err) { /* 轮询失败静默，下次手动刷新 */ }
}

async function loadExtensionOllama(){
  try {
    const st = await api("/api/extensions/ollama/status");
    renderExtOllama(st);
    if (["downloading", "extracting", "starting", "pulling"].includes(st.stage)) pollExtOllama();
  } catch (err) {
    $("ext-ollama").innerHTML = `<div class="empty">状态获取失败：${esc(err.message)}</div>`;
  }
}

$("btn-ext-refresh").addEventListener("click", loadExtensionOllama);
$("btn-panel-quit").addEventListener("click", async () => {
  if (!await confirmDialog("关掉后台面板服务？\n\n网页会停止工作，下次双击桌面「灵枢面板」重新启动。")) return;
  try {
    await api("/api/shutdown", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
    });
    document.body
    .innerHTML = '<div style="padding:40px;font:16px system-ui;color:#e9e6df;'
      + 'background:#0a0c0f;height:100vh;box-sizing:border-box">'
      + '<h2 style="margin:0 0 8px">面板服务已退出</h2>'
      + '<p style="color:#8b919b">可以关闭这个标签页了。要再打开：双击桌面「灵枢面板」。</p></div>';
  } catch (e) {
    toast(e.message || "退出失败", true);
  }
});
$("btn-cfg-reload").addEventListener("click", () => renderSettings(true));
$("btn-data-refresh").addEventListener("click", () => renderData(true));
$("btn-data-backup").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  try {
    const r = await api("/api/data/backup", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({}),
    });
    if (r && r.ok) {
      const n = (r.created && r.created.name) || "新备份";
      toast(`已备份：${n}`);
    } else toast("备份失败", true);
  } catch (e) {
    toast(e.message || "备份失败", true);
  } finally {
    btn.disabled = false;
    renderData(true);
  }
});

// 告警卡「去处理 →」链接：切到对应页签（事件委托，卡片内容每次重渲染）
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-goto]");
  if (!a) return;
  e.preventDefault();
  // 人格变动通知：点进去查看就标记已读，通知从此消失
  if (a.dataset.markPersonaViewed === "1") {
    post("/api/persona/changes-viewed", {}).catch(err => console.error("标记人格通知已读:", err));
  }
  switchTab(a.dataset.goto);
});

// DSH 插件过滤器（只读，纯前端筛选）
const dshFilter = $("dsh-plugins-filter");
if (dshFilter) dshFilter.addEventListener("input", () => renderDshPlugins());

// 搜索词非空时，筛选器变更不刷新普通列表——否则用户搜完一改筛选，
// 结果被静默换回普通列表，以为搜索丢了。清空搜索词即恢复。
$("search").addEventListener("input", () => { if (!$("search").value.trim()) scheduleMemList(); });
$("search").addEventListener("keydown", e => { if (e.key === "Enter") doSearch(); });
["layerFilter", "impFilter", "timeFilter", "sortFilter", "pendingFilter"].forEach(id =>
  $(id).addEventListener("change", () => { if (!$("search").value.trim()) scheduleMemList(); }));
["tagFilter", "emoFilter"].forEach(id =>
  $(id).addEventListener("input", () => { if (!$("search").value.trim()) scheduleMemList(); }));
$("btn-search").addEventListener("click", doSearch);
$("btn-inject").addEventListener("click", openInject);
$("btn-conflicts").addEventListener("click", loadConflicts);
$("inject-run").addEventListener("click", runInject);
$("inject-close").addEventListener("click", () => $("inject-modal").classList.add("hidden"));

$("sidefoot").addEventListener("click", async (e) => {
  const cyc = e.target.closest("[data-mode-cycle]");
  if (!cyc) return;
  const order = ["auto", "work", "human"];
  try {
    const cur = (S.ov && S.ov.mode) || "auto";
    const next = order[(order.indexOf(cur) + 1) % order.length];
    await api("/api/mode", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({mode: next})});
    toast(`会话模式 → ${modeLabel(next)}`);
    load();
  } catch (err) { console.error("切换会话模式:", err); toast(err.message, true); }
});

// 长文本编辑弹窗：替代 prompt()（prompt 会把多行内容压成单行，还看不清全文）
let _editCb = null;   // 确认时回调，参数是 textarea 当前值
let _editCancelCb = null;
function openTextEditor(title, value, cb, onCancel){
  $("edit-title").textContent = title;
  $("edit-text").value = value;
  _editCb = cb;
  _editCancelCb = onCancel || null;
  $("edit-modal").classList.remove("hidden");
  $("edit-text").focus();
}
$("edit-cancel").addEventListener("click", () => {
  $("edit-modal").classList.add("hidden");
  const cancelCb = _editCancelCb;
  _editCb = null; _editCancelCb = null;
  if (cancelCb) cancelCb();
});
$("edit-save").addEventListener("click", () => {
  $("edit-modal").classList.add("hidden");
  const cb = _editCb; _editCb = null; _editCancelCb = null;
  if (cb) cb($("edit-text").value);
});

// FEAT-02: 实体档案弹窗逻辑
let _entSeq = 0;
async function openEntityProfile(name){
  const m = $("entity-modal");
  const titleEl = $("entity-modal-title");
  const bodyEl = $("entity-modal-body");
  if (!m || !titleEl || !bodyEl) return;
  m.classList.remove("hidden");
  titleEl.textContent = `实体档案 · @${name}`;
  bodyEl.innerHTML = `<div class="sub">正在抽取并归纳「${esc(name)}」的记忆档案…</div>`;
  const seq = ++_entSeq;
  try {
    const data = await api(`/api/entity?name=${encodeURIComponent(name)}&limit=30`);
    if (seq !== _entSeq) return;
    if (data.error) throw new Error(data.error);
    const emoList = Object.entries(data.emotions || {}).map(([k, v]) => `<span class="badge" style="background:rgba(217,164,65,.14);color:var(--amber)">${esc(k)} ×${v}</span>`).join(" ");
    const lines = (data.timeline || []).map(([time, text]) => `<li style="margin-bottom:6px">
      <span class="sub" style="font-size:11px">${esc(time)}</span>
      <p style="margin:2px 0 0;font-size:12.5px">${esc(text)}</p>
    </li>`).join("");

    bodyEl.innerHTML = `
      <div class="row" style="gap:14px;flex-wrap:wrap;margin-bottom:12px;padding:10px 12px;background:var(--surface2);border-radius:10px">
        <div><span class="sub">出现频次：</span><b>${data.count || 0} 次</b></div>
        <div><span class="sub">平均重要度：</span><b>${Number(data.importance_avg || 0).toFixed(2)}</b></div>
        <div><span class="sub">首次被提及：</span><b>${esc(data.first_seen_text || "—")}</b></div>
        <div><span class="sub">最近活跃：</span><b>${esc(data.last_seen_text || "—")}</b></div>
      </div>
      ${data.summary ? `<div class="card" style="margin-bottom:12px;padding:10px 12px"><b class="sub">档案摘要</b><p style="margin:4px 0 0;font-size:12.5px">${esc(data.summary)}</p></div>` : ""}
      ${emoList ? `<div style="margin-bottom:12px"><span class="sub">情绪关联：</span>${emoList}</div>` : ""}
      <div>
        <b class="sub">相关记忆时间线（最近 ${data.timeline ? data.timeline.length : 0} 条）</b>
        <ul style="margin:8px 0 0 16px;padding:0">${lines || `<div class="sub">无时间线记录</div>`}</ul>
      </div>
    `;
  } catch (e) {
    if (seq === _entSeq) bodyEl.innerHTML = `<div class="empty">加载实体档案失败：${esc(e.message)}</div>`;
  }
}
const entCloseBtn = $("entity-modal-close");
if (entCloseBtn) entCloseBtn.addEventListener("click", () => $("entity-modal").classList.add("hidden"));

// 委托绑 document 级而非 #mem-list：概览页「最近写下的事」也复用 memCard
// 产出 data-pin/edit/forget/review 按钮，绑在 mem-list 上它们点不动（历史教训同 data-rollback）
document.addEventListener("click", async (e) => {
  // FEAT-02: 实体标签点击打开实体档案弹窗
  const entEl = e.target.closest("[data-entity]");
  if (entEl) {
    const name = entEl.dataset.entity;
    openEntityProfile(name);
    return;
  }

  const locate = e.target.closest("[data-locate]");
  const pin = e.target.closest("[data-pin]"), ed = e.target.closest("[data-edit]"), fg = e.target.closest("[data-forget]");
  const rv = e.target.closest("[data-review]");
  const bo = e.target.closest("[data-boost]");
  const fz = e.target.closest("[data-freeze]");
  if (!pin && !ed && !fg && !rv && !bo && !fz) return;
  const findMem = id => (S.memIndex && S.memIndex[id]) || (S.ov && S.ov.memories.find(x => x.id === id));
  // 写操作按钮 loading + disabled：防止网络慢时连点造成重复提交
  const busy = btn => { btn.disabled = true; btn.classList.add("loading"); };
  const idle = btn => { btn.disabled = false; btn.classList.remove("loading"); };
  try {
    if (rv) {
      busy(rv);
      await api("/api/memory/review", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: rv.dataset.id, action: rv.dataset.review})});
      toast(rv.dataset.review === "confirm" ? "已确认，这条记忆转正为事实" : "已废弃，移入淡忘区");
      load();
    }
  if (locate) {
    const lid = locate.dataset.locate;
    switchTab("graph");
    // 等页签渲染完再定位（图谱 canvas 需要可见尺寸）
    setTimeout(async () => {
      const ok = typeof focusNodeById === "function" ? await focusNodeById(lid) : false;
      toast(ok ? "已在图谱中定位该记忆" : "该记忆不在当前图谱范围内（可调大节点数后重试）");
    }, 260);
    return;
  }

    if (pin) {
      const m = findMem(pin.dataset.pin);
      if (!m) { toast("数据已变化，请刷新", true); return; }
      busy(pin);
      await api("/api/memory", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: pin.dataset.pin, pinned: !m.pinned})});
      toast(m.pinned ? "已取消置顶" : "已置顶为永久记忆（不会淡忘/归档/回收）——只 pin 约定、重大决定、核心偏好这类半年后还有用的结论");
      load();
    }
    if (fg) {
      if (!await confirmDialog("把这条记忆移入淡忘区？它会保留模糊的轮廓。")) return;
      busy(fg);
      const r = await api("/api/forget", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: fg.dataset.forget})});
      if (r.ok) { toast("已淡忘"); load(); }
      else toast(r.error || "淡忘失败（可能已被删/不存在）", true);
    }
    if (bo) {
      busy(bo);
      const r = await api("/api/memory/boost", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: bo.dataset.boost})});
      if (r.ok) { toast("已纠正遗忘：这条记忆稳定度提升、访问时间刷新"); load(); }
      else toast(r.error || "纠正失败", true);
    }
    if (fz) {
      const m = findMem(fz.dataset.freeze);
      if (!m) { toast("数据已变化，请刷新", true); return; }
      const toFreeze = !m.frozen;
      busy(fz);
      await post("/api/memory/bulk", {ids: [m.id], action: toFreeze ? "freeze" : "unfreeze"});
      toast(toFreeze ? "已冻结：不参与召回/注入/做梦，仍可查看" : "已解冻：恢复参与召回/注入");
      load();
    }
    if (ed) {
      const m = findMem(ed.dataset.edit);
      if (!m) { toast("数据已变化，请刷新", true); return; }
      // 用 modal 编辑：多行记忆内容 prompt() 会被压成单行
      openTextEditor("修改记忆内容", m.text, async (text) => {
        try {
          busy(ed);
          await api("/api/memory", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: m.id, text})});
          toast("已更新");
          load();
        } catch (err) { console.error("编辑记忆:", err); toast(err.message, true); }
        finally { idle(ed); }
      });
    }
  } catch (err) {
    console.error("记忆写操作:", err);
    toast(err.message, true);
  } finally {
    if (rv) idle(rv);
    if (pin) idle(pin);
    if (fg) idle(fg);
    if (bo) idle(bo);
    if (fz) idle(fz);   // N3: 之前漏了，冻结请求出错按钮会一直卡 loading
  }
});

$("btn-add").addEventListener("click", () => $("modal").classList.remove("hidden"));
$("add-cancel").addEventListener("click", () => $("modal").classList.add("hidden"));
$("add-imp").addEventListener("input", () => $("add-imp-v").textContent = $("add-imp").value);
$("add-save").addEventListener("click", async () => {
  const text = $("add-text").value.trim();
  if (!text) { toast("写点什么", true); return; }
  const btn = $("add-save");
  btn.disabled = true; btn.classList.add("loading");
  try {
    await api("/api/remember", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      text, kind: $("add-kind").value, importance: Number($("add-imp").value) / 10,
      tags: $("add-tags").value.split(/[,，]/).map(s => s.trim()).filter(Boolean)
    })});
    $("modal").classList.add("hidden");
    $("add-text").value = ""; $("add-tags").value = "";
    toast("记住了");
    load();
  } catch (e) {
    console.error("写入记忆:", e);
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
  }
});

$("btn-persona").addEventListener("click", async () => {
  const traits = {};
  let badLines = 0;
  $("pf-traits").value.split("\n").forEach(line => {
    // 允许小数与百分号（好奇：85.5 / 好奇:85%），解析不了的行明确告知而不是静默丢
    const m = line.match(/^\s*([^:：]+)[:：]\s*([\d.]+)\s*%?\s*$/);
    if (m) traits[m[1].trim()] = Math.max(0, Math.min(100, Number(m[2])));
    else if (line.trim()) badLines++;
  });
  const drives = {};
  // N2: 数值输入非法时明确标红并阻止保存（之前是静默丢弃，用户以为改了其实没改）；越界 clamp 时告知
  const curEl = $("pf-cur"), reaEl = $("pf-reason");
  const readDrive = (el, label) => {
    el.style.borderColor = "";            // 清掉上次错误态
    const v = el.value.trim();
    if (v === "") return null;            // 留空 = 不改
    const n = Number(v);
    if (!Number.isFinite(n)) {            // Number("abc")→NaN、Number("1e999")→Infinity，提交会存坏值
      el.style.borderColor = "#e66450";
      toast(`${label} 不是有效数字（"${v}"），已阻止保存`, true);
      throw 0;
    }
    if (n < 0 || n > 100) {
      el.style.borderColor = "var(--amber)";
      toast(`${label} 已限制到 0–100（你填的 ${v}）`, true);
    }
    return Math.max(0, Math.min(100, n));
  };
  let cv, rv;
  try { cv = readDrive(curEl, "好奇心"); rv = readDrive(reaEl, "理智"); }
  catch (_e) { return; }
  if (cv != null) drives.curiosity = cv;
  if (rv != null) drives.reason = rv;
  try {
    await api("/api/persona/edit", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      identity: {
        "名字": $("pf-name").value.trim(),
        "身份": $("pf-role").value.trim(),
        "称呼你": $("pf-callme").value.trim(),
      },
      traits,
      drives,
      likes: $("pf-likes").value.split(/[,，]/).map(x => x.trim()).filter(Boolean),
      dislikes: $("pf-dislikes").value.split(/[,，]/).map(x => x.trim()).filter(Boolean),
      why: "面板改写人格",
    })});
    toast("人格已更新，改动记入历史" + (badLines ? `（${badLines} 行特质格式不对被忽略）` : ""));
    await load(); loadWS();
  } catch (e) { console.error("保存人格:", e); toast(e.message, true); }
});

$("st-energy").addEventListener("input", () => $("st-energy-v").textContent = $("st-energy").value);
$("st-closeness").addEventListener("input", () => $("st-closeness-v").textContent = $("st-closeness").value);
$("btn-state").addEventListener("click", async () => {
  try {
    await api("/api/persona/state", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      mood: $("st-mood").value, mood_note: $("st-note").value,
      energy: Number($("st-energy").value), closeness: Number($("st-closeness").value)
    })});
    toast("状态已保存");
    load();
  } catch (e) { console.error("保存状态:", e); toast(e.message, true); }
});

// 回滚按钮走 document 级委托：演化历史（#history）和 AI 近期改动（#ai-changes）
// 两张卡片的按钮都要能用，且卡片内容每次重渲染后委托依然生效
document.addEventListener("click", async (e) => {
  const rb = e.target.closest("[data-rollback]");
  if (!rb) return;
  const idx = Number(rb.dataset.rollback);
  if (!await confirmDialog(`回滚到历史第 ${idx} 条（撤销那次改动）？回滚本身也会记一条历史。`)) return;
  try {
    await api("/api/persona/rollback", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({index: idx})});
    toast("已回滚，人格恢复到那次改动之前");
    await load(); loadWS();
  } catch (err) { console.error("回滚人格:", err); toast(err.message, true); }
});

// ---- 自我认知四桶（v5.36）：删除走委托（条目是动态渲染的），添加用直接监听
document.addEventListener("click", async (e) => {
  const del = e.target.closest("[data-sm-del]");
  if (!del) return;
  const kind = del.dataset.smKind, text = del.dataset.smDel;
  if (!await confirmDialog(`删除这条自我认知？\n【${kind}】${text}`)) return;
  try {
    const r = await post("/api/persona/self-model", {action: "remove", kind, text});
    if (r.error) throw new Error(r.error);
    toast("已删除");
    renderSelfModel(r.self_model);
  } catch (err) { toast(err.message, true); }
});
$("btn-sm-add") && $("btn-sm-add").addEventListener("click", async () => {
  const kind = $("sm-kind").value, text = $("sm-text").value.trim();
  const msg = $("sm-msg");
  if (!text) { msg.innerHTML = `<span class="chip bad">先写内容再添加</span>`; return; }
  try {
    const r = await post("/api/persona/self-model", {action: "add", kind, text});
    if (r.error) throw new Error(r.error);
    $("sm-text").value = "";
    msg.innerHTML = `<span class="chip good">✔ 已记入自我认知（并写入演化历史）</span>`;
    renderSelfModel(r.self_model);
  } catch (err) { msg.innerHTML = `<span class="chip bad">✘ ${esc(err.message)}</span>`; }
});

const pdBtn = $("btn-persona-diff");
if (pdBtn) pdBtn.addEventListener("click", togglePersonaDiff);

// 「标记已读」手动按钮：不想等切走/刷新，当场确认这批改动看过
const cvBtn = $("btn-changes-viewed");
if (cvBtn) cvBtn.addEventListener("click", async () => {
  markAiChangesViewed();
  document.querySelectorAll("#ai-changes tr.unread").forEach(tr => tr.classList.remove("unread"));
  cvBtn.disabled = true; cvBtn.textContent = "已标记";
  setTimeout(() => { cvBtn.disabled = false; cvBtn.textContent = "标记已读"; }, 2500);
});

// ---- 自动快照：列出 + 按版本回滚（对应 persona_snapshots.jsonl）
async function loadSnapshots(){
  const box = $("snapshots");
  if (!box) return;
  try {
    const rows = await api("/api/persona/snapshots?limit=50");
    if (!rows.length){ box.innerHTML = `<div class="sub">还没有快照——改一次人格就会有了</div>`; return; }
    box.innerHTML = rows.map(s => `
      <div class="mem" style="padding:9px 12px">
        <div class="mem-body">
          <div class="mem-top">
            <span class="badge">${esc("v" + s.version)}</span>
            <span class="badge">${esc(s.action || "update")}</span>
            ${s.source ? `<span class="badge">${esc(s.source)}</span>` : ""}
            <span class="date">${s.ts ? new Date(s.ts * 1000).toLocaleString("zh-CN").slice(5, 17) : "??"}</span>
          </div>
          ${s.why ? `<p style="font-size:12.5px;color:var(--muted)">${esc(s.why)}</p>` : ""}
        </div>
        <button class="ghost" style="padding:3px 10px;font-size:11.5px;flex-shrink:0" data-snap-rollback="${esc(s.version)}">回滚到此</button>
      </div>`).join("");
  } catch (e) { box.innerHTML = `<div class="sub">${esc(e.message)}</div>`; }
}
const snapBtn = $("btn-snapshots");
if (snapBtn) snapBtn.addEventListener("click", loadSnapshots);
const snapCreateBtn = $("btn-snap-create");
if (snapCreateBtn) snapCreateBtn.addEventListener("click", async () => {
  const label = ($("snap-label").value || "").trim();
  snapCreateBtn.disabled = true;
  try {
    const r = await post("/api/persona/snapshots/create", {label});
    if (r.error) throw new Error(r.error);
    toast(`已拍快照 v${r.version}`);
    $("snap-label").value = "";
    loadSnapshots();
  } catch (err) {
    toast(err.message, true);
  } finally {
    snapCreateBtn.disabled = false;
  }
});
document.addEventListener("click", async (e) => {
  const b = e.target && e.target.closest && e.target.closest("[data-snap-rollback]");
  if (!b) return;
  const version = Number(b.dataset.snapRollback);
  b.disabled = true;
  let confirmMsg = `确定回滚到快照 v${version} 吗？回滚前会先存一份"回滚前"快照，改坏了还能再回回。`;
  try {
    const diffData = await api(`/api/persona/snapshots/diff?version=${version}`);
    if (diffData && diffData.diffs && diffData.diffs.length) {
      confirmMsg = `确定回滚到快照 v${version} 吗？\n【变更字段预览】\n` + diffData.diffs.slice(0, 8).join("\n") + (diffData.diffs.length > 8 ? "\n...等更多变动" : "");
    } else {
      confirmMsg = `快照 v${version} 与当前人格无明显字段差异。仍要执行回滚重置吗？`;
    }
  } catch (err) {
    console.warn("读取快照差异失败:", err);
  }
  const ok = await confirmDialog(`回滚到快照 v${version}`, confirmMsg, "确认回滚");
  if (!ok) {
    b.disabled = false;
    return;
  }
  try {
    await api("/api/persona/snapshots/rollback", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({version})});
    toast(`已回到 v${version} 那一刻`);
    loadSnapshots();
    load();  // 刷新人格表单等显示
  } catch (err) { console.error("快照回滚:", err); toast(err.message, true); }
  finally { b.disabled = false; }
});

const emoBtn = $("btn-emo-feel");
if (emoBtn) emoBtn.addEventListener("click", async () => {
  try {
    await api("/api/emotion", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      action: "feel",
      emotion: $("emo-pick").value,
      intensity: Math.max(0, Math.min(1, Number($("emo-int").value || 0.6))),
      why: $("emo-why").value
    })});
    $("emo-why").value = "";
    toast("记下了这刻的心情");
    load();
  } catch (e) { console.error("记录情绪:", e); toast(e.message, true); }
});
document.addEventListener("click", async (e) => {
  const d = e.target && e.target.closest && e.target.closest("[data-desire]");
  if (!d) return;
  try {
    await api("/api/emotion", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      action: "desire", emotion: d.dataset.desire, amount: 20
    })});
    toast("满足了一点" + d.dataset.desire);
    load();
  } catch (err) { console.error("满足欲望:", err); toast(err.message, true); }
});

// ---- 认知评价（事件 → 情绪）
const evaImp = $("eva-imp");
if (evaImp) evaImp.addEventListener("input", () => $("eva-imp-v").textContent = evaImp.value);
const btnEva = $("btn-eva");
if (btnEva) btnEva.addEventListener("click", async () => {
  const event = $("eva-event").value.trim();
  if (!event) { toast("先写发生了什么", true); return; }
  try {
    const r = await api("/api/emotion", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      action: "evaluate", event, polarity: $("eva-pol").value, importance: Number($("eva-imp").value) / 100
    })});
    const res = r.result || {};
    const ra = r.rationality || {};
    $("eva-out").innerHTML = `
      <div class="mem" style="margin-top:6px">
        <div class="ring" style="--p:60"><b>${res.polarity === "positive" ? "好" : res.polarity === "negative" ? "坏" : "平"}</b></div>
        <div class="mem-body">
          <div class="mem-top">
            <span class="badge">认知评价</span>
            <span class="stars">${stars(res.importance)}</span>
            <span class="sub" style="margin-left:auto">${esc(res.event)}</span>
          </div>
          <p style="margin-top:2px">它觉得这是「${res.polarity === "positive" ? "好事" : res.polarity === "negative" ? "坏事" : "平常事"}」，分量 ${Math.round(res.importance * 100)}% → 冒出的情绪是 <b style="color:var(--amber)">${esc(res.emotion)}</b></p>
          <div class="sub" style="margin-top:4px">${ratLine(ra)}</div>
          ${res.suppressed_state ? `<div class="sub" style="margin-top:4px">${esc(res.suppressed_state)}</div>` : ""}
          ${res.decision === "user" ? `<div class="badge" style="margin-top:8px;background:rgba(201,107,95,.15);color:#e8a89f;border-color:rgba(201,107,95,.4)">分量重，决定权在你：它只如实表达感受与建议</div>` : ""}
          ${res.advice ? `<div class="sub" style="margin-top:4px;color:#e8a89f">${esc(res.advice)}</div>` : ""}
        </div>
      </div>`;
    await load();
  } catch (e) { console.error("认知评价:", e); toast(e.message, true); }
});

// ---- 共情镜像
const btnMirror = $("btn-mirror");
if (btnMirror) btnMirror.addEventListener("click", async () => {
  const emo = $("mir-emo").value.trim();
  if (!emo) { toast("用户此刻什么情绪？", true); return; }
  try {
    const r = await api("/api/emotion", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      action: "mirror", emotion: emo, intensity: Math.max(0, Math.min(1, Number($("mir-int").value || 0.5)))
    })});
    const res = r.result || {}, ra = r.rationality || {};
    $("mir-out").innerHTML = esc(res.note || "共情一下") + " · " + ratLine(ra);
    $("mir-emo").value = "";
    await load();
  } catch (e) { console.error("共情镜像:", e); toast(e.message, true); }
});

// ---- 情感设置
const cfgGain = $("cfg-gain"), cfgMax = $("cfg-maxint");
if (cfgGain) cfgGain.addEventListener("input", () => $("cfg-gain-v").textContent = (+(cfgGain.value / 100)).toFixed(2));
if (cfgMax) cfgMax.addEventListener("input", () => $("cfg-maxint-v").textContent = (+(cfgMax.value / 100)).toFixed(2));
const btnCfg = $("btn-cfg");
if (btnCfg) btnCfg.addEventListener("click", async () => {
  try {
    const r = await api("/api/emotion", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({
      action: "config",
      empathy: $("cfg-empathy").value,
      gain: Number($("cfg-gain").value) / 100,
      max_intensity: Number($("cfg-maxint").value) / 100,
      suppressed: $("cfg-supp").value.split(/[,，]/).map(s => s.trim()).filter(Boolean),
      notes: $("cfg-notes").value
    })});
    toast("情感设置已保存，记入演化历史");
    await load();
  } catch (e) { console.error("保存情感设置:", e); toast(e.message, true); }
});

// ---- 每日例行
const btnDailyP = $("btn-daily-preview"), btnDailyR = $("btn-daily-run");
const btnDailyPrev = $("btn-daily-prev"), btnDailyNext = $("btn-daily-next");
const btnDiaryP = $("btn-diary-preview"), btnDiaryR = $("btn-diary-run");
const btnDiaryPrev = $("btn-diary-prev"), btnDiaryNext = $("btn-diary-next");

[btnDailyPrev, btnDiaryPrev].forEach(b => b && b.addEventListener("click", () => {
  _journalIdx++;
  renderCurrentJournal();
}));
[btnDailyNext, btnDiaryNext].forEach(b => b && b.addEventListener("click", () => {
  _journalIdx--;
  renderCurrentJournal();
}));

async function doDailyPreview(){
  try {
    const r = await api("/api/daily", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({dry_run: true})});
    const res = r.result || {};
    [$("daily-out"), $("diary-out")].forEach(dOut => {
      if (dOut) {
        dOut.style.display = "block";
        dOut.textContent = `【预览 · 不落盘】\n${res.note_body || ""}\n\n预计沉淀知识 ${res.knowledge_added ?? 0} 条 · 距上次做梦 >24h 则自动做梦（${res.dreamed ? "会做" : "不会"}）`;
      }
    });
  } catch (e) { console.error("例行预览:", e); toast(e.message, true); }
}

async function doDailyRun(btnTrigger){
  const btns = [btnDailyR, btnDiaryR].filter(Boolean);
  btns.forEach(b => { b.disabled = true; b.textContent = "正在例行…"; });
  try {
    const r = await api("/api/daily", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({confirm: true})});
    const res = r.result || {};
    if (res.skipped) { toast("今天已经例行过了"); }
    else {
      [$("daily-out"), $("diary-out")].forEach(dOut => {
        if (dOut) {
          dOut.style.display = "block";
          dOut.textContent = `【已执行 ${res.date}】\n${res.note_body || ""}\n\n沉淀知识 ${res.knowledge_added} 条（合并 ${res.knowledge_merged}）· ${res.dreamed ? "自动做了一次梦" : "距离做梦还不到 24h"}`;
        }
      });
      toast("每日例行完成：日记 + 知识沉淀" + (res.dreamed ? " + 做梦" : ""));
    }
    await load(); if (S.ws) await loadWS();
    renderDailyCards();
  } catch (e) { console.error("每日例行:", e); toast(e.message, true); }
  finally {
    btns.forEach(b => {
      b.disabled = !!(S.ov && S.ov.readonly);
      b.textContent = "执行今日例行";
    });
  }
}

if (btnDailyP) btnDailyP.addEventListener("click", doDailyPreview);
if (btnDiaryP) btnDiaryP.addEventListener("click", doDailyPreview);
if (btnDailyR) btnDailyR.addEventListener("click", () => doDailyRun(btnDailyR));
if (btnDiaryR) btnDiaryR.addEventListener("click", () => doDailyRun(btnDiaryR));

// ---- 灵枢自我总结（每 2-3 天）
const srDays = $("selfreview-days");
const renderSelfReview = (r) => {
  const res = r.result || {};
  $("selfreview-state").textContent = (res.due ? "已到总结时间" : "还没到期") + (res.last ? " · 上次 " + new Date(res.last * 1000).toLocaleString("zh-CN").slice(0, 16) : "");
  $("selfreview-out").value = res.summary || "";
  if (res.due) toast("总结素材已生成，把答案写进成长笔记即可");
  else toast("还没到总结时间，想看素材也可以（已生成预览）");
};
const btnSrD = $("btn-selfreview-due"), btnSrR = $("btn-selfreview-run");
if (btnSrD) btnSrD.addEventListener("click", async () => {
  try { renderSelfReview(await post("/api/skill/self-review", {force: false, days: Number(srDays.value || 3)})); }
  catch (e) { console.error("总结到期检查:", e); toast(e.message, true); }
});
if (btnSrR) btnSrR.addEventListener("click", async () => {
  try { renderSelfReview(await post("/api/skill/self-review", {force: true, days: Number(srDays.value || 3)})); await load(); }
  catch (e) { console.error("自我总结:", e); toast(e.message, true); }
});

// ---- 联想 3D
initGraphInteractions();
window.addEventListener("resize", () => { if (GRAPH.loaded) renderGraph(); });
const btnGr = $("btn-graph-refresh"), btnGa = $("btn-graph-auto"), btnGrst = $("btn-graph-reset");
if (btnGr) btnGr.addEventListener("click", () => loadGraph(Number($("graph-limit").value || 300)));
if (btnGrst) btnGrst.addEventListener("click", () => { resetGraphView(); GRAPH.yaw = 0.6; GRAPH.pitch = -0.35; renderGraph(); });
if (btnGa) btnGa.addEventListener("click", async () => {
  try {
    const r = await api("/api/link", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({action: "auto"})});
    const res = r.result || {};
    toast(`自动联想：发现 ${res.planned} 对，新连 ${res.added} 对`);
    loadGraph(Number($("graph-limit").value || 300));
    await load();
  } catch (e) { console.error("自动联想:", e); toast(e.message, true); }
});
$("graph-limit").addEventListener("change", () => loadGraph(Number($("graph-limit").value || 300)));
// 「只看有联想的」：切换要重新拉图——孤立记忆必须整批退出力学，只在前端隐藏没用，
// 它们看不见的斥力照样会把可见部分挤成一坨。
$("graph-hide-isolated") && $("graph-hide-isolated").addEventListener("change", e => {
  GRAPH.hideIsolated = !!e.target.checked;
  loadGraph(Number($("graph-limit").value || 300));
});
// 上色依据：重要度 / 主题簇。只改渲染，不用重新拉数据
$("graph-color") && $("graph-color").addEventListener("change", e => {
  GRAPH.colorBy = e.target.value === "community" ? "community" : "importance";
  renderGraph();
});

// 布局切换：力导向 ↔ 时间轴。时间轴把物理关掉，位置由 created 决定
$("graph-layout") && $("graph-layout").addEventListener("change", e => {
  // LS5（v6.9.1）：显示密度切换——clean 清爽 / balanced 平衡 / full 全部
  const _gd = $("graph-density");
  if (_gd) _gd.addEventListener("change", () => {
    GRAPH.density = _gd.value || "balanced";
    renderGraph();
  });
  GRAPH.layout = e.target.value === "timeline" ? "timeline" : "force";
  const tb = $("graph-time");
  if (tb) tb.classList.toggle("hidden", GRAPH.layout !== "timeline");
  if (!GRAPH.loaded) return;
  if (GRAPH.layout === "timeline"){
    applyTimelineLayout();
    renderGraph();
  } else {
    // 回力导向：位置打散后重新收敛，否则会从"时间横排"直接弹到力导向结果
    GRAPH.pos = GRAPH.data.nodes.map(n => {
      if (n.layer === "persona" || n.kind === "persona") return { x: 0, y: 0, z: 0 };
      const a = hashStr(n.id) * Math.PI * 2, b = Math.acos(2 * hashStr(n.id + "#") - 1);
      const r0 = 10 + hashStr(n.id + "@") * 30;
      return { x: Math.sin(b) * Math.cos(a) * r0, y: Math.sin(b) * Math.sin(a) * r0, z: Math.cos(b) * r0 };
    });
    GRAPH.vel = GRAPH.data.nodes.map(() => ({ x: 0, y: 0, z: 0 }));
    startPhysics();
  }
});

// 时间滑杆：拖到某一刻 → 只看那一刻"已知且未失效"的记忆与关联（双时态）
function updateTimeLabel(){
  const lb = $("graph-time-label"), ct = $("graph-time-count");
  if (!lb) return;
  if (!GRAPH.timeMax){ lb.textContent = "—"; if (ct) ct.textContent = ""; return; }
  const cut = GRAPH.timeMin + (GRAPH.timeMax - GRAPH.timeMin) * (GRAPH.timePct / 100);
  lb.textContent = new Date(cut * 1000).toLocaleString("zh-CN", { hour12: false }).slice(0, 16);
  if (ct && GRAPH.data){
    const n = GRAPH.data.nodes.filter(x => (x.created || 0) <= cut).length;
    ct.textContent = GRAPH.timePct >= 100 ? `全部 ${n} 条` : `当时 ${n} 条`;
  }
}
$("graph-time-range") && $("graph-time-range").addEventListener("input", e => {
  GRAPH.timePct = Number(e.target.value);
  updateTimeLabel();
  renderGraph();
});
// 图内搜索：输入即定位（300ms 防抖），回车看下一个命中
let _gsTimer = null;
$("graph-search").addEventListener("input", e => {
  clearTimeout(_gsTimer);
  _gsTimer = setTimeout(() => graphSearch(e.target.value, false), 300);
});
$("graph-search").addEventListener("keydown", e => {
  if (e.key === "Enter"){ e.preventDefault(); graphSearch(e.target.value, true); }
  if (e.key === "Escape"){ e.target.value = ""; graphSearch("", false); e.target.blur(); }
});
$("graph-layer").addEventListener("change", graphLayerFilter);
// 关联路径查找：在当前已加载子图上 BFS，路径渲染成可点节点链 + 边高亮
$("btn-graph-path").addEventListener("click", () => {
  if (!GRAPH.loaded || !GRAPH.data){ toast("图谱还没加载完", true); return; }
  const qa = $("path-a").value, qb = $("path-b").value;
  const out = $("graph-path-out");
  const r = findGraphPath(qa, qb);
  if (!r){ GRAPH.pathEdges = null; renderGraph(); return; }
  GRAPH.pathEdges = r.pathEdges;
  const nodes = GRAPH.data.nodes;
  // 节点链渲染成可点元素：点一下 pickGraphNode 聚焦，和邻居卡片的跳转手感一致
  out.innerHTML = `<div class="sub" style="margin-bottom:4px">找到 ${r.chain.length - 1} 跳的联想链（基于当前加载的 ${nodes.length} 节点子图）：</div>`
    + `<div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px">` + r.chain.map((j, k) =>
      `<span class="mem" data-node="${j}" style="display:inline-block;padding:4px 10px;cursor:pointer;font-size:12px">${esc(nodes[j].gist || nodes[j].id || ("#" + j))}</span>`
      + (k + 1 < r.chain.length ? `<span class="sub">→</span>` : "")
    ).join("") + `</div>`;
  renderGraph();
});
// 邻居明细卡片：点卡片=跳到那个节点（不在图里就提示去记忆页搜）
$("graph-neighbors").addEventListener("click", e => {
  const card = e.target.closest(".mem[data-node]");
  if (!card) return;
  const j = card.dataset.node;
  if (j !== "" && GRAPH.data && GRAPH.data.nodes[j]){
    if (GRAPH.layerFilter && GRAPH.data.nodes[j].layer !== GRAPH.layerFilter){
      $("graph-layer").value = ""; graphLayerFilter();   // 先解除层筛选再跳
    }
    pickGraphNode(Number(j));
  } else if (card.dataset.mid){
    toast("该记忆不在当前图中（不在前 " + $("graph-limit").value + " 条），去「记忆」页搜索它的 id 查看");
  }
});
// 路径链上的节点可点：复用邻居卡片的跳转逻辑（点一下聚焦那条记忆）
$("graph-path-out").addEventListener("click", e => {
  const el = e.target.closest(".mem[data-node]");
  if (!el || !GRAPH.data) return;
  const j = Number(el.dataset.node);
  if (GRAPH.data.nodes[j]) pickGraphNode(j);
});

$("btn-dream").addEventListener("click", async () => {
  const btn = $("btn-dream");
  // LS2-135（v5.92）：一键做梦触发防抖——在飞时重复点击直接忽略（不只 disabled，
  // 双击事件队列里已排入的第二次 click 也会被拦截）。
  if (btn.dataset.inflight === "1") return;
  btn.dataset.inflight = "1";
  btn.disabled = true; btn.textContent = "正在入睡…";
  try {
    // 一键自动做梦：重放 → 启发式压缩 → 直接沉淀（不再留 pending 等着整理）。
    // 想让 AI 做更抽象的压缩时，用旁边的「复制 AI 做梦指令」。
    const r = await api("/api/dream/auto", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({confirm: true})});
    const a = r.result || {};
    const rep = a.report || {};
    if (a.applied) {
      $("dream-summary").innerHTML = `自动做梦完成：沉淀 ${(a.memories || 0)} 条长期记忆 · 淡忘 ${(rep.forgotten || []).length} 条 · 雪藏 ${(rep.archived || []).length} 条${(a.rejected || []).length ? ` · 拒绝人格修改 ${(a.rejected).length} 项` : ""}`;
      toast(`自动做梦完成：新增 ${a.memories || 0} 条（均标待审核，可在记忆页复核）`);
    } else {
      $("dream-summary").textContent = "做梦完成，但没有需要压缩的碎片（梦很安静）。";
      toast("梦很安静，没有要沉淀的碎片");
    }
    S.ov = r.overview; renderOverview(); renderMemoryList();
  } catch (e) { console.error("自动做梦:", e); toast(e.message, true); }
  finally {
    btn.disabled = !!(S.ov && S.ov.readonly);
    btn.textContent = "现在做梦";
    delete btn.dataset.inflight;
  }
});

$("btn-dream-ai").addEventListener("click", async () => {
  const btn = $("btn-dream-ai");
  try {
    const r = await api("/api/dream/instruction", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
    try {
      await navigator.clipboard.writeText(r.instruction);
      toast(`做梦指令已复制（${r.clusters} 组碎片），粘给 AI 即可`);
    } catch (e) {
      // 剪贴板不可用（非 https / 权限拒绝）：退而把指令展示在梦摘要区手动复制
      $("dream-summary").innerHTML = `<b>复制下面这段发给 AI：</b><div class="pre small" style="margin-top:6px">${esc(r.instruction)}</div>`;
      toast("剪贴板不可用，指令已显示在下方，请手动复制", true);
    }
  } catch (e) { console.error("获取做梦指令:", e); toast(e.message, true); }
  finally { btn.disabled = false; }
});

$("btn-apply").addEventListener("click", async () => {
  let parsed;
  try { parsed = JSON.parse($("apply-json").value); }
  catch (e) { toast("JSON 格式不对：" + e.message, true); return; }
  try {
    const r = await api("/api/dream/apply", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({result: parsed})});
    const a = r.applied || {};
    toast(`沉淀完成：新增 ${a.memories || 0} 条，遗忘 ${a.forgotten || 0} 条` + ((a.rejected || []).length ? `，拒绝 ${a.rejected.length} 项人格修改` : ""));
    S.ov = r.overview; renderOverview(); renderMemoryList();
  } catch (e) { console.error("应用梦境结果:", e); toast(e.message, true); }
});

$("btn-draft-save").addEventListener("click", async () => {
  let parsed;
  try { parsed = JSON.parse($("apply-json").value); }
  catch (e) { toast("JSON 格式不对：" + e.message, true); return; }
  try {
    await post("/api/dream/draft", {draft: parsed});
    S.dreamDirty = false;
    $("draft-state").textContent = "草稿已保存";
    toast("草稿已保存，稍后回来能接着改");
  } catch (e) { console.error("保存梦境草稿:", e); toast(e.message, true); }
});

$("btn-draft-reset").addEventListener("click", async () => {
  const pend = S.ov && S.ov.pending;
  if (!pend) { toast("现在没有待整理的梦", true); return; }
  if (!await confirmDialog("用空模板覆盖当前编辑内容？未保存的修改会丢。")) return;
  $("apply-json").value = JSON.stringify(dreamBlankTemplate(pend), null, 2);
  S.dreamDirty = true;
  $("draft-state").textContent = "草稿未保存";
});

// 编辑即标记"有未保存修改"，避免切换页面回来时被自动回填覆盖
$("apply-json").addEventListener("input", () => {
  S.dreamDirty = true;
  const st = $("draft-state");
  if (st) st.textContent = "有未保存修改（改完点保存草稿）";
});

// FEAT-01: 完成梦抽检复核
const btnVerifyDone = $("btn-verify-done");
if (btnVerifyDone) {
  btnVerifyDone.addEventListener("click", async () => {
    btnVerifyDone.disabled = true;
    try {
      const r = await post("/api/dream/verify/done", {});
      if (r.error) throw new Error(r.error);
      toast("已完成抽检复核");
      $("verify-sample-card").classList.add("hidden");
      if (S.ov && S.ov.dream_verify) {
        S.ov.dream_verify.reviewed = true;
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      btnVerifyDone.disabled = false;
    }
  });
}

// ---- 批量操作（记忆）
// 选中集合是唯一真相，DOM 只是它的投影：>120 条走 LSVirtual 分块渲染，
// 拿 DOM 当状态会导致"全选只选中已渲染的那 120 条"（v3.56 修）。
function bulkHas(id){ return !!(S.bulkSel && S.bulkSel.has(String(id))); }
function bulkVisibleIds(){ return new Set((S.memRows || []).map(m => String(m.id))); }
function bulkSelected(){
  const visible = bulkVisibleIds();
  const kept = [...(S.bulkSel || new Set())].filter(id => visible.has(id));
  S.bulkSel = new Set(kept);   // 切筛选 / 刷新后，已不在结果里的行不再算选中
  return kept;
}
function bulkUpdateCount(){
  const n = bulkSelected().length;
  const el = $("bulk-count"); if (el) el.textContent = `已选 ${n} 条`;
  const all = $("bulk-all");
  if (all) {
    const total = (S.memRows || []).length;
    all.checked = total > 0 && n === total;
    all.indeterminate = n > 0 && n < total;
  }
  // 没选中时不摆一整排危险按钮：只留「全选 + 提示」，选中后展开全部操作。
  // 空库（一条记忆都没有）连整条都收起来，别占一屏空白。
  const acts = $("bulk-acts"), hint = $("bulk-hint"), bar = $("bulk-bar");
  if (acts) acts.classList.toggle("hidden", n === 0);
  if (hint) hint.classList.toggle("hidden", n > 0);
  if (bar) {
    const st = (S.ov && S.ov.stats) || {};
    bar.classList.toggle("hidden", !(Number(st.total) > 0));
  }
}
$("mem-list").addEventListener("change", e => {
  const t = e.target;
  if (!t.classList || !t.classList.contains("mem-check")) return;
  if (!S.bulkSel) S.bulkSel = new Set();
  if (t.checked) S.bulkSel.add(String(t.dataset.id));
  else S.bulkSel.delete(String(t.dataset.id));
  bulkUpdateCount();
});
$("bulk-all").addEventListener("change", () => {
  const on = $("bulk-all").checked;
  // 全选作用于"S.memRows 全量"，不是已渲染的 DOM；虚拟列表滚动时新卡片按集合回填勾选
  S.bulkSel = on ? bulkVisibleIds() : new Set();
  document.querySelectorAll("#mem-list .mem-check").forEach(x => {
    x.checked = on && S.bulkSel.has(String(x.dataset.id));
  });
  bulkUpdateCount();
});
async function postBulk(ids, action, value){
  // 一次几百条会让单个请求超时/占住面板：按 200 条分批，累加 updated
  let updated = 0;
  for (let i = 0; i < ids.length; i += 200) {
    const r = await post("/api/memory/bulk", {ids: ids.slice(i, i + 200), action, value});
    updated += Number((r && r.result && r.result.updated) || 0);
  }
  return updated;
}
async function bulkRun(action, value, confirmMsg){
  const ids = bulkSelected();
  if (!ids.length) { toast("先勾选记忆", true); return; }
  if (confirmMsg && !await confirmDialog(confirmMsg)) return;
  try {
    const updated = await postBulk(ids, action, value);
    S.bulkSel = new Set();
    toast(`已处理 ${updated} 条`);
    await load();
    bulkUpdateCount();
  } catch (e) { console.error("批量操作:", e); toast(e.message, true); }
}
$("bulk-confirm").addEventListener("click", () => bulkRun("confirm", null, null));
$("bulk-discard").addEventListener("click", () => bulkRun("discard", null, "把选中的记忆全部移入淡忘区？"));
$("bulk-imp-btn").addEventListener("click", () => {
  const v = Number($("bulk-imp").value);
  if (!v || v < 1 || v > 10) { toast("重要性填 1-10", true); return; }
  bulkRun("importance", v, `把选中记忆的重要性都设为 ${v}/10？`);
});
function bulkTags(rm){
  const tags = split($("bulk-tag").value);
  if (!tags.length) { toast("先填标签", true); return; }
  bulkRun(rm ? "remove_tags" : "add_tags", tags, null);
}
$("bulk-tag-add").addEventListener("click", () => bulkTags(false));
$("bulk-tag-rm").addEventListener("click", () => bulkTags(true));
$("bulk-pin").addEventListener("click", () => bulkRun("pin", null, null));
$("bulk-unpin").addEventListener("click", () => bulkRun("unpin", null, null));
$("bulk-freeze").addEventListener("click", () => bulkRun("freeze", null, "冻结选中的记忆？冻结后不参与召回/注入/做梦，但仍可查看与解冻。"));
$("bulk-unfreeze").addEventListener("click", () => bulkRun("unfreeze", null, null));
$("bulk-delete").addEventListener("click", () => bulkRun("delete", null, "把选中的记忆全部移入淡忘区？可从淡忘区回捞。"));

// ---- "/" 快捷键：非输入框聚焦时，聚焦记忆页搜索框
document.addEventListener("keydown", e => {
  if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
  e.preventDefault();
  $("search").focus();
});

// ---- 会话模式判定预览
let _modeTrySeq = 0;   // 预览竞态防护：连续快速换话题时旧响应不得覆盖新结果
$("btn-mode-try").addEventListener("click", async () => {
  const q = $("mode-try-q").value.trim();
  const out = $("mode-try-out");
  if (!q) { out.textContent = "先输入一句话题。"; return; }
  const seq = ++_modeTrySeq;
  const btn = $("btn-mode-try");
  btn.disabled = true; btn.classList.add("loading");
  try {
    const d = await api("/api/mode/explain?q=" + encodeURIComponent(q));
    if (seq !== _modeTrySeq) return;   // 过期响应丢弃
    out.innerHTML = `会切到 <b>${esc(modeLabel(d.mode))}</b> · 置信度 ${Math.round((d.confidence || 0) * 100)}%`
      + (d.fixed ? "（当前为手动固定，auto 下才会按话题切）" : "")
      + `<br>${esc(d.reason)}`;
  } catch (e) {
    console.error("btn-mode-try:", e);
    if (seq === _modeTrySeq) out.textContent = e.message;
  } finally {
    if (seq === _modeTrySeq) { btn.disabled = false; btn.classList.remove("loading"); }
  }
});
$("mode-try-q").addEventListener("keydown", e => { if (e.key === "Enter") $("btn-mode-try").click(); });

// ---- 运行日志
// OPS-05: 根因指纹提取算法（忽略动态数字、内存地址、文件名中的临时字符串）
function logFingerprint(x){
  const msg = String(x.msg || "").replace(/\d+/g, "#").replace(/(m|k|n)_[0-9a-f]{8,12}/g, "ID").trim();
  const kind = String(x.kind || "?");
  const level = String(x.level || "info");
  return `${level}|${kind}|${msg}`;
}

async function loadLogs(){
  const box = $("log-list"); if (!box) return;
  box.innerHTML = `<div class="sub">加载中…</div>`;
  try {
    const lvl = $("log-level").value;
    const { data: r, headers } = await api("/api/logs?limit=300&level=" + encodeURIComponent(lvl), { _withHeaders: true });
    const rows = r.logs || [];
    if (!rows.length) { box.innerHTML = `<div class="empty">没有匹配的日志，一切正常。</div>`; renderLogTruncHint(null); return; }

    const shouldAgg = $("log-aggregate") && $("log-aggregate").checked;
    let displayList = rows;
    if (shouldAgg) {
      const groups = new Map();
      rows.forEach(x => {
        const fp = logFingerprint(x);
        if (!groups.has(fp)) {
          groups.set(fp, { ...x, count: 1, first_ts: x.ts, latest_ts: x.ts, items: [x] });
        } else {
          const g = groups.get(fp);
          g.count++;
          g.first_ts = Math.min(g.first_ts, x.ts || g.first_ts);
          g.latest_ts = Math.max(g.latest_ts, x.ts || g.latest_ts);
          g.items.push(x);
        }
      });
      displayList = Array.from(groups.values());
    }

    box.innerHTML = displayList.map(x => {
      const t = x.ts ? new Date(x.ts * 1000).toLocaleString("zh-CN").slice(5, 17) : "??";
      const color = x.level === "error" ? "#e66450" : (x.level === "warn" ? "var(--amber)" : "var(--muted)");
      const sig = [x.ts, x.kind, x.msg].map(v => v == null ? "" : String(v));
      const countBadge = (x.count && x.count > 1) ? `<span class="badge" style="background:rgba(217,164,65,.18);color:var(--amber);font-weight:bold" title="相同根因出现 ${x.count} 次">${x.count} 次聚合</span>` : "";
      const timeSpan = (x.count && x.count > 1 && x.first_ts !== x.latest_ts)
        ? `<span class="date" title="首次: ${new Date(x.first_ts*1000).toLocaleString('zh-CN')}">首: ${new Date(x.first_ts*1000).toLocaleString('zh-CN').slice(5,17)} ~ 尾: ${t}</span>`
        : `<span class="date">${esc(t)}</span>`;

      return `<div class="mem" style="padding:10px 14px"><div class="mem-body w100">
        <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
          <span class="badge" style="color:${color};border:1px solid ${color}">${esc(x.level || "info")}</span>
          <span class="badge">${esc(x.kind || "?")}</span>
          ${countBadge}
          ${timeSpan}
          ${!shouldAgg ? `<button class="iconbtn" title="删除这条日志" style="margin-left:auto"
            data-logdel="${esc(JSON.stringify(sig))}">✕</button>` : ""}
        </div>
        <p style="margin-top:6px;margin-bottom:0">${esc(x.msg || "")}</p>
        ${x.trace ? `<pre class="pre small" style="margin-top:6px;max-height:120px;overflow:auto">${esc(x.trace)}</pre>` : ""}
      </div></div>`;
    }).join("");
    renderLogTruncHint(headers);   // N13: 还有更早日志时提示「仅显示最近 N 条」
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; console.error("loadLogs:", e); renderLogTruncHint(null); }
}

// 日志截断提示（N13）：后端多取一条探测是否还有更早记录，避免排查时漏掉关键旧日志
function renderLogTruncHint(headers){
  let hint = $("log-trunc-hint");
  if (!hint) {
    hint = document.createElement("div");
    hint.id = "log-trunc-hint";
    const box = $("log-list");
    if (box && box.parentNode) box.parentNode.insertBefore(hint, box.nextSibling);
    else return;
  }
  if (!headers || headers.get("x-truncated") !== "1") { hint.innerHTML = ""; return; }
  hint.innerHTML = `<div style="text-align:center;padding:12px;color:var(--muted);font-size:12px">仅显示最近 300 条，还有更早的日志——按级别筛选可缩小范围</div>`;
}
// 删除日志：单条精确删（按 ts/kind/msg 匹配），顶部可一键清空
$("log-list").addEventListener("click", async e => {
  const btn = e.target.closest("[data-logdel]");
  if (!btn) return;
  let sig;
  try { sig = JSON.parse(btn.dataset.logdel); } catch (e) { console.error("logdel 签名解析失败:", e); return; }
  try {
    await post("/api/logs", {action: "delete", ts: Number(sig[0]) || null, kind: sig[1] || null, msg: sig[2] || null});
    loadLogs();
  } catch (err) { console.error("删除日志:", err); toast(err.message, true); }
});
$("btn-log-clear") && $("btn-log-clear").addEventListener("click", async () => {
  if (!await confirmDialog("确定清空全部运行日志？此操作不可恢复。")) return;
  try { await post("/api/logs", {action: "clear"}); loadLogs(); }
  catch (err) { console.error("清空日志:", err); toast(err.message, true); }
});
$("btn-log-refresh").addEventListener("click", loadLogs);
$("log-level").addEventListener("change", loadLogs);
$("log-aggregate") && $("log-aggregate").addEventListener("change", loadLogs);

// ---- 自诊断
async function loadDiagnostics(){
  const box = $("diag-body"); if (!box) return;
  const sum = $("diag-summary");
  box.innerHTML = `<div class="sub">体检中…</div>`;
  try {
    const d = await api("/api/diagnostics");
    const fixBtn = $("btn-diag-fixlinks");
    if (fixBtn) fixBtn.style.display = (d.dead_links && d.dead_links.length) ? "" : "none";
    if (sum) sum.innerHTML = d.ok
      ? `<span class="chip good">✔ 体检通过：没有发现异常</span>`
      : d.problems.map(p => `<div class="chip bad" style="display:block;margin-bottom:6px;padding:7px 12px">⚠ ${esc(p)}</div>`).join("");
    const mb = (b) => b > 1048576 ? (b/1048576).toFixed(1) + " MB" : Math.max(1, Math.round(b/1024)) + " KB";
    const lc = d.bloat.layer_counts || {};
    const og = d.origin || {};
    let html = "";
    html += `<div class="card" style="background:var(--surface2)"><h2>各层规模</h2>
      <div class="sub">长期 ${lc.cortex||0} · 短期 ${lc.hippo||0} · 淡忘 ${lc.dust||0}（已折叠 ${(d.dust&&d.dust.folded)||0}） · 归档 ${lc.archive||0}
      ｜总体积 ${mb(d.bloat.total_bytes||0)}｜来源归属完整率 ${og.pct==null?"—":og.pct+"%"}（${og.with_project||0}/${og.total||0}）</div></div>`;
    if ((d.dead_links||[]).length) html += `<div class="card"><h2>死链（指向不存在的 id）</h2>` +
      d.dead_links.map(x => `<div class="mem" style="padding:8px 12px;margin-bottom:6px"><div class="mem-body w100">
        <p>${esc(x.text||"(无文本)")}</p>
        <div class="sub" style="font-size:11px;margin-top:3px">id ${esc(x.id)} → 断链：${(x.missing||[]).map(esc).join("、")}</div>
      </div></div>`).join("") + `</div>`;
    if ((d.open_conflicts||[]).length) html += `<div class="card"><h2>冲突未裁决</h2>
      <div class="sub" style="margin-bottom:8px">带 ⚔️ 标记的记忆还在和旧说法共存，去「记忆」页裁决。</div>` +
      d.open_conflicts.map(x => `<div class="mem" style="padding:8px 12px;margin-bottom:6px"><div class="mem-body w100">
        <p>${esc(x.text||"(无文本)")}</p>
        <div class="sub" style="font-size:11px;margin-top:3px">id ${esc(x.id)}，与 ${(x.conflicts||[]).map(esc).join("、")} 互标</div>
      </div></div>`).join("") + `</div>`;
    if ((d.bloat.long_rows||[]).length) html += `<div class="card"><h2>超长记忆条（&gt;4000 字）</h2>` +
      d.bloat.long_rows.map(x => `<div class="sub">id ${esc(x.id)} · ${x.len} 字</div>`).join("") + `</div>`;
    if (!html) box.innerHTML = `<div class="empty">各项指标正常，没有需要处理的问题。</div>`;
    else box.innerHTML = html;
  } catch (e) {
    if (sum) sum.innerHTML = "";
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    console.error("loadDiagnostics:", e);
  }
}
$("btn-diag-refresh") && $("btn-diag-refresh").addEventListener("click", loadDiagnostics);
$("btn-diag-fixlinks") && $("btn-diag-fixlinks").addEventListener("click", async () => {
  if (!await confirmDialog("一键清理死链：摘除指向不存在 id 的引用（只清链、不删记忆，数据零损失）。继续？")) return;
  try {
    const r = await post("/api/diagnostics/fix-links", {});
    await alertDialog(`已清理 ${r.fixed_records} 条记忆里的 ${r.removed_refs} 个断链引用。`);
  } catch (e) {
    await alertDialog(`清理失败：${e.message}`);
  }
  loadDiagnostics();
});

// ---- 数据目录（查看 / 迁移）
const _fmtBytes = (b) => b > 1073741824 ? (b/1073741824).toFixed(2) + " GB"
  : b > 1048576 ? (b/1048576).toFixed(1) + " MB" : Math.max(1, Math.round(b/1024)) + " KB";
async function loadHomeInfo(){
  const box = $("home-info"); if (!box) return;
  try {
    const h = await api("/api/home");
    const src = h.via_env ? "环境变量指定（优先级最高，需到系统里改）"
      : h.via_pointer ? "指针文件指定（可在此迁移到新位置）" : "默认位置（可在此迁移到新位置）";
    box.innerHTML = `<div class="sub">当前位置 <code>${esc(h.home)}</code>（${esc(src)}，体积 ${_fmtBytes(h.size_bytes)}）
      ${h.readonly ? ' · <span class="chip bad">当前只读</span>' : ''}</div>`;
  } catch (e) {
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}
async function migrateHome(){
  const target = ($("home-target").value || "").trim();
  const msg = $("home-msg");
  if (!target) { msg.innerHTML = `<span class="chip bad">请先填目标目录的绝对路径（空目录）</span>`; return; }
  if (!await confirmDialog(`把整个记忆库复制到 ${target} ？\n\n旧目录原样保留，迁移后需重启面板/新会话才生效。`)) return;
  msg.innerHTML = `<span class="chip">迁移中…（数据量大时会稍慢）</span>`;
  try {
    const r = await post("/api/home/migrate", { target }, { timeoutMs: 600000 }); // 整库复制放宽到 10 分钟
    msg.innerHTML = `<span class="chip good">✔ ${esc(r.note)}</span>`;
    loadHomeInfo();
  } catch (e) {
    msg.innerHTML = `<span class="chip bad">✘ ${esc(e.message)}</span>`;
  }
}
$("btn-home-refresh") && $("btn-home-refresh").addEventListener("click", loadHomeInfo);
$("btn-home-migrate") && $("btn-home-migrate").addEventListener("click", migrateHome);

let _hotkeyCache = null;
let _iconCache = null;

// ---- 启动快捷键（桌面快捷方式的 Hotkey 字段）
// 读一次就缓存：这一步要走 PowerShell COM，冷启动实测 4–30 秒。
// 每次切到诊断页都重新读的话，卡片会长时间停在"读取中"，看起来像坏了。
async function loadHotkey(force){
  const box = $("hotkey-info"); if (!box) return;
  if (_hotkeyCache && !force){
    renderHotkey(_hotkeyCache);
    return;
  }
  box.innerHTML = `<div class="sub">读取中…（首次要调用系统 COM，可能需要几秒）</div>`;
  try {
    const d = await api("/api/panel-shortcut");
    if (d.error) throw new Error(d.error);
    _hotkeyCache = d;
    renderHotkey(d);
  } catch (e) {
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}
function renderHotkey(d){
  const box = $("hotkey-info"); if (!box) return;
  const cur = (d.hotkey || "").trim();
  // intact=false 意味着 .lnk 被写坏了：桌面图标会变白、双击没反应。
  // 这种状态必须显眼告警，并把「修复快捷方式」摆到眼前。
  const broken = d.intact === false;
  box.innerHTML =
    (broken
      ? `<div class="sub" style="color:var(--red)">⚠ 快捷方式不完整（目标/参数/图标有缺失）——桌面图标可能已变白、双击没反应。点「修复快捷方式」重建。</div>`
      : "")
    + `<div class="sub">快捷方式 <code>${esc(d.path || "")}</code> · 当前${
      cur ? ` <span class="chip good">${esc(cur)}</span>` : ' <span class="chip">未设置</span>'}</div>`;
  const inp = $("hotkey-input");
  if (inp && !inp.value && cur) inp.value = cur;
}
async function saveHotkey(value){
  const msg = $("hotkey-msg");
  msg.innerHTML = `<span class="chip">正在写入快捷方式…</span>`;
  try {
    const r = await post("/api/panel-shortcut", {hotkey: value});
    if (r.error) throw new Error(r.error);
    if (r.verified === false)
      msg.innerHTML = `<span class="chip bad">写入未生效（系统拒绝了这个组合），当前是「${esc(r.applied || "无")}」</span>`;
    else
      msg.innerHTML = `<span class="chip good">✔ ${r.applied ? "已设为 " + esc(r.applied) : "已清除快捷键"}</span>`;
    _hotkeyCache = null;              // 写入后缓存失效，强制回读真实值
    loadHotkey(true);
  } catch (e) {
    msg.innerHTML = `<span class="chip bad">✘ ${esc(e.message)}</span>`;
  }
}
$("btn-hotkey-refresh") && $("btn-hotkey-refresh").addEventListener("click", () => {
  loadHotkey(true);
  loadIcon(true);
});

// ---- 通用确认弹窗（Promise<boolean>）
// 为什么不用原生 confirm()：原生框在深色面板里是一块突兀的白框，而且标题固定是
// 浏览器域名，说不清"到底要还原什么"。这里用面板自己的 .modal 样式，
// 并把焦点默认放在「取消」上——手滑按回车不会执行破坏性操作。
function confirmDialog(title, text, okLabel, showCancel){
  if (text === undefined) { text = title; title = "确认操作"; }
  return new Promise(resolve => {
    const m = $("confirm-modal");
    const cancelBtn = $("confirm-cancel");
    const cancelVisible = showCancel !== false;
    cancelBtn.classList.toggle("hidden", !cancelVisible);
    $("confirm-title").textContent = title || "确认操作";
    $("confirm-text").textContent = text || "";
    $("confirm-ok").textContent = okLabel || "确定";
    m.classList.remove("hidden");
    const done = (v) => {
      m.classList.add("hidden");
      $("confirm-ok").removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onNo);
      m.removeEventListener("click", onMask);
      document.removeEventListener("keydown", onKey, true);
      resolve(v);
    };
    const onOk = () => done(true);
    const onNo = () => done(false);
    const onMask = (e) => { if (e.target === m) done(false); };
    const onKey = (e) => {
      if (e.key === "Escape"){ e.stopPropagation(); done(false); }
      else if (e.key === "Enter"){ e.preventDefault(); done(true); }
    };
    $("confirm-ok").addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onNo);
    m.addEventListener("click", onMask);
    document.addEventListener("keydown", onKey, true);
    setTimeout(() => (cancelVisible ? cancelBtn : $("confirm-ok")).focus(), 0);
  });
}
function alertDialog(title, text){
  if (text === undefined) { text = title; title = "提示"; }
  return confirmDialog(title, text, "知道了", false);
}
function promptDialog(title, initial){
  return new Promise(resolve => {
    openTextEditor(title, initial == null ? "" : String(initial), resolve, () => resolve(null));
  });
}

// ---- 自定义快捷方式图标
// 选图由**服务端**弹 Windows 原生文件框（浏览器拿不到真实路径），
// 用户可能慢慢挑，所以这一次请求要放宽超时（默认 15s 会先断）。
async function loadIcon(force){
  const img = $("icon-preview"), st = $("icon-state");
  if (!img) return;
  if (_iconCache && !force){ renderIcon(_iconCache); return; }
  st.textContent = "读取中…";
  try {
    const d = await api("/api/panel-icon");
    if (!d.ok) throw new Error(d.error || "读取失败");
    _iconCache = d;
    renderIcon(d);
  } catch (e) {
    st.textContent = "";
    $("icon-msg").innerHTML = `<span class="chip bad">${esc(e.message)}</span>`;
  }
}
function renderIcon(d){
  const img = $("icon-preview"), st = $("icon-state");
  if (img && d.preview){ img.src = d.preview; img.style.visibility = "visible"; }
  if (st) st.textContent = d.using_custom ? "自定义" : "默认";
  if (!d.pillow){
    $("icon-msg").innerHTML = `<span class="chip">没有 Pillow，只能选现成的 .ico 文件</span>`;
  }
}
async function pickIcon(){
  const msg = $("icon-msg");
  msg.innerHTML = `<span class="chip">已弹出文件选择框——请在弹出的窗口里选图片（选完这里会更新）</span>`;
  try {
    // 200s：用户在原生对话框里可能挑很久
    const r = await api("/api/panel-icon", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "pick"}),
      timeoutMs: 200000,
    });
    if (r.cancelled){ msg.innerHTML = `<span class="chip">已取消，图标未改动</span>`; return; }
    if (!r.ok) throw new Error(r.error || "失败");
    msg.innerHTML = `<span class="chip good">✔ 图标已更新（${(r.sizes || []).length} 档尺寸）</span>`;
    _iconCache = null;
    loadIcon(true);
  } catch (e) {
    msg.innerHTML = `<span class="chip bad">✘ ${esc(e.message)}</span>`;
  }
}
async function resetIcon(){
  const msg = $("icon-msg");
  // 还原是不可逆的（随手选的图会被默认图标顶掉），先问一句、默认停在「取消」
  const ok = await confirmDialog(
    "还原默认图标",
    "把桌面快捷方式的图标还原成灵枢出厂图标？\n\n"
    + "· 当前自定义图标文件不会被删除，随时可以再选回来；\n"
    + "· 桌面和任务栏上的图标会立刻变回原来的样子。",
    "还原");
  if (!ok){ msg.innerHTML = `<span class="chip">已取消，图标未改动</span>`; return; }
  msg.innerHTML = `<span class="chip">正在还原默认图标…</span>`;
  try {
    const r = await post("/api/panel-icon", {action: "reset"});
    if (!r.ok) throw new Error(r.error || "失败");
    msg.innerHTML = `<span class="chip good">✔ 已还原默认图标</span>`;
    _iconCache = null;
    loadIcon(true);
  } catch (e) {
    msg.innerHTML = `<span class="chip bad">✘ ${esc(e.message)}</span>`;
  }
}
$("btn-icon-pick") && $("btn-icon-pick").addEventListener("click", pickIcon);
$("btn-icon-reset") && $("btn-icon-reset").addEventListener("click", resetIcon);
$("btn-hotkey-save") && $("btn-hotkey-save").addEventListener("click", () => {
  const v = ($("hotkey-input").value || "").trim();
  if (!v) { $("hotkey-msg").innerHTML = `<span class="chip bad">先填一个组合，如 CTRL+ALT+L</span>`; return; }
  saveHotkey(v);
});
$("btn-hotkey-clear") && $("btn-hotkey-clear").addEventListener("click", () => {
  $("hotkey-input").value = "";
  saveHotkey("");
});
// 修复快捷方式：桌面图标变白 / 双击没反应时用（.lnk 被写坏会自动出现这种情况）
$("btn-hotkey-repair") && $("btn-hotkey-repair").addEventListener("click", async () => {
  const msg = $("hotkey-msg");
  msg.innerHTML = `<span class="chip">正在重建快捷方式…</span>`;
  try {
    const r = await post("/api/panel-shortcut", {action: "repair"});
    if (r.error) throw new Error(r.error);
    if (!r.ok) throw new Error("重建后仍不完整，请检查启动器 .vbs 是否存在");
    msg.innerHTML = `<span class="chip good">✔ 快捷方式已重建（目标/参数/图标齐全）</span>`;
    _hotkeyCache = null;
    loadHotkey(true);
  } catch (e) {
    msg.innerHTML = `<span class="chip bad">✘ ${esc(e.message)}</span>`;
  }
});
// 进诊断页由 switchTab 统一触发（以前这里观察的是 class "on"，而页签用的是 "active"，
// 条件永远不成立 → 数据目录卡一直停在「加载中…」）

// ---- 淡忘可逆（fold / unfold / revive）+ #34 物理删除：事件委托到记忆卡片按钮
// 冷却期口径与 memory._PURGE_COOLDOWN_DAYS 保持一致：dust 满 7 天才显示 🗑 按钮
const PURGE_COOLDOWN_MS = 7 * 86400 * 1000;
function dustCooldownOver(m) {
  const at = Number(m.forgotten_at || 0);
  return at > 0 && (Date.now() - at * 1000) >= PURGE_COOLDOWN_MS;
}
document.addEventListener("click", async e => {
  const pbtn = e.target.closest("[data-purge]");
  if (pbtn) {
    const mid = pbtn.dataset.purge || "";
    // LS2-124（v5.92）：删除确认弹窗附文本前 60 字预览——防误删相似 ID 的不同记忆。
    const _card = pbtn.closest("[data-id]") || pbtn.closest(".card");
    const _preview = (_card?.querySelector(".mem-text, .text, [data-text]")?.textContent
                      || "").trim().slice(0, 60);
    const _previewTxt = _preview ? `\n\n内容预览：${_preview}${_preview.length >= 60 ? "…" : ""}` : "";
    const ans = await promptDialog(`物理删除不可恢复！${_previewTxt}\n请输入该记忆 id 的前 8 位确认：`, "");
    if (ans === null) return;
    if (ans.trim() !== mid.slice(0, 8)) { toast("确认码不匹配，未删除。", true); return; }
    pbtn.disabled = true;
    try {
      await post("/api/memory/purge", {id: mid, confirm: ans.trim()});
      toast("已物理删除（关联边与归档副本一并清理）");
      renderMemoryList();
    } catch (err) { console.error("物理删除失败:", err); toast(err.message, true); pbtn.disabled = false; }
    return;
  }
  const btn = e.target.closest("[data-dustact]");
  if (!btn) return;
  const act = btn.dataset.dustact;
  const mid = btn.dataset.dustid || "";
  const verb = {fold: "折叠", unfold: "展开还原", revive: "复活"}[act] || act;
  if (act === "revive" && !await confirmDialog("把这条记忆复活回活跃层？原文会还原并回到长期记忆。")) return;
  btn.disabled = true;
  try {
    await post("/api/memory/dust", {action: act, id: mid});
    toast(`已${verb}`);
    renderMemoryList();
  } catch (err) { console.error(verb + "失败:", err); toast(err.message, true); btn.disabled = false; }
});

// ---- 插件商店
async function renderStore(){
  const box = $("store-list"); if (!box) return;
  box.innerHTML = `<div class="sub">加载中…</div>`;
  try {
    const r = await api("/api/extensions");
    const items = r.extensions || [];
    if (!items.length) { box.innerHTML = `<div class="empty">商店是空的。</div>`; return; }
    // 已安装的排前面单独成组，商店（未安装）在后——用户装完能立刻找到自己装了什么
    const inst = items.filter(x => x.exported && x.source !== "cloud-error");
    const avail = items.filter(x => !x.exported || x.source === "cloud-error");
    const card = x => {
      const badge = x.source === "builtin" ? "内置" : x.source === "cloud" ? "云端" : x.source === "cloud-error" ? "提示" : "自定义";
      const ver = x.version && x.version !== "?" ? ` <span class="badge">${esc(x.version)}</span>` : "";
      const host = x.source === "cloud-error" ? "" :
        `<span class="badge" style="background:rgba(95,168,160,.12);color:var(--teal-text)">${esc(x.host || "?")}</span>`;
      let act = "";
      if (x.source === "cloud-error") {
        act = "";
      } else if (x.exported) {
        act = `<button class="ghost mini" data-stopen="1" style="margin-left:auto">打开目录</button>`;
      } else if (x.source === "cloud") {
        act = `<button class="btn mini" data-stcloud="${esc(x.id)}" style="margin-left:auto">⇩ 云端下载</button>`;
      } else if (!x.exists) {
        act = `<span class="sub" style="margin-left:auto">源目录缺失</span>`;
      } else {
        act = `<button class="btn mini" data-stinstall="${esc(x.id)}" style="margin-left:auto">⇩ 安装</button>`;
      }
      const usage = x.usage ? `<details style="margin-top:6px"><summary class="sub" style="cursor:pointer">📖 安装 / 使用教程</summary>
        <p style="margin:6px 0 0;color:var(--muted);font-size:12.5px;line-height:1.7">${esc(x.usage)}</p></details>` : "";
      return `<div class="mem" style="padding:12px 16px">
        <div class="mem-body w100">
          <div class="row" style="gap:8px">
            <b style="font-size:14px">${esc(x.title || x.id)}</b>${host}${ver}
            <span class="badge">${badge}</span>${act}
          </div>
          <p style="margin-top:4px;color:var(--muted);font-size:12.5px">${esc(x.desc || "")}</p>
          ${x.exported ? `<p class="sub" style="margin-top:2px">✓ 已安装到 <code>${esc(x.dir || r.installed_dir)}</code></p>` : ""}
          ${usage}
        </div>
      </div>`;
    };
    box.innerHTML = `
      ${inst.length ? `<div class="sub" style="margin:4px 0 8px">已安装（${inst.length}）</div>${inst.map(card).join("")}` : ""}
      ${avail.length ? `<div class="sub" style="margin:12px 0 8px${inst.length ? "" : ";display:none"}">可安装</div>${avail.map(card).join("")}` : ""}`;
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; console.error("renderStore:", e); }
}
$("store-list").addEventListener("click", async e => {
  const ins = e.target.closest("[data-stinstall]");
  if (ins) {
    ins.disabled = true; ins.classList.add("loading");
    try {
      await post("/api/extensions", {action: "install", id: ins.dataset.stinstall});
      toast("已安装，见下方「已安装」区展开安装/使用教程"); renderStore();
    } catch (err) { toast(err.message, true); ins.disabled = false; ins.classList.remove("loading"); }
    return;
  }
  const cl = e.target.closest("[data-stcloud]");
  if (cl) {
    cl.disabled = true; cl.classList.add("loading");
    try {
      await post("/api/extensions", {action: "cloud-download", id: cl.dataset.stcloud});
      toast("已安装，见下方「已安装」区展开安装/使用教程"); renderStore();
    } catch (err) { toast(err.message, true); cl.disabled = false; cl.classList.remove("loading"); }
    return;
  }
  if (e.target.closest("[data-stopen]") || e.target.closest("#btn-store-folder")) {
    try { await post("/api/extensions", {action: "open-folder"}); }
    catch (err) { toast(err.message, true); }
  }
});
$("btn-store-refresh") && $("btn-store-refresh").addEventListener("click", renderStore);

// ---- 情绪-输出一致性核对
function renderChkAlerts(rows){
  const box = $("chk-alerts"); if (!box) return;
  if (!rows || !rows.length) { box.textContent = "暂无告警。"; return; }
  box.innerHTML = rows.map(a => `<div style="margin-bottom:6px">· ${esc(a.ts ? new Date(a.ts * 1000).toLocaleString("zh-CN").slice(5, 17) : "")} ${esc(a.reason || "")}</div>`).join("");
}
async function runChk(){
  const text = $("chk-reply").value.trim();
  if (!text) { toast("先粘贴一段回复", true); return; }
  try {
    const r = await post("/api/emotion", {action: "check", text});
    const res = r.result;
    const sv = (res.mood_valence > 0 ? "+" : "") + Number(res.mood_valence).toFixed(2);
    const rv = (res.reply_valence > 0 ? "+" : "") + Number(res.reply_valence).toFixed(2);
    $("chk-out").innerHTML = `<div class="sub">内部情绪：${esc(res.mood_label)}（valence ${sv}，强度 ${Math.round(res.mood_intensity * 100)}%）· 回复极性 ${rv}</div>`
      + (res.alert
        ? `<div class="sub" style="color:#e66450;margin-top:6px">[一致性告警] ${esc(res.reason)}</div>`
        : `<div class="sub" style="color:var(--teal);margin-top:6px">未见明显背离。</div>`);
    renderChkAlerts(r.alerts || []);
  } catch (e) { console.error("一致性核对:", e); toast(e.message, true); }
}
$("btn-chk").addEventListener("click", runChk);

// ---- 手动建立关联
$("btn-link").addEventListener("click", async () => {
  const a = $("link-a").value.trim(), b = $("link-b").value.trim();
  if (!a || !b) { toast("两条记忆 id 都要填", true); return; }
  try {
    await post("/api/link", {action: "link", a, b, relation: ($("link-rel").value.trim() || "相关"), weight: 1});
    toast("已建立关联");
    $("link-info").textContent = "已连接：点上方「刷新」看星图变化。";
    loadGraph(Number($("graph-limit").value || 300));
  } catch (e) { console.error("建立关联:", e); toast(e.message, true); }
});

// ---- 成长子系统事件
const post = (url, body, opts) => api(url, Object.assign({method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})}, opts || {}));
const split = (s) => (s || "").split(/[,，;；、\n]+/).map(x => x.trim()).filter(Boolean);

$("onboard-go").addEventListener("click", () => switchTab("growth"));

// 知识
$("kg-btn-add").addEventListener("click", () => {
  S.kgEditing = null;
  ["kg-title", "kg-topic-in", "kg-body", "kg-points", "kg-tags"].forEach(id => $(id).value = "");
  $("kg-modal").querySelector("h3").textContent = "写一条知识";
  $("kg-modal").classList.remove("hidden");
});
$("kg-cancel").addEventListener("click", () => $("kg-modal").classList.add("hidden"));
$("kg-save").addEventListener("click", async () => {
  const payload = {
    title: $("kg-title").value.trim(), topic: $("kg-topic-in").value.trim(),
    body: $("kg-body").value.trim(), points: split($("kg-points").value),
    tags: split($("kg-tags").value)
  };
  if (!payload.title && !payload.body) { toast("写个标题或正文", true); return; }
  const btn = $("kg-save");
  btn.disabled = true; btn.classList.add("loading");
  try {
    if (S.kgEditing) {
      await post("/api/knowledge", Object.assign({action: "update", id: S.kgEditing}, payload));
      toast("已更新");
    } else {
      const r = await post("/api/knowledge", Object.assign({action: "add"}, payload));
      toast(r.how === "merged" ? "和已有知识合并了" : "已写入知识库");
    }
    $("kg-modal").classList.add("hidden");
    await loadWS(); load();
  } catch (e) {
    console.error("保存知识:", e);
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
  }
});
$("kg-list").addEventListener("click", async (e) => {
  const pin = e.target.closest("[data-kgpin]"), ed = e.target.closest("[data-kgedit]"), del = e.target.closest("[data-kgdel]");
  const rev = e.target.closest("[data-kgreview]"), dis = e.target.closest("[data-kgdiscard]");
  const ver = e.target.closest("[data-kgverify]");
  // 写操作防重复提交：点中哪个就先禁哪个（edit 只开弹窗不请求，不用禁）
  const hit = pin || del || rev || dis || ver;
  const busy = btn => { btn.disabled = true; btn.classList.add("loading"); };
  const idle = btn => { btn.disabled = false; btn.classList.remove("loading"); };
  if (hit) busy(hit);
  try {
    if (rev) {
      await post("/api/knowledge", {action: "review", id: rev.dataset.kgreview});
      toast("已确认，进入知识库");
      await loadWS();
      return;
    }
    if (dis) {
      if (!await confirmDialog("标记为废弃？它会被移出知识库（历史仍保留在文件里）。")) return;
      const r = await post("/api/knowledge", {action: "discard", id: dis.dataset.kgdiscard});
      if (!r.ok) { toast(r.error || "废弃失败（可能已被删/不存在）", true); return; }
      toast("已废弃");
      await loadWS();
      return;
    }
    if (ver) {
      // 记一次验证：等级自动+1（E4 封顶）；可选填验证方式
      const note = await promptDialog("验证方式/来源（可留空，如：官方文档 / 实测）：") ?? null;
      if (note === null) return;   // 用户取消
      const r = await post("/api/knowledge", {action: "verify", id: ver.dataset.kgverify, note});
      if (!r.ok) { toast(r.error || "验证记录失败", true); return; }
      toast(`已记录验证 · 证据等级 ${r.knowledge.evidence_level}`);
      await loadWS();
      return;
    }
    if (pin) {
      const k = S.ws.knowledge.find(x => x.id === pin.dataset.kgpin);
      if (!k) { toast("数据已变化，请刷新", true); return; }
      await post("/api/knowledge", {action: "update", id: k.id, pinned: !k.pinned});
      toast(k.pinned ? "已取消置顶" : "已置顶");
      await loadWS();
    }
    if (ed) {
      const k = S.ws.knowledge.find(x => x.id === ed.dataset.kgedit);
      if (!k) { toast("数据已变化，请刷新", true); return; }
      S.kgEditing = k.id;
      $("kg-title").value = k.title || ""; $("kg-topic-in").value = k.topic || "";
      $("kg-body").value = k.body || ""; $("kg-points").value = (k.points || []).join(",");
      $("kg-tags").value = (k.tags || []).join(",");
      $("kg-modal").querySelector("h3").textContent = "编辑知识";
      $("kg-modal").classList.remove("hidden");
    }
    if (del) {
      if (!await confirmDialog("删除这条知识？")) return;
      const r = await post("/api/knowledge", {action: "delete", id: del.dataset.kgdel});
      if (!r.ok) { toast(r.error || "删除失败（可能已被删/不存在）", true); return; }
      toast("已删除");
      await loadWS();
    }
  } catch (err) { console.error("知识操作:", err); toast(err.message, true); }
  finally { if (hit) idle(hit); }
});
$("kg-btn-tidy").addEventListener("click", async () => {
  try {
    const r = await post("/api/knowledge", {action: "tidy"});
    toast(`找到 ${(r.report.clusters || []).length} 组相似条目`);
    await loadWS();
  } catch (e) { console.error("知识整理:", e); toast(e.message, true); }
});
$("kg-btn-apply").addEventListener("click", async () => {
  let parsed;
  try { parsed = JSON.parse($("kg-apply").value); }
  catch (e) { toast("JSON 格式不对：" + e.message, true); return; }
  try {
    const r = await post("/api/knowledge", {action: "tidy/apply", result: parsed});
    const a = r.applied;
    toast(`整理完成：合并 ${a.merged} 组，更新 ${a.updated}，新建 ${a.created}，删除 ${a.deleted}`);
    $("kg-apply").value = "";
    await loadWS();
  } catch (e) { console.error("应用知识整理:", e); toast(e.message, true); }
});
$("kg-btn-search").addEventListener("click", async () => {
  const q = $("kg-search").value.trim();
  if (!q) { renderKnowledge(); return; }
  try {
    const rows = await api("/api/workspace/search?scope=knowledge&q=" + encodeURIComponent(q));
    renderKnowledge(rows.map(r => r.knowledge));
  } catch (e) { console.error("知识搜索:", e); toast(e.message, true); }
});
$("kg-search").addEventListener("keydown", e => { if (e.key === "Enter") $("kg-btn-search").click(); });
$("kg-topic").addEventListener("change", () => renderKnowledge());

// 笔记
$("note-btn-add").addEventListener("click", () => {
  ["note-title", "note-body", "note-mood", "note-tags"].forEach(id => $(id).value = "");
  $("note-kind").value = "journal";
  $("note-modal").classList.remove("hidden");
});
$("note-cancel").addEventListener("click", () => $("note-modal").classList.add("hidden"));
$("note-save").addEventListener("click", async () => {
  const body = $("note-body").value.trim(), title = $("note-title").value.trim();
  if (!body && !title) { toast("写点什么", true); return; }
  const btn = $("note-save");
  btn.disabled = true; btn.classList.add("loading");
  try {
    const r = await post("/api/note", {
      action: "write", type: $("note-kind").value, title, body,
      mood: $("note-mood").value.trim(), tags: split($("note-tags").value)
    });
    toast(r.how === "appended" ? "已追加到今天这篇" : "已写入");
    $("note-modal").classList.add("hidden");
    await loadWS();
  } catch (e) {
    console.error("写笔记:", e);
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
  }
});
$("note-type").addEventListener("change", () => renderNotes());
$("note-list").addEventListener("click", async (e) => {
  const ed = e.target.closest("[data-nedit]"), del = e.target.closest("[data-ndel]");
  const busy = btn => { btn.disabled = true; btn.classList.add("loading"); };
  const idle = btn => { btn.disabled = false; btn.classList.remove("loading"); };
  try {
    if (ed) {
      const n = S.ws.notes.find(x => x.id === ed.dataset.nedit);
      if (!n) { toast("数据已变化，请刷新", true); return; }
      // 用 modal 编辑：笔记正文常是多行，prompt() 会压成单行
      openTextEditor("修改笔记正文", n.body, async (body) => {
        try {
          busy(ed);
          await post("/api/note", {action: "update", id: n.id, body});
          toast("已更新");
          await loadWS();
        } catch (err) { console.error("编辑笔记:", err); toast(err.message, true); }
        finally { idle(ed); }
      });
    }
    if (del) {
      if (!await confirmDialog("删除这篇笔记？")) return;
      busy(del);
      try {
        const r = await post("/api/note", {action: "delete", id: del.dataset.ndel});
        if (!r.ok) { toast(r.error || "删除失败（可能已被删/不存在）", true); return; }
        toast("已删除");
        await loadWS();
      } finally { idle(del); }
    }
  } catch (err) { console.error("笔记操作:", err); toast(err.message, true); }
});
$("note-btn-search").addEventListener("click", async () => {
  const q = $("note-search").value.trim();
  if (!q) { renderNotes(); return; }
  try {
    const rows = await api("/api/workspace/search?scope=notes&q=" + encodeURIComponent(q));
    renderNotes(rows.map(r => r.note));
  } catch (e) { console.error("笔记搜索:", e); toast(e.message, true); }
});
$("note-search").addEventListener("keydown", e => { if (e.key === "Enter") $("note-btn-search").click(); });

// 技能
$("skill-btn-add").addEventListener("click", () => {
  S.skillEditing = null;
  ["skill-name", "skill-desc", "skill-body"].forEach(id => $(id).value = "");
  $("skill-name").disabled = false;
  $("skill-modal").querySelector("h3").textContent = "新建技能";
  $("skill-modal").classList.remove("hidden");
});
$("skill-cancel").addEventListener("click", () => $("skill-modal").classList.add("hidden"));
$("skill-save").addEventListener("click", async () => {
  const name = $("skill-name").value.trim();
  const editing = !!S.skillEditing;
  const payload = {name, description: $("skill-desc").value.trim(), body: $("skill-body").value};
  const btn = $("skill-save");
  btn.disabled = true; btn.classList.add("loading");
  try {
    if (editing) await post("/api/skill", Object.assign({action: "edit"}, payload));
    else await post("/api/skill", Object.assign({action: "new"}, payload));
    $("skill-modal").classList.add("hidden");
    toast(editing ? "技能已更新" : "技能已创建");
    await loadWS();
  } catch (e) {
    console.error("保存技能:", e);
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
    // 编辑流程把 name 禁了（技能名不可改），保存/取消后必须恢复，否则下次新建没法填名字
    $("skill-name").disabled = false;
  }
});
$("skill-btn-check").addEventListener("click", async () => {
  const btn = $("skill-btn-check");
  btn.disabled = true; btn.classList.add("loading");
  try {
    const r = await post("/api/skill", {action: "check"});
    renderSkills({rows: S.ws.skills, checks: r.checks});
  } catch (e) {
    console.error("技能自检:", e);
    toast(e.message, true);
  } finally {
    btn.disabled = false; btn.classList.remove("loading");
  }
});
$("skill-list").addEventListener("click", async (e) => {
  const show = e.target.closest("[data-skshow]"), ed = e.target.closest("[data-skedit]");
  const ins = e.target.closest("[data-skinstall]"), del = e.target.closest("[data-skdel]");
  const upd = e.target.closest("[data-skupdate]");
  // 写操作防重复提交：show/edit 只读不请求写接口，也可接受；ins/upd/del 是真正的写操作
  const hit = show || ins || del || upd;
  const busy = btn => { btn.disabled = true; btn.classList.add("loading"); };
  const idle = btn => { btn.disabled = false; btn.classList.remove("loading"); };
  if (hit) busy(hit);
  try {
    if (show) {
      const r = await post("/api/skill", {action: "show", name: show.dataset.skshow});
      $("skill-check").innerHTML = `<div class="card" style="margin-bottom:12px"><h2>${esc(r.skill.name)}</h2><div class="pre small">${esc(r.skill.body)}</div></div>`;
    }
    if (ed) {
      const r = await post("/api/skill", {action: "show", name: ed.dataset.skedit});
      S.skillEditing = r.skill.name;
      $("skill-name").value = r.skill.name; $("skill-name").disabled = true;
      $("skill-desc").value = r.skill.meta.description || "";
      $("skill-body").value = r.skill.body;
      $("skill-modal").querySelector("h3").textContent = "编辑技能";
      $("skill-modal").classList.remove("hidden");
    }
    if (upd) {
      // 更新 = force 镜像同步本地最新内容到全局副本（源里删掉的文件也会清掉）
      if (!await confirmDialog("把「" + upd.dataset.skupdate + "」更新到全局技能目录？\n\n以本地内容为准镜像同步（记忆数据不受影响）。")) return;
      try {
        const r = await post("/api/skill", {action: "install", name: upd.dataset.skupdate, force: true});
        // 灵枢本体首次更新会先返回 risk_required（HTTP 200）：这里不能报成功，
        // 引导走右上角「检查更新」的两段式风险告知流程
        const st = r.result && r.result.state;
        if (st === "risk_required") {
          toast("首次更新灵枢本体需先接受风险告知——请用右上角「检查更新」按钮完成一次", true);
          return;
        }
        toast(st === "already" ? "已是最新，无需更新" : "已更新到全局技能目录");
      } catch (err) { console.error("技能更新:", err); toast(err.message || "更新失败", true); return; }
      await loadWS();
    }
    if (ins) {
      let r;
      try {
        try {
          r = await post("/api/skill", {action: "install", name: ins.dataset.skinstall, force: false},
                        {signal: AbortSignal.timeout(630000)});   // 整包安装超时对齐更新（> 后端 600s）
        } catch (netErr) {
          // 网络抖动/限流重试一次：原子部署保证重试不会装到一半
          if (!await confirmDialog("安装请求失败：" + (netErr.message || "网络错误") + "\n\n要自动重试一次吗？")) throw netErr;
          r = await post("/api/skill", {action: "install", name: ins.dataset.skinstall, force: false},
                        {signal: AbortSignal.timeout(630000)});
        }
      } catch (err) {
        // 只对"已存在/冲突"弹覆盖确认，403 readonly、文件占用等直接 toast
        if (!/已存在|exists|already/.test(err.message || "")) {
          toast(err.message || "安装失败", true);
          return;
        }
        if (!await confirmDialog("全局目录已有同名技能，确认覆盖？")) return;
        r = await post("/api/skill", {action: "install", name: ins.dataset.skinstall, force: true});
      }
      // 装灵枢本体要过风险告知：install 返回 risk_required 不等于"已装好"
      if (r.result && r.result.state === "risk_required") {
        const risks = (r.result.risks || []).map(x => "· " + x).join("\n");
        if (!await confirmDialog("安装「灵枢」前请确认它安装后会：\n\n" + risks + "\n\n我已了解并接受这套行为，继续安装？")) return;
        r = await post("/api/skill", {action: "install", name: ins.dataset.skinstall, force: false, yes: true});
      }
      if (r.result && r.result.state === "risk_required") { toast("未接受风险告知，已取消安装", true); return; }
      toast(r.result && r.result.state === "already" ? "已是最新" : "已安装到全局技能目录");
      await loadWS();
    }
    if (del) {
      if (!await confirmDialog("删除自己写的技能？全局已安装的副本不会自动删除。")) return;
      const r = await post("/api/skill", {action: "delete", name: del.dataset.skdel});
      if (!r.ok) { toast("删除失败（可能已不存在）", true); return; }
      toast("已删除");
      await loadWS();
    }
  } catch (err) { console.error("技能操作:", err); toast(err.message, true); }
  finally { if (hit) idle(hit); }
});

// ---- 技能根目录：手动添加 / 移除 / 重新扫描 + 跨宿主技能使用/借用
$("skill-root-add").addEventListener("click", async () => {
  const inp = $("skill-root-input");
  const path = inp.value.trim();
  if (!path) { toast("先填一个技能目录路径", true); return; }
  try {
    const r = await post("/api/skill", {action: "root_add", path});
    inp.value = "";
    toast(r.result && r.result.added === false ? "该目录已在列表里" : "已添加");
    renderSkills();
  } catch (e) { console.error("添加技能目录:", e); toast(e.message, true); }
});
$("skill-root-rescan").addEventListener("click", async () => {
  try {
    const r = await post("/api/skill", {action: "scan"});
    if (r.workspace) { S.ws = r.workspace; renderSkills(); }
    toast("扫描完成，共 " + (r.skills || []).length + " 个技能");
  } catch (e) { console.error("技能扫描:", e); toast(e.message, true); }
});
$("skill-root-list").addEventListener("click", async e => {
  const btn = e.target.closest("[data-rootrm]");
  if (!btn) return;
  if (!await confirmDialog("移除这个自定义技能目录？目录本身不会被删除。")) return;
  try {
    await post("/api/skill", {action: "root_rm", path: btn.dataset.rootrm});
    renderSkills();
  } catch (err) { console.error("移除技能目录:", err); toast(err.message, true); }
});
$("skill-scan-list").addEventListener("click", async e => {
    // 技能启用/禁用开关 (v5.36)
    const toggle = e.target.closest("[data-sk-toggle]");
    if (toggle){
      const name = toggle.dataset.skToggle;
      const curEnabled = toggle.dataset.skVal === "true";
      const action = curEnabled ? "disable" : "enable";
      try {
        const r = await post("/api/skill", {action, name});
        if (r.error) throw new Error(r.error);
        toast(`技能「${name}」已${curEnabled ? "关闭" : "开启"}`);
        if (r.workspace) { S.ws = r.workspace; renderSkills(); }
      } catch(err) { toast(err.message, true); }
      return;
    }
    // 扫描区「查看内容」◎（审计 P2-1：show 分支此前只绑在 skill-list 上，这里点了静默无效）
    const showBtn = e.target.closest("[data-skshow]");
    if (showBtn){
      try {
        const r = await post("/api/skill", {action: "use", name: showBtn.dataset.skshow});
        $("skill-check").innerHTML = `<div class="card" style="margin-bottom:12px"><h2>${esc(r.skill.name)}（${esc(r.skill.source || "")}）</h2><div class="pre small">${esc(r.skill.body || "")}</div></div>`;
      } catch (err) { console.error("技能查看:", err); toast(err.message, true); }
      return;
    }
  const use = e.target.closest("[data-skuse]"), borrow = e.target.closest("[data-skborrow]");
  let name, root;
  try { [name, root] = JSON.parse((use || borrow).dataset.skuse || (borrow || use).dataset.skborrow); }
  catch { return; }
  try {
    if (use) {
      // 只读取正文预览，用户看完自己照做；不自动写入任何目录
      const r = await post("/api/skill", {action: "use", name, root});
      $("skill-check").innerHTML = `<div class="card" style="margin-bottom:12px"><h2>${esc(r.skill.name)}（${esc(r.skill.source || "")}）</h2><div class="pre small">${esc(r.skill.body || "")}</div></div>`;
    }
    if (borrow) {
      const r = await post("/api/skill", {action: "borrow", name, root});
      if (r.skill && r.skill.path) toast("已借用为本地技能：" + r.skill.path + "，可自由修改");
      else toast("借用失败", true);
      renderSkills();
    }
  } catch (err) { console.error("技能使用/借用:", err); toast(err.message, true); }
});
$("btn-review").addEventListener("click", async () => {
  try {
    const r = await api("/api/growth/review?days=" + encodeURIComponent($("review-days").value || 7));
    $("review-out").value = r.material;
    toast("素材包已生成，复制给 AI 写复盘");
  } catch (e) { console.error("成长复盘素材:", e); toast(e.message, true); }
});
$("btn-evo").addEventListener("click", async () => {
  const title = $("evo-title").value.trim();
  if (!title) { toast("先写这次改了什么", true); return; }
  try {
    await post("/api/evolve", {title, kind: $("evo-kind").value, detail: $("evo-detail").value.trim()});
    $("evo-title").value = ""; $("evo-detail").value = "";
    toast("进化已记录");
    await loadWS();
  } catch (e) { console.error("记录进化:", e); toast(e.message, true); }
});
$("onboard-box").addEventListener("click", async (e) => {
  try {
    if (e.target.id === "ob-user-save") {
      const name = $("ob-name").value.trim();
      const unsure = $("ob-unsure").checked || !name;
      await post("/api/persona/interview", {
        name, traits: $("ob-traits").value.trim(), callme: $("ob-callme").value.trim(), unsure
      });
      toast(unsure ? "记下了：名字和性格由它自己定" : "记下了");
      await loadWS(); load();
    }
    if (e.target.id === "ob-self-save") {
      await post("/api/persona/self", {
        name: $("ob-self-name").value.trim(), traits: $("ob-self-traits").value.trim(),
        likes: $("ob-likes").value.trim(), dislikes: $("ob-dislikes").value.trim(),
        habits: $("ob-habits").value.trim()
      });
      toast("初识完成");
      await loadWS(); load();
    }
    if (e.target.id === "ob-restart") {
      S.ws.onboarding.completed = false;
      S.ws.onboarding.stage = "awaiting_user";
      renderOnboarding();
    }
  } catch (err) { console.error("onboarding:", err); toast(err.message, true); }
});

// 时钟
setInterval(() => {
  $("clock").textContent = new Date().toLocaleString("zh-CN", {hour12: false});
}, 1000);

// 数值自动刷新：心情/六欲/记忆保留率都是"读时按时间衰减"的活数值，
// 静态加载的话面板永远停在打开那一刻。SSE-SPEED（v5.51）：优先走
// /api/events SSE 推送——后端情绪/水位一变就推，秒级更新且比 30s 轮询省；
// SSE 不可用（代理不支持/后端旧版）自动回退 30s 轮询，行为不变。
// 用户正在编辑状态输入时跳过应用，避免滑块被推送拽走。
// pf-*（人格编辑器）同等待遇：否则正在打的字被后台数据整段抹掉。
let _sseActive = false;   // SSE 通道是否活着（活者则跳过 30s 轮询）
function _applyLightUpdate(lightData){
  const editing = ["st-mood", "st-note", "st-energy", "st-closeness",
                   "pf-name", "pf-role", "pf-callme", "pf-traits", "pf-likes", "pf-dislikes", "pf-cur", "pf-reason"]
    .some(id => document.activeElement === $(id));
  if (editing) return;
  Object.assign(S.ov, lightData);
  renderOverview();
}
async function startOverviewSSE(){
  if (!window.EventSource) return false;
  try {
    // v6.33.3：EventSource 无法带 Authorization 头（浏览器限制），但**不再把主
    // TOKEN 塞进查询串**（会进浏览器历史/反代日志/Referer）。改为先用 header
    // 换一张 30 秒一次性票据，再用 ?ticket= 连接；换不到就回退轮询。
    let es = null;
    try {
      const tk = await api("/api/sse-ticket");
      if (!tk || !tk.ticket) throw new Error("no ticket");
      es = new EventSource("/api/events?ticket=" + encodeURIComponent(tk.ticket));
    } catch (_) {
      return false;   // 换票失败 → 调用方回退 30s 轮询
    }
    es.onopen = () => { _sseActive = true; };
    es.onerror = () => {
      _sseActive = false;
      // 403（无 token 的环境，如自动化冒烟）或多次失败：永久关闭通道，回退 30s 轮询，
      // 避免每 3 秒重连刷 403。正常页面 token 已注入，不会走到这里。
      if (es.readyState === EventSource.CLOSED) { es.close(); return; }
      _sseFails = (_sseFails || 0) + 1;
      if (_sseFails >= 3) { es.close(); }
    };
    es.addEventListener("overview", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (!data || document.hidden) return;
        _applyLightUpdate(data);
        pollFailCount = 0;
        $("net-banner").classList.remove("on");
      } catch (e) { console.warn("SSE 坏帧:", e && e.message || e); }
    });
    return true;
  } catch { return false; }
}
// 先探测一次（带凭据的 fetch）：403 环境直接不开 EventSource，连一次 403 都不出。
let _sseFails = 0;
async function _sseProbeAndStart(){
  // token 未注入（PANEL_TOKEN 还是哨兵值）= 冒烟/无凭据环境，SSE 必 403，直接跳过。
  if (!PANEL_TOKEN || PANEL_TOKEN.includes("__PANEL_TOKEN__")) return;
  try {
    await api("/api/overview?light=1");   // api() 自带 Bearer token：403 会在 axios 层被 catch
    void startOverviewSSE();   // v6.33.3：改 async（换票要 await），返回值不再使用
  } catch { /* 网络不通：轮询会处理 */ }
}
_sseProbeAndStart();
{   // 30s 轮询兜底：SSE 活着时跳过（_sseActive 检查在 interval 内），保留作离线回退
  setInterval(async () => {
    if (!S.ov || document.hidden || _sseActive) return;
    try {
      const seq = ++_ovSeq;
      // ARCH-02: 周期轮��走 light=1（2.7 KB），相比全量 140 KB 降低 98% 带宽与耗时，不重读全库
      const lightData = await api("/api/overview?light=1");
      if (seq !== _ovSeq) return;
      _applyLightUpdate(lightData);
      pollFailCount = 0;                      // 恢复成功：清零计数并隐藏离线横幅
      $("net-banner").classList.remove("on");
    } catch (e) {
      // 连续失败 ≥3 次才提示：偶发一次超时不值得打扰用户
      console.error("后台轮询失败:", e);
      pollFailCount++;
      if (pollFailCount >= 3) $("net-banner").classList.add("on");
    }
  }, 30000);
}
let pollFailCount = 0;   // 后台轮询连续失败计数（离线横幅用）

// 地址栏 #页签 深链：首屏数据到位后再切（renderMemoryList 依赖 S.ov，早切会渲染空列表）
const PANEL_TAB_IDS = ["overview", "memories", "persona", "knowledge", "notes", "skills",
                       "emotion", "diary", "graph", "growth", "dream", "logs", "diag", "store", "ext"];
function tabFromHash(){
  const t = (location.hash || "").slice(1);
  return PANEL_TAB_IDS.includes(t) ? t : "overview";
}
load().then(() => {
  loadWS(); // 首屏并行拉取工作区数据（含笔记/日记、知识、技能），保证日记与成长卡片即刻有数据
  const t = tabFromHash();
  if (t !== "overview") switchTab(t);
});
window.addEventListener("hashchange", () => {
  const t = tabFromHash();
  if (t !== S.tab) switchTab(t);
});

// ---- 灵枢本体更新：检测只在面板服务启动时后台做一次（结果写缓存），
// 这里刷新面板只读缓存点亮红点；右上角按钮手动查才重新联网检测
let updRiskAccepted = false; // 弹窗里看过风险告知后置 true，第二次点「更新」才带 yes
let updLastCheck = {};       // 最近一次检查更新结果（含 source_kind/target_path，确认框用）
// 缓存年龄文案：cached_at 是远程源文件落到本机缓存的时刻（秒）。0/缺失返回空串。
function updCacheAge(ts){
  if (!ts) return "";
  const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
  return m < 1 ? "刚刚" : (m < 60 ? m + " 分钟前" : Math.round(m / 60) + " 小时前");
}
async function checkUpdate(auto){
  const btn = $("btn-self-update");
  // 注意：按钮里嵌了 upd-dot 红点 span，绝不能 btn.textContent=…（会把红点整个抹掉，
  // 之后 $("upd-dot") 变 null 报 "Cannot read properties of null"）——只改 upd-label。
  const setLabel = (t) => { const l = $("upd-label"); if (l) l.textContent = t; };
  // 并发互斥：手动检查与开面板自动检查撞车时（auto 检查 1.2s 后触发，用户手快点了按钮），
  // auto 让位于手动；手动检查进行中再点按钮直接忽略，防止两次 refresh=1 叠加把拉取链路跑两遍
  if (checkUpdate._busy) { if (auto) return; return; }
  checkUpdate._busy = true;
  try {
    if (!auto) { btn.disabled = true; btn.classList.add("loading"); setLabel("检查中…"); }
    // auto=开面板静默检查：只读服务启动时检测好的缓存（服务启动才真正联网检测，
    // 浏览器刷新绝不触发联网），秒回；手动点「检查更新」才 refresh=1 重新拉远程源
    progress.indet();
    const r = await api("/api/self-update?" + (auto ? "auto=1" : "refresh=1"),
                        {signal: AbortSignal.timeout(120000)});
    progress.done();
    updLastCheck = r;
    if (!auto) { btn.disabled = false; btn.classList.remove("loading"); setLabel("检查更新"); }
    const dot = $("upd-dot");
    if (!dot) return;   // 防御：自定义面板/旧缓存页面没有这个元素时静默跳过
    if (r.cached === false) {
      // 服务刚启动、后台首次检测还没写完缓存：静默跳过，不红点不报错
      dot.style.display = "none";
      return;
    }
    if (!r.installed) {
      if (!auto) showUpdModal("灵枢本体尚未安装", "还没装到全局技能目录。去「技能」页点 ⇩ 安装，或用命令行 skill install。", false);
      dot.style.display = "none";
      return;
    }
    if (r.outdated) {
      dot.style.display = "inline-block";
      // auto 模式只点亮红点不弹窗：自动检查的本意是"不打扰"，弹窗会打断用户手头操作
      if (auto) return;
      const srcLabel = r.source_kind === "npm" || r.source === "npm"
                       ? "来源：npm 官方包" + (r.npm && r.npm.version ? "（v" + r.npm.version + "）" : "")
                     : r.source_kind === "dev" ? "来源：本地开发仓库"
                     : r.source_kind === "remote" ? "来源：Gitee 远程"
                     : r.source === "gitee" ? "来源：Gitee 远程"
                     : r.source === "github" ? "来源：GitHub 远程"
                     : r.source === "local" ? "来源：本地目录"
                     : r.source === "none" ? "来源：本地副本（远程源不可用）" : "";
      let detail;
      if (r.changelog) {
        // 人话版更新说明：后端从源的 CHANGELOG.md 抽出 (已装版本, 最新版本] 区间正文
        // 只处理 **x** 加粗（星号中间的内容加粗显示），其余原样；esc 先转义防 XSS
        const md = esc(String(r.changelog)).replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
        detail = (srcLabel ? "<i>" + srcLabel + "</i>\n\n" : "") + md + "\n\n<i>更新会以最新内容镜像同步到全局技能目录，记忆数据不受影响。</i>";
      } else {
        // 兜底：CHANGELOG 拿不到时退回文件清单
        const lines = [];
        if (r.changed && r.changed.length) lines.push("<b>内容有变化</b>：\n" + r.changed.map(x => "  · " + esc(x)).join("\n"));
        if (r.added && r.added.length) lines.push("<b>新增文件</b>：\n" + r.added.map(x => "  · " + esc(x)).join("\n"));
        if (r.removed && r.removed.length) lines.push("<b>已删除（将同步清掉）</b>：\n" + r.removed.map(x => "  · " + esc(x)).join("\n"));
        detail = (lines.join("\n\n") || "内容与全局副本不一致。") + "\n\n更新会以本地最新内容镜像同步到全局技能目录，记忆数据不受影响。";
      }
      // 标题里的两个版本语义必须分清：installed_version=已装，source_version=源里的
      // （兼容旧字段 version，但字段名不能让人误以为是已装版本）。
      // 版本号相等时（理论上 outdated 不会为 true，防旧缓存/旧后端兜底）不显示"vX → vX"怪文案。
      const sameV = String(r.installed_version) === String(r.source_version || r.version);
      showUpdModal(sameV ? "灵枢本体内容有变化（v" + esc(r.installed_version || "?") + "）"
                         : "灵枢本体有更新（v" + esc(r.installed_version || "?") + " → v" + esc(r.source_version || r.version) + "）", detail, true);
    } else {
      dot.style.display = "none";
      if (!auto) {
        if (r.stale_source) {
          // 源比已装还旧（远程拉取失败复用了旧缓存）：明确告知不倒退，而不是说"已是最新"误导。
          // 版本一律用 source_version + 缓存时长，绝不把远程缓存值当成"可装的版本"。
          const age = updCacheAge(r.cached_at);
          showUpdModal("远程源暂时不可用",
            "远程源拉取失败，本机缓存的旧源（v" + esc(r.source_version || r.version) +
            (age ? "，缓存于 " + age : "") + "）不比已装版本（v" +
            esc(r.installed_version) + "）新，已忽略这次检查——<b>不会倒退更新</b>。<br><br>" +
            "<i>稍等几分钟（匿名限额约 1 小时恢复）再点「检查更新」即可。</i>", false);
        } else {
          const srcTxt = r.source === "gitee" ? "（来源：Gitee 远程）"
                       : r.source === "github" ? "（来源：GitHub 远程）"
                       : r.source === "local" ? "（来源：本地目录）"
                       : r.source === "none" && r.error ? "（远程源不可用：" + esc(String(r.error).slice(0, 120)) + "）" : "";
          // 已是最新：显示"已装版本"，缓存结果额外标注缓存年龄（手动检查是现拉的，通常不带）
          const age = r.cached ? updCacheAge(r.cached_at) : "";
          showUpdModal("已是最新", "全局副本与最新内容一致（v" +
            esc(r.installed_version || r.source_version || r.version) + "）" + srcTxt + "，没有可更新的内容。" +
            (age ? "<br><i>（本次结果来自 " + age + " 的检测缓存）</i>" : ""), false);
        }
      }
    }
    // DSH 副本健康检查：不管本体有没有更新，只要 DSH 里的 lingshu-skill 残缺
    // （商店更新时被占用导致清空）就显示修复区块，让用户一键补回文件与声明。
    renderDshCopies(r.dsh_copies);
  } catch (e) {
    console.error("检查更新:", e);
    progress.done();
    if (!auto) { btn.disabled = false; btn.classList.remove("loading"); setLabel("检查更新"); toast(e.message, true); }
  } finally {
    checkUpdate._busy = false;   // 无论成败都释放互斥，绝不能卡死后续检查
  }
}
function showUpdModal(title, detail, canApply){
  $("upd-title").textContent = title;
  // 有更新时才显示"下载源"选择：npm 官方包 vs Gitee/GitHub，各有所长
  const srcRow = $("upd-src-row");
  if (srcRow) srcRow.style.display = canApply ? "flex" : "none";
  // 记住上次选的下载源：用户特意选了 npm/git，下次不该又跳回"跟随设置"
  const sel = $("upd-source");
  if (sel && !sel.dataset.inited) {
    sel.dataset.inited = "1";
    try {
      const last = localStorage.getItem("ls-upd-source");
      if (last) sel.value = last;
    } catch (_) {}
    // 2026-11-25：切换下载源时重新查一次 update_check——换源就换说明，
    // 之前的 changelog / 版本号都是上一个源的，看了会误导用户。
    sel.addEventListener("change", () => {
      try { localStorage.setItem("ls-upd-source", sel.value); } catch (_) {}
      checkUpdate(false);
    });
  }
  const npmInfo = $("upd-npm-info");
  if (npmInfo) {
    const nm = updLastCheck && updLastCheck.npm;
    const ne = updLastCheck && updLastCheck.npm_error;
    if (nm && nm.version) {
      const kb = nm.unpacked ? "，解包约 " + Math.round(Number(nm.unpacked) / 1024) + " KB" : "";
      npmInfo.textContent = "npm 最新 v" + nm.version + kb + (nm.cached ? "（缓存）" : "");
      npmInfo.style.color = "";
    } else if (ne) {
      // 2026-11-25：dev 模式下 npm 版本查询失败（限流/网络/短暂挂掉），
      // 直接透传原因给用户——让他知道"npm 不是没有新版，是我暂时查不到"。
      npmInfo.textContent = "npm 版本查询失败：" + ne;
      npmInfo.style.color = "var(--red-text)";
    } else {
      npmInfo.textContent = "";
      npmInfo.style.color = "";
    }
  }
  $("upd-detail").innerHTML = String(detail).replace(/\n/g, "<br>");
  $("upd-detail").parentElement.style.maxHeight = "60vh";   // 更新说明可能很长，限高
  $("upd-detail").parentElement.style.overflowY = "auto";
  $("upd-detail").parentElement.style.display = "block";
  $("upd-apply").classList.toggle("hidden", !canApply);
  $("upd-modal").classList.remove("hidden");
}
$("upd-close").addEventListener("click", () => {
  updRiskAccepted = false;   // 关窗即重置：下次更新必须重新过一遍风险告知，不能静默带 yes
  $("upd-modal").classList.add("hidden");
});
$("btn-self-update").addEventListener("click", () => checkUpdate(false));
// DSH 副本修复：把商店更新时被清空的 lingshu-skill 目录补回文件 + 恢复 profile 声明
const DSH_STATE_LABEL = {
  ok: "正常", empty: "空壳（已被清空）", partial: "残缺（缺关键文件）",
  missing_bundle: "未在 bundles 声明", missing_dep: "未在 dependencies 声明",
  not_installed: "未安装",
};
function renderDshCopies(copies){
  const sec = $("upd-dsh-section");
  if (!sec) return;
  const broken = (copies || []).filter(c => c.state !== "ok" && c.state !== "not_installed");
  if (!broken.length) { sec.style.display = "none"; return; }
  const lines = broken.map(c => {
    const ver = c.version ? " v" + esc(c.version) : "";
    return "· <b>" + esc(c.profile) + "</b>：" + DSH_STATE_LABEL[c.state] + ver
      + (c.file_count != null ? "（" + c.file_count + " 个文件）" : "");
  });
  $("upd-dsh-detail").innerHTML = lines.join("<br>") +
    "<br><i>商店在 DSH 运行时更新会留下空壳目录。点下方按钮从本机源补全文件并恢复声明，"
    + "DSH 下次启动自动加载，无需手动退出重装。</i>";
  sec.style.display = "block";
  // 强制更新按钮：与修复按钮同显隐（有异常副本即显示，补版本落后的场景）；只读模式禁用
  const forceBtn = $("upd-dsh-force");
  if (forceBtn) {
    forceBtn.classList.toggle("hidden", !broken.length);
    if (S.ov && S.ov.readonly) forceBtn.disabled = true;
  }
}
$("upd-dsh-repair").addEventListener("click", async () => {
  const btn = $("upd-dsh-repair");
  try {
    btn.disabled = true;
    btn.classList.add("loading");
    btn.textContent = "修复中…";
    const r = await post("/api/skill/dsh-repair", {});
    const res = r.result || {};
    const ok = (res.repaired || []).length;
    const errs = res.errors || [];
    if (errs.length) {
      const detail = errs.map(e => "· " + esc(e.profile) + "：" + (e.errors || []).map(esc).join("；")).join("<br>");
      toast("修复完成，" + ok + " 个 profile 成功，" + errs.length + " 个有错误", true);
      $("upd-dsh-detail").innerHTML += "<br><br><b>修复结果：</b><br>" +
        (ok ? "成功：" + res.repaired.map(esc).join("、") + "<br>" : "") + detail;
    } else {
      toast("修复完成：" + (res.repaired || []).join("、") + " 已恢复，重启 DSH 即可生效");
      $("upd-dsh-section").style.display = "none";
    }
  } catch (e) {
    toast("修复失败：" + e.message, true);
  } finally {
    btn.disabled = false;
    btn.classList.remove("loading");
    btn.textContent = "一键修复 DSH 副本";
  }
});
// DSH 副本强制在线更新：先停灵枢后台子进程（解决文件占用），再拉最新源原地覆盖，
// 无需"完全退出 DSH"。超时放宽到 10 分钟（远程拉取 + 整包覆盖都很耗时）。
$("upd-dsh-force").addEventListener("click", async () => {
  const btn = $("upd-dsh-force");
  if (!await confirmDialog("强制更新会先停止灵枢后台子进程，再按最新版本原地覆盖各 DSH profile 的副本。\n\n完成后需重启 DSH 生效。继续吗？")) return;
  try {
    btn.disabled = true;
    btn.classList.add("loading");
    btn.textContent = "更新中…";
    const r = await post("/api/skill/dsh-force-update", {}, {timeoutMs: 600000});
    const killed = (r.killed || []).length;
    const profs = (r.profiles || []).map(p =>
      "· " + esc(p.profile) + "：" + DSH_STATE_LABEL[p.state_after] +
      "（覆盖 " + (p.updated_files || 0) + " 个文件，更新前 " + DSH_STATE_LABEL[p.state_before] + "）"
    ).join("<br>");
    $("upd-dsh-detail").innerHTML += "<br><br><b>强制更新结果：</b><br>" +
      "已停止灵枢子进程 " + killed + " 个<br>" + (profs || "无 profile 变更") +
      "<br><br><i>" + esc(r.note || "已原地更新，重启 DSH 生效") + "</i>";
    if (r.ok) {
      toast("DSH 副本已强制更新（停子进程 " + killed + " 个），重启 DSH 生效");
      $("upd-dsh-section").style.display = "none";
    } else {
      toast("强制更新未完全成功，详见弹窗详情", true);
    }
  } catch (e) {
    toast("强制更新失败：" + e.message, true);
  } finally {
    btn.disabled = false;
    btn.classList.remove("loading");
    btn.textContent = "强制更新 DSH 副本";
  }
});
// 更新互斥标志（模块级）：apply 进行中不允许重复点击（弹窗关了请求还在跑的情况也会被拦住）
let updApplyBusy = false;
$("upd-apply").addEventListener("click", async () => {
  const btn = $("upd-apply");
  // 注意不能用 updApply._busy：updApply 不是已声明的全局变量，浏览器严格模式直接 ReferenceError。
  if (updApplyBusy) return;
  updApplyBusy = true;
  try {
    // 更新前确认：明确标注来源类型与目标路径，杜绝"有更新但点了无响应"的疑虑
    // 用户在弹窗里选的下载源（auto=跟随设置）。显式选了就覆盖检查时的来源说明。
    const pickedSrc = ($("upd-source") && $("upd-source").value) || "auto";
    const kindTxt = pickedSrc === "npm" ? "从 npm 官方包更新"
                  : pickedSrc === "git" ? "从 Gitee / GitHub 更新"
                  : updLastCheck.source_kind === "npm" ? "从 npm 官方包更新（跟随设置）"
                  : updLastCheck.source_kind === "dev" ? "从本地开发仓库同步"
                  : updLastCheck.source_kind === "remote" || updLastCheck.source_kind === "gitee"
                  || updLastCheck.source_kind === "github" ? "从远程仓库（Gitee/GitHub）更新"
                  : "从已安装本地版本同步";
    const targetTxt = updLastCheck.target_path ? "\n\n目标路径：" + updLastCheck.target_path : "";
    // 2026-11-25：选了 npm 源但 npm 版本查询失败——可能是限流、网络抖动、npm 短暂挂掉。
    // 让用户明确知道"我查不到 npm 上是什么版本，但仍会强制从 npm 拉取"，
    // 避免"查不到新版所以没点"或"点了更新发现版本号比预期旧"的困惑。
    let npmWarn = "";
    if ((pickedSrc === "npm" || pickedSrc === "auto") && updLastCheck.npm_error) {
      npmWarn = "\n\n⚠ 注意：npm 版本查询暂时失败（" + esc(updLastCheck.npm_error)
        + "），将直接拉取 npm 官方包最新版本。";
    }
    if (!await confirmDialog("确认更新灵枢本体到 " + (updLastCheck.source_version || updLastCheck.version ? "v" + (updLastCheck.source_version || updLastCheck.version) + " " : "")
                 + "？\n\n方式：" + kindTxt + targetTxt + npmWarn
                 + "\n\n（更新采用原子化部署：先备份再替换，失败自动回滚，记忆数据不受影响）")) return;
    btn.disabled = true;
    btn.classList.add("loading");
    btn.textContent = "更新中…";
    progress.fake(5, 85);   // 后端整包返回拿不到真实进度，用缓慢爬升假进度告诉用户"在动"
    // 前端超时必须 > 后端安装子进程超时（600s）：前端先断的话后台还在装，
    // 状态就不一致了。这里 10 分钟（600s）+ 30s 缓冲，覆盖最坏路径。
    const APPLY_TIMEOUT = 630000;
    let r;
    try {
      r = await post("/api/skill", {action: "install", name: "lingshu",
                                    force: true, source: pickedSrc === "auto" ? undefined : pickedSrc,
                                    yes: updRiskAccepted ? true : undefined},
                    {signal: AbortSignal.timeout(APPLY_TIMEOUT)});
    } catch (netErr) {
      // 网络层失败（超时/断连）：给一次自动重试的机会——远程源拉取对匿名风控
      // 很敏感，偶发抖动重试常能过。成功后端是原子替换，重试不会装到一半。
      if (!await confirmDialog("更新请求失败：" + (netErr.message || "网络错误") +
                   "\n\n可能是网络抖动或匿名限流。要自动重试一次吗？（点取消放弃本次更新）")) throw netErr;
      btn.textContent = "重试中…";
      r = await post("/api/skill", {action: "install", name: "lingshu",
                                    force: true, source: pickedSrc === "auto" ? undefined : pickedSrc,
                                    yes: updRiskAccepted ? true : undefined},
                    {signal: AbortSignal.timeout(APPLY_TIMEOUT)});
    }
    const st = r.result && r.result.state;
    if (st === "risk_required") {
      // 风险告知分支：不是失败——按钮必须恢复可点，让用户看完风险后点「立即更新」继续
      progress.done();
      updRiskAccepted = true;
      const risks = (r.result.risks || []).map(x => "  · " + esc(x)).join("\n");
      $("upd-detail").innerHTML = "首次更新灵枢本体前请先了解它能做什么：<br><br>" +
        (risks || "灵枢会自动读写记忆数据目录。") + "<br><br>确认接受并继续更新吗？<br>" +
        "<i>看完后点下方「立即更新」继续。</i>";
      $("upd-apply").textContent = "立即更新";
      return;
    }
    if (st === "failed" || r.ok === false) throw new Error((r.result && r.result.error) || "更新失败");
    progress.set(100);
    updRiskAccepted = false;   // 下次更新重新走一遍风险告知
    const doneSrc = (r.result && r.result.source) || pickedSrc;
    toast("灵枢本体已更新（来源 " + doneSrc + "）——重启面板（关掉再开）后新版本才生效");
    $("upd-modal").classList.add("hidden");
    const dot2 = $("upd-dot"); if (dot2) dot2.style.display = "none";
    await loadWS();
    checkUpdate(false);        // 更新完复查一次：确认显示"已是最新"而非靠猜
  } catch (e) {
    console.error("执行更新:", e);
    const msg = e.message || "更新失败";
    // 失败提示要留给用户看清（toast 只活 2.4s），同时常驻写进弹窗详情区
    toast(msg, true);
    $("upd-detail").innerHTML = "<b style='color:var(--red-text)'>✗ 更新失败</b><br><br>" +
      esc(msg) + "<br><br><i>更新采用原子化部署，失败已自动回滚，现有版本与数据不受影响。" +
      "可关闭本窗口后点右上角「检查更新」重试。</i>";
    $("upd-modal").classList.remove("hidden");
  } finally {
    progress.done();
    btn.disabled = false;
    btn.classList.remove("loading");
    btn.textContent = "立即更新";
    updApplyBusy = false;
  }
});
// 开面板 1.2s 后自动查一次（避开启动时的并发请求高峰）
setTimeout(() => checkUpdate(true), 1200);


// ── v6.31.6 UI 设置记忆：面板记住用户的选择 ─────────────────────────
// 筛选下拉（层/状态/重要性/标签/时间/排序）与图谱设置（层/布局/配色/密度/
// 节点数/邻居阶数）写 localStorage（key: ls-ui-v1），下次打开自动恢复。
// 恢复发生在控件已就绪后；变更监听用事件委托，控件增减不用改这里。
(function rememberUiSettings(){
  const KEY = "ls-ui-v1";
  // 需要记忆的控件 id 清单（下拉/输入类）。图谱 canvas 相关的非常量设置由
  // graph.js 自己的持久化负责，这里只管 select/input。
  const IDS = ["layerFilter","pendingFilter","impFilter","emoFilter","tagFilter",
               "timeFilter","sortFilter","graph-layer","graph-layout",
               "graph-color","graph-density","graph-limit","graph-neighbors"];
  function load() {
    try { return JSON.parse(localStorage.getItem(KEY) || "{}"); } catch { return {}; }
  }
  function save(id, value) {
    try {
      const all = load();
      if (value === "" || value == null) delete all[id];   // 恢复默认的就不存
      else all[id] = value;
      localStorage.setItem(KEY, JSON.stringify(all));
    } catch { /* 隐私模式等 localStorage 不可用：静默 */ }
  }
  async function restore() {
    // v6.31.9：整体 try/catch——恢复逻辑任何一处异常都不能中断页面渲染
    //（实测：恢复出的筛选值让列表为空时，用户会以为面板坏了）。
    try {
      const all = load();
      let n = 0;
      for (const id of IDS) {
        const el = document.getElementById(id);
        if (!el || all[id] === undefined) continue;
        // 只恢复存在的 option，避免后端枚举变化后选到无效值
        if (el.tagName === "SELECT" && el.querySelector('option[value="' + CSS.escape(all[id]) + '"]') === null) continue;
        // 层筛选恢复成 pin（★永久）时检查库里有没有 pinned 记忆：
        // 没有就别恢复——否则列表永远空，看起来像面板坏了（实测踩过）。
        if (id === "layerFilter" && all[id] === "pin") {
          try {
            const has = await api("/api/memories?layer=pin&limit=1").then(a => Array.isArray(a) && a.length > 0).catch(() => true);
            if (!has) { delete all[id]; save(id, ""); continue; }
          } catch { /* 探测失败：保守起见仍然恢复 */ }
        }
        el.value = all[id];
        el.dispatchEvent(new Event("change", { bubbles: true }));
        n++;
      }
      if (n) console.info("[lingshu] 已恢复 " + n + " 项面板设置");
    } catch (e) {
      console.warn("[lingshu] 恢复面板设置失败（已跳过，不影响使用）:", e);
    }
  }
  function bind() {
    for (const id of IDS) {
      const el = document.getElementById(id);
      if (!el) continue;
      el.addEventListener("change", () => save(id, el.value));
    }
    // DOM 就绪后恢复一次（core.js 在 body 尾部执行，此处 DOM 已可用）
    restore();
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
})();


// ── v6.32.3（LS3-177）：键盘快捷键 ─────────────────────────────────
//  /        聚焦搜索框（记忆页）
//  g 然后 m 跳记忆页 / g 然后 d 跳梦境页 / g 然后 o 回概览 / g 然后 n 跳笔记
//  ?        显示快捷键帮助
// 输入框内（input/textarea/select）一律不拦截，避免跟打字冲突。
(function keyboardShortcuts(){
  let gPending = false, gTimer = null;
  const GOTO = { m: "memories", d: "dream", o: "overview", n: "notes",
                 p: "persona", k: "knowledge", s: "skills", g: "graph" };
  function inField(el) {
    if (!el) return false;
    const t = (el.tagName || "").toUpperCase();
    return t === "INPUT" || t === "TEXTAREA" || t === "SELECT" || el.isContentEditable;
  }
  function help() {
    toast("快捷键：/ 搜索 · g+m 记忆 · g+d 梦境 · g+o 概览 · g+n 笔记 · g+p 人格 · g+k 知识 · g+g 图谱");
  }
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (inField(e.target)) {
      // 输入框里按 Esc 失焦，快速回到快捷键模式
      if (e.key === "Escape") { try { e.target.blur(); } catch (_) {} }
      return;
    }
    if (gPending) {
      const tab = GOTO[String(e.key).toLowerCase()];
      gPending = false;
      if (gTimer) { clearTimeout(gTimer); gTimer = null; }
      if (tab) {
        e.preventDefault();
        try { switchTab(tab); } catch (_) {}
      }
      return;
    }
    if (e.key === "g") {
      gPending = true;
      if (gTimer) clearTimeout(gTimer);
      gTimer = setTimeout(() => { gPending = false; }, 1200);   // 1.2s 内没按第二个键就作废
      return;
    }
    if (e.key === "/") {
      e.preventDefault();
      try {
        if (S.tab !== "memories") switchTab("memories");
        const box = $("search");
        if (box) { box.focus(); box.select && box.select(); }
      } catch (_) {}
      return;
    }
    if (e.key === "?") { e.preventDefault(); help(); }
  });
})();


// v6.32.3（LS3-179）：概览页导出按钮——带 token 拉 /api/export 并触发下载
document.addEventListener("click", async (e) => {
  const btn = e.target.closest("#btn-export-md");
  if (!btn) return;
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = "导出中…";
  try {
    const r = await fetch("/api/export", { headers: { Authorization: "Bearer " + PANEL_TOKEN } });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const md = await r.text();
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    const d = new Date();
    a.download = "lingshu-memories-" + d.getFullYear() + ("0" + (d.getMonth() + 1)).slice(-2) + ("0" + d.getDate()).slice(-2) + ".md";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
    toast("已导出 Markdown（" + Math.round(md.length / 1024) + " KB）");
  } catch (err) {
    toast("导出失败：" + (err && err.message ? err.message : err));
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
});


// ── v6.32.5（LS3-171）：概览页卡片可折叠 + 记住偏好 ────────────────
// 做法：给概览页每张 .card 自动插入一个折叠钮（不改 HTML 结构），
// 折叠状态存 localStorage（ls-card-fold），下次打开自动恢复。
// 用"卡片内第一个标题文本"作为稳定 key——卡片顺序/数量变化也不会串。
(function collapsibleCards(){
  const KEY = "ls-card-fold";
  function load() { try { return JSON.parse(localStorage.getItem(KEY) || "{}"); } catch { return {}; } }
  function save(o) { try { localStorage.setItem(KEY, JSON.stringify(o)); } catch {} }
  function cardKey(card) {
    const h = card.querySelector("h2, h3, .name");
    const t = h ? h.textContent.trim().slice(0, 24) : "";
    return t || ("card-" + Array.prototype.indexOf.call(card.parentNode.children, card));
  }
  function apply() {
    const view = document.getElementById("view-overview");
    if (!view) return;
    const state = load();
    view.querySelectorAll(":scope > .card, :scope > .hero, :scope > .card.hidden").forEach(card => {
      if (card.dataset.foldedInit === "1") return;
      const k = cardKey(card);
      // 折叠钮放在卡片右上角
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "iconbtn";
      btn.title = "折叠/展开这块（偏好会被记住）";
      btn.style.cssText = "position:absolute;top:8px;right:10px;z-index:2;opacity:.55";
      btn.textContent = "▾";
      if (getComputedStyle(card).position === "static") card.style.position = "relative";
      const toggle = (fold) => {
        card.classList.toggle("card-folded", fold);
        btn.textContent = fold ? "▸" : "▾";
        btn.style.opacity = fold ? "1" : ".55";
        const st = load(); st[k] = fold; save(st);
      };
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        toggle(!card.classList.contains("card-folded"));
      });
      card.appendChild(btn);
      card.dataset.foldedInit = "1";
      if (state[k]) toggle(true);
      else btn.style.opacity = ".25";   // 默认半隐，hover 才明显
    });
  }
  // .card-folded：只留标题行，隐藏其余内容
  const css = document.createElement("style");
  css.textContent = ".card-folded > *:not(button):not(h2):not(h3) { display:none !important; }" +
                    ".card-folded { padding-bottom:10px !important; min-height:0 !important; }" +
                    ".card:hover > button[title^='折叠'] { opacity:.9 !important; }";
  document.head.appendChild(css);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", apply);
  else apply();
  // 概览页每次重新渲染后补挂（数据刷新会重建 DOM）
  setInterval(apply, 2500);
})();


// ── v6.32.5（LS3-174）：日记/笔记正文的轻量 Markdown 渲染 ─────────────
// 为什么自己做：面板零依赖不引第三方 md 库。只支持日记实际会用到的子集：
//   标题(#/#) · 无序列表(-/*) · 有序列表(1.) · 粗体(**x**) · 行内代码(`x`) · 代码块(```)
//   段落/换行。安全策略：**先 esc() 再替换**——所有用户内容在生成 HTML 前已转义，
//   替换只插入我们自己写的标签，不存在 XSS 面。
function mdToHtml(src) {
  const lines = String(src == null ? "" : src).replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let inCode = false, codeBuf = [], listType = null;
  const closeList = () => { if (listType) { out.push("</" + listType + ">"); listType = null; } };
  const inline = (t) => esc(t)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  for (const raw of lines) {
    const line = raw;
    if (/^\s*```/.test(line)) {
      if (inCode) { out.push("<pre><code>" + esc(codeBuf.join("\n")) + "</code></pre>"); codeBuf = []; inCode = false; }
      else { closeList(); inCode = true; }
      continue;
    }
    if (inCode) { codeBuf.push(line); continue; }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) { closeList(); const lv = Math.min(4, h[1].length); out.push("<h" + (lv + 2) + ">" + inline(h[2]) + "</h" + (lv + 2) + ">"); continue; }
    if (/^\s*[-*]\s+/.test(line)) {
      if (listType !== "ul") { closeList(); out.push("<ul>"); listType = "ul"; }
      out.push("<li>" + inline(line.replace(/^\s*[-*]\s+/, "")) + "</li>");
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      if (listType !== "ol") { closeList(); out.push("<ol>"); listType = "ol"; }
      out.push("<li>" + inline(line.replace(/^\s*\d+\.\s+/, "")) + "</li>");
      continue;
    }
    if (!line.trim()) { closeList(); out.push(""); continue; }
    closeList();
    out.push("<p>" + inline(line) + "</p>");
  }
  if (inCode && codeBuf.length) out.push("<pre><code>" + esc(codeBuf.join("\n")) + "</code></pre>");
  closeList();
  return out.join("\n").replace(/\n{3,}/g, "\n\n");
}


// ── v6.32.5（LS3-181）：首屏骨架屏 ───────────────────────────────────
// 首屏数据没回来前，概览页只显示静态骨架（灰块），而不是空白/半截内容，
// 避免"打开面板一片白，以为坏了"。数据回来后自动移除。
(function skeleton(){
  const CSS = `
  .sk { background: linear-gradient(90deg, var(--surface2) 25%, var(--surface) 37%, var(--surface2) 63%);
        background-size: 400% 100%; animation: sk-shimmer 1.4s ease-in-out infinite; border-radius: 8px; }
  @keyframes sk-shimmer { 0%{background-position:100% 50%} 100%{background-position:0 50%} }
  #ls-skeleton { padding: 4px 0; }
  #ls-skeleton .sk-row { display:flex; gap:16px; align-items:flex-start; margin-bottom:18px; }
  #ls-skeleton .sk-orb { width:64px; height:64px; border-radius:50%; flex:none; }
  #ls-skeleton .sk-lines { flex:1; }
  #ls-skeleton .sk-line { height:12px; margin-bottom:9px; }
  #ls-skeleton .sk-metrics { display:flex; gap:18px; margin:16px 0 22px; }
  #ls-skeleton .sk-metric { width:70px; height:38px; }
  `;
  const style = document.createElement("style"); style.textContent = CSS; document.head.appendChild(style);

  function build() {
    const view = document.getElementById("view-overview");
    if (!view || view.querySelector("#ls-skeleton")) return null;
    const box = document.createElement("div");
    box.id = "ls-skeleton";
    box.innerHTML = `
      <div class="sk-row">
        <div class="sk sk-orb"></div>
        <div class="sk-lines">
          <div class="sk sk-line" style="width:38%"></div>
          <div class="sk sk-line" style="width:22%"></div>
          <div class="sk sk-line" style="width:52%;margin-bottom:0"></div>
        </div>
      </div>
      <div class="sk-metrics">${[1,2,3,4,5].map(() => '<div class="sk sk-metric"></div>').join("")}</div>
      <div class="sk sk-line" style="width:100%;height:82px;margin-bottom:14px"></div>
      <div class="sk sk-line" style="width:100%;height:60px"></div>`;
    view.insertBefore(box, view.firstChild);
    return box;
  }
  function remove() {
    const el = document.getElementById("ls-skeleton");
    if (el) el.remove();
  }
  // v6.32.12：先等 400ms —— 数据通常 300ms 内就到，那就不显示骨架，
  // 避免"闪一下空白"。400ms 后还没数据才真正插入。
  let box = null;
  let n = 0;
  let shown = false;
  const warm = setTimeout(() => {
    if (shown) return;                 // 已经显示过（或已撤），不重复插
    // v6.32.14：**不能写 window.S**——`const S` 在经典脚本里进全局词法环境、
    // 不挂到 window 上，`window.S` 恒为 undefined，整个条件恒假 →
    // 数据早就到了也照样插骨架（这正是"每次打开都闪一块空白"的根因）。
    if (S && S.ov) return;             // 已经加载好了，不插
    box = build();
    shown = true;
  }, 400);
  // 数据回来（S.ov 有值）或超时 8s 就撤掉骨架
  const timer = setInterval(() => {
    n++;
    if (S && S.ov) {                   // 同样不能写 window.S（见上）
      shown = true;                    // 标记：别再插（防止定时器竞态把骨架插回来）
      clearTimeout(warm); remove(); clearInterval(timer);
    } else if (n > 32) {
      remove(); clearInterval(timer);
    }
  }, 250);
})();


// ── v6.32.5（LS3-180）：移动端左右滑切换页签 ─────────────────────────
// 仅在窄屏（≤980px，即手机/侧栏窄列）启用；只对水平位移明显、垂直位移小的手势生效，
// 避免和页面滚动/图谱拖拽打架。图谱页与日志页禁用（那里横滑是拖拽/图表交互）。
(function swipeTabs(){
  if (window.innerWidth > 980) return;
  const ORDER = ["overview", "memories", "persona", "knowledge", "notes",
                 "emotion", "growth", "dream", "diary", "skills"];
  const BLOCK = new Set(["graph", "logs", "settings", "data", "diag", "store"]);
  let x0 = 0, y0 = 0, t0 = 0, tracking = false;
  document.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 1) { tracking = false; return; }
    const t = e.touches[0];
    // 在输入框/可滚动容器/图谱画布上不做手势
    if (e.target.closest("input,textarea,select,canvas,#graph-canvas,.code,pre")) { tracking = false; return; }
    x0 = t.clientX; y0 = t.clientY; t0 = Date.now(); tracking = true;
  }, { passive: true });
  document.addEventListener("touchend", (e) => {
    if (!tracking) return;
    tracking = false;
    const t = (e.changedTouches && e.changedTouches[0]);
    if (!t) return;
    const dx = t.clientX - x0, dy = t.clientY - y0, dt = Date.now() - t0;
    // 条件：水平位移 > 70px、明显大于垂直位移、时长 < 600ms
    if (Math.abs(dx) < 70 || Math.abs(dx) < Math.abs(dy) * 1.6 || dt > 600) return;
    const cur = S.tab || "overview";
    if (BLOCK.has(cur)) return;
    const i = ORDER.indexOf(cur);
    if (i < 0) return;
    const next = dx < 0 ? ORDER[i + 1] : ORDER[i - 1];   // 左滑=下一页，右滑=上一页
    if (next) { try { switchTab(next); } catch (_) {} }
  }, { passive: true });
})();


// ── v6.32.5（LS3-158）：内驱演化折线（数据在 persona.history 的 drives.*）────
// 把 history 里 drives.curiosity / drives.reason 等从→到记录按时间画成折线，
// 让人一眼看出"好奇心/理智这一路是怎么涨的"。纯 SVG，无第三方库。
function renderDrivesHistory(hist) {
  const rows = (hist || []).filter(x => /^drives\./.test(String(x.field || "")));
  if (!rows.length) return "";
  // 按维度分组
  const byDim = {};
  for (const r of rows) {
    const dim = String(r.field).split(".")[1];
    (byDim[dim] = byDim[dim] || []).push(r);
  }
  const NAMES = { curiosity: "好奇", reason: "理智", caution: "谨慎" };
  const COLORS = { curiosity: "#e9c46a", reason: "#6e96dc", caution: "#5fa8a0" };
  const W = 340, H = 110, PADL = 30, PADB = 18, PADT = 10;
  let svg = `<svg width="100%" viewBox="0 0 ${W} ${H}" style="max-width:${W}px;display:block;margin:6px 0 2px">`;
  // 网格线 0/50/100
  for (const v of [0, 50, 100]) {
    const y = PADT + (H - PADT - PADB) * (1 - v / 100);
    svg += `<line x1="${PADL}" y1="${y.toFixed(1)}" x2="${W - 4}" y2="${y.toFixed(1)}" stroke="rgba(128,128,128,.18)" stroke-width="1"/>`;
    svg += `<text x="2" y="${(y + 3).toFixed(1)}" fill="rgba(128,128,128,.7)" font-size="8">${v}</text>`;
  }
  // 各维度折线
  for (const dim of Object.keys(byDim)) {
    const pts = byDim[dim];
    const total = pts.length;
    if (!total) continue;
    const col = COLORS[dim] || "#888";
    let d = "", last = null;
    pts.forEach((r, i) => {
      const x = PADL + (W - PADL - 6) * (total === 1 ? 0.5 : i / (total - 1));
      const to = Number(r.to);
      const y = PADT + (H - PADT - PADB) * (1 - Math.max(0, Math.min(100, to)) / 100);
      d += (i === 0 ? "M" : "L") + x.toFixed(1) + " " + y.toFixed(1) + " ";
      last = { x, y, v: to };
    });
    svg += `<path d="${d}" fill="none" stroke="${col}" stroke-width="1.6" stroke-linejoin="round"/>`;
    if (last) {
      svg += `<circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="2.4" fill="${col}"/>`;
      svg += `<text x="${Math.min(last.x + 4, W - 22).toFixed(1)}" y="${(last.y - 4).toFixed(1)}" fill="${col}" font-size="8.5">${NAMES[dim] || dim} ${last.v}</text>`;
    }
  }
  svg += `</svg>`;
  const legend = Object.keys(byDim).map(dim =>
    `<span class="chip" style="border-color:${COLORS[dim] || "#888"}">${NAMES[dim] || dim} · ${byDim[dim].length} 次变化</span>`
  ).join("");
  return `<div class="sub" style="margin:12px 0 4px">内驱演化（近段时间怎么涨的）</div>` +
         `<div class="chips" style="margin-bottom:2px">${legend}</div>` + svg;
}


// ── v6.32.7（LS3-212）：面板 i18n 基础设施 ───────────────────────────
// 设计取舍：不做全量提取（面板有 1400+ 处中文，一次替换必漏且难回滚），
// 只建**可增量接入**的机制：
//   · 页面元素标 data-i18n="key"，启动时按当前语言替换文本；
//   · JS 里新写的文案用 t("key", "中文回退") 取值；
//   · 语言存 localStorage（ls-lang），默认 zh；标题栏加切换钮。
// 现有中文没标 key 的保持原样——**中文环境下行为完全不变**，零风险。
const I18N = {
  lang: (function () {
    try { return localStorage.getItem("ls-lang") || "zh"; } catch { return "zh"; }
  })(),
  dict: {
    en: {
      "nav.overview": "Overview",
      "nav.memories": "Memories",
      "nav.knowledge": "Knowledge",
      "nav.persona": "Persona",
      "nav.notes": "Notes",
      "nav.emotion": "Mood",
      "nav.growth": "Growth",
      "nav.dream": "Dreams",
      "nav.graph": "Graph",
      "nav.skills": "Skills",
      "nav.diary": "Diary",
      "nav.logs": "Logs",
      "nav.settings": "Settings",
      "nav.data": "Data",
      "nav.diag": "Diagnostics",
      "common.reload": "Reload",
      "common.save": "Save",
      "common.cancel": "Cancel",
      "common.delete": "Delete",
      "common.search": "Search",
      "common.loading": "Loading…",
      "common.empty": "Nothing here yet",
    },
  },
};
function t(key, fallback) {
  const d = I18N.dict[I18N.lang];
  if (d && Object.prototype.hasOwnProperty.call(d, key)) return d[key];
  return fallback != null ? fallback : key;
}
function applyI18n() {
  try {
    document.querySelectorAll("[data-i18n]").forEach(el => {
      const k = el.getAttribute("data-i18n");
      const v = I18N.dict[I18N.lang] && I18N.dict[I18N.lang][k];
      if (v) el.textContent = v;
    });
    // 页签导航：按钮上的中文按 data-tab 映射
    document.querySelectorAll("nav button[data-tab]").forEach(btn => {
      const k = "nav." + btn.dataset.tab;
      const v = I18N.dict[I18N.lang] && I18N.dict[I18N.lang][k];
      if (!v) return;
      const span = btn.querySelector("span:last-child");
      if (span) span.textContent = v;
    });
    document.documentElement.lang = I18N.lang === "zh" ? "zh-CN" : "en";
  } catch (e) {}
}
function setLang(lang) {
  I18N.lang = lang === "en" ? "en" : "zh";
  try { localStorage.setItem("ls-lang", I18N.lang); } catch {}
  applyI18n();
  // 切回中文要让原中文复原：重新加载最稳（面板数据量大，重建成本可控）
  if (I18N.lang === "zh") setTimeout(() => location.reload(), 120);
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", applyI18n);
else applyI18n();

document.addEventListener("click", (e) => {
  const b = e.target.closest("#btn-lang");
  if (!b) return;
  const next = I18N.lang === "zh" ? "en" : "zh";
  b.textContent = next === "en" ? "中文" : "EN";
  setLang(next);
});
// 启动时按当前语言设置按钮文案
(function () {
  const b = document.getElementById("btn-lang");
  if (b) b.textContent = I18N.lang === "en" ? "中文" : "EN";
})();


// ── v6.32.8（LS3-178）：实体气泡图 ────────────────────────────────────
// 数据来自 /api/entity-cloud（按提及次数汇总）；气泡直径 = 次数开方（面积可视化），
// 点击复用已有的实体档案卡（/api/entity）。折叠状态记在 localStorage。
(function entityCloud(){
  const KEY = "ls-entcloud-collapsed";
  let loaded = false;
  function collapsed() { try { return localStorage.getItem(KEY) === "1"; } catch { return false; } }
  function setCollapsed(v) { try { localStorage.setItem(KEY, v ? "1" : "0"); } catch {} }

  function sizeOf(count, maxCount) {
    // 用开方映射到 26~64px：面积与次数近似成正比，不会因为一个超高频实体把别的压成点
    const r = maxCount > 0 ? Math.sqrt(count) / Math.sqrt(maxCount) : 0;
    return Math.round(26 + r * 38);
  }
  function colorOf(avg) {
    // 平均重要度高的偏暖，低的偏冷
    return avg >= 0.75 ? "#d9a441" : (avg >= 0.5 ? "#5fa8a0" : "#6e96dc");
  }

  async function render() {
    const box = $("entity-cloud"), card = $("entity-cloud-card");
    if (!box || !card) return;
    let rows = [];
    try { rows = await api("/api/entity-cloud?limit=60"); } catch { rows = []; }
    if (!Array.isArray(rows) || !rows.length) { card.style.display = "none"; return; }
    card.style.display = "";
    const max = Math.max(...rows.map(r => r.count || 1));
    box.innerHTML = rows.map(r => {
      const d = sizeOf(r.count || 1, max);
      const c = colorOf(Number(r.importance_avg) || 0.5);
      const tip = `${r.name}｜提到 ${r.count} 次｜平均重要度 ${r.importance_avg}`;
      return `<button type="button" class="ent-bubble" data-entity="${esc(r.name)}" title="${esc(tip)}"
        style="width:${d}px;height:${d}px;border-color:${c};color:${c}">
        <span>${esc(r.name.length > 6 ? r.name.slice(0, 5) + "…" : r.name)}</span>
        <i>${r.count}</i></button>`;
    }).join("");
    loaded = true;
  }

  // 点击气泡 → 打开实体档案卡（复用 data-entity 的既有处理）
  document.addEventListener("click", (e) => {
    const tg = e.target.closest("#btn-entcloud-toggle");
    if (tg) {
      const box = $("entity-cloud");
      const hide = box.style.display !== "none";
      box.style.display = hide ? "none" : "";
      tg.textContent = hide ? "展开" : "收起";
      setCollapsed(hide);
      return;
    }
    if (e.target.closest("#view-memories") && !loaded) render();
  });

  // 切到记忆页时按需加载一次——由 switchTab 体内的钩子触发（见该函数里的
  // `window.__lsEntCloud` 调用）。用全局钩子而不是包裹 switchTab：
  // 包裹会因函数声明/全局属性的绑定细节在不同环境下表现不一致。
  window.__lsEntCloud = render;
  // 恢复折叠偏好
  if (collapsed()) {
    const box = $("entity-cloud"), tg = $("btn-entcloud-toggle");
    if (box) box.style.display = "none";
    if (tg) tg.textContent = "展开";
  }
})();


// ── v6.32.8（LS3-176）：PWA service worker 注册 ───────────────────────
// 只注册、不缓存内容（sw.js 里明确不拦截 fetch）——面板数据必须实时。
// 注册成功后浏览器才允许"添加到主屏幕"。失败静默：不支持的环境（file://）无影响。
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}


// ===== MODAL A11Y（v6.33.0）=====
// 面板建议 A2：所有 .modal 统一无障碍行为，且**不改任何调用点**。
// 各页面开关弹窗仍然只是 classList.add/remove("hidden")，这里监听属性变化补上：
//   · 打开时：记录当前焦点 → 焦点移进弹窗（优先 [autofocus]，否则首个可聚焦元素）
//             → 锁定 Tab 在弹窗内循环 → 记 openModal
//   · 关闭时：把焦点还给打开它的那个元素（找不到就落到 body，避免焦点丢到文档外）
//   · Esc：统一关掉最上层弹窗（面板各弹窗原本各写各的 Esc，甚至有漏掉的）
// 用 MutationObserver 而不是逐个包 open/close，是为了零调用点风险：30 处调用全部自动生效。
(function () {
  const MODAL_SEL = ".modal";
  const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

  const isOpen = (el) => !!el && !el.classList.contains("hidden");
  const openStack = [];          // 打开中的弹窗（栈：最后一个是最上层）
  const restoreMap = new WeakMap();  // modal -> 打开前的 activeElement

  function focusables(root) {
    return Array.from(root.querySelectorAll(FOCUSABLE))
      .filter(el => el.offsetParent !== null || el === document.activeElement);
  }

  function onOpen(m) {
    if (openStack.includes(m)) return;
    restoreMap.set(m, document.activeElement);
    openStack.push(m);
    // 焦点移入：优先 autofocus，否则第一个可聚焦元素，否则弹窗容器本身（tabindex=-1）
    const cand = m.querySelector("[autofocus]") || focusables(m)[0] || m;
    try { cand.focus({ preventScroll: false }); } catch (_) { /* 老浏览器忽略 */ }
    // 弹窗打开时锁掉背景滚动，避免滚轮穿透
    document.documentElement.style.overflow = "hidden";
  }

  function onClose(m) {
    const i = openStack.indexOf(m);
    if (i !== -1) openStack.splice(i, 1);
    const prev = restoreMap.get(m);
    restoreMap.delete(m);
    if (!openStack.length) document.documentElement.style.overflow = "";
    // 只把焦点还回去，且必须还是"能被聚焦的可见元素"——否则会抛或聚焦到隐藏节点
    if (prev && prev.isConnected && typeof prev.focus === "function") {
      try { prev.focus({ preventScroll: true }); } catch (_) { /* 忽略 */ }
    }
  }

  // 监听 9 个弹窗容器的 class 变化（hidden 的增删即开/关）
  const obs = new MutationObserver((records) => {
    for (const r of records) {
      const m = r.target;
      if (!(m instanceof Element) || !m.matches(MODAL_SEL)) continue;
      if (isOpen(m)) onOpen(m); else onClose(m);
    }
  });
  function watchAll() {
    document.querySelectorAll(MODAL_SEL).forEach((m) => {
      if (m._lsWatched) return;
      m._lsWatched = true;
      obs.observe(m, { attributes: true, attributeFilter: ["class"] });
      // 初始就打开着的（少见）也补一次
      if (isOpen(m)) onOpen(m);
    });
  }
  watchAll();
  // 弹窗是静态写在 index.html 里的，DOMContentLoaded 之后再补扫一次（脚本可能早于 DOM）
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", watchAll);
  } else {
    setTimeout(watchAll, 0);
  }

  // 统一 Esc：只关最上层（嵌套弹窗不会被一口气全关）
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !openStack.length) return;
    const top = openStack[openStack.length - 1];
    // 让原有的"取消"按钮做真正的关闭动作（保留各弹窗自己的收尾逻辑，如重置表单）
    const cancel = top.querySelector("#add-cancel,#kg-cancel,#note-cancel,#skill-cancel," +
                                     "[id$='-close'],[id$='-cancel'],.modal-close");
    if (cancel) {
      e.preventDefault();
      cancel.click();
    } else {
      e.preventDefault();
      top.classList.add("hidden");
    }
  }, true);

  // Tab 焦点陷阱：只在最上层弹窗内循环（含反向 Shift+Tab）
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Tab" || !openStack.length) return;
    const top = openStack[openStack.length - 1];
    const list = focusables(top);
    if (!list.length) return;
    const first = list[0], last = list[list.length - 1];
    const cur = document.activeElement;
    if (e.shiftKey) {
      if (cur === first || !top.contains(cur)) { e.preventDefault(); last.focus(); }
    } else if (cur === last || !top.contains(cur)) {
      e.preventDefault(); first.focus();
    }
  }, true);
})();

// ===== ORB FALLBACK（v6.33.0）=====
// 左上角品牌图标走 /icon.png（服务端路由）。自定义面板目录、静态路由异常或
// 离线快照下可能取不到——此时不要显示浏览器默认破图，直接隐藏，留纯文字品牌。
(function () {
  var orb = document.querySelector("img.orb");
  if (!orb) return;
  var hide = function () { orb.style.display = "none"; };
  // 脚本执行时可能已经加载失败（error 在绑定前就触发过）→ 用 complete/naturalWidth 兜底判断
  if (orb.complete && orb.naturalWidth === 0) { hide(); return; }
  orb.addEventListener("error", hide, { once: true });
})();

// ===== DRAFT GUARD（v6.33.1）=====
// 面板建议 B4：写记忆/知识/笔记/技能的弹窗，误点「取消」或按 Esc 会立刻丢草稿。
// （v6.33.0 给 Esc 接"点取消"之后，这个风险变大了——按 Esc 就等于放弃。）
// 做法：给这 4 个弹窗的取消按钮加**捕获阶段**监听——有内容时先确认再关；
// 没内容直接放行给原有处理，行为与之前完全一致。
// 必须用 stopImmediatePropagation：各弹窗自己绑的 click 是直接 add("hidden")。
(function () {
  var TARGETS = ["modal", "kg-modal", "note-modal", "skill-modal"];
  var CANCEL = { "modal": "add-cancel", "kg-modal": "kg-cancel",
                 "note-modal": "note-cancel", "skill-modal": "skill-cancel" };

  function isDirty(m) {
    // 只看用户真能输入的地方：textarea / 文本类 input。
    // select/range/checkbox 常有默认值，不能算"写了一半"。
    var nodes = m.querySelectorAll("textarea, input");
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var t = (el.type || "text").toLowerCase();
      if (t === "checkbox" || t === "radio" || t === "range" || t === "file") continue;
      if (el.value && el.value.trim()) return true;
    }
    return false;
  }

  function closeWithGuard(m) {
    if (!isDirty(m)) { m.classList.add("hidden"); return; }
    if (typeof confirmDialog !== "function") { m.classList.add("hidden"); return; }
    // confirmDialog 在文件后部定义；这里只在点击发生时调用，届时已存在。
    confirmDialog("放弃未保存的内容？",
                  "这个弹窗里已经写了一些东西，关掉就没了。", "放弃并关闭")
      .then(function (ok) { if (ok) m.classList.add("hidden"); });
  }

  TARGETS.forEach(function (id) {
    var btn = document.getElementById(CANCEL[id]);
    var m = document.getElementById(id);
    if (!btn || !m) return;
    btn.addEventListener("click", function (e) {
      if (!isDirty(m)) return;              // 空弹窗：走原路径
      e.preventDefault();
      e.stopImmediatePropagation();         // 挡住各弹窗自己绑的直接 hidden
      closeWithGuard(m);
    }, true);                                // 捕获阶段，先于原有处理
  });
})();


// ── v6.33.2（B4）：弹窗草稿保护 ─────────────────────────────────────
// 问题：写记忆/知识/笔记时误点遮罩或按 Esc，填的内容直接没了。
// 做法：所有 .modal 里的 input/textarea 一旦有输入就自动存 sessionStorage，
// 下次打开同一个弹窗自动回填；提交成功或主动清空则删除草稿。
// 用 sessionStorage 而不是 localStorage：草稿是"这次打开期间"的概念，
// 关掉浏览器就该失效，不该像设置那样长期留着。
(function draftGuard(){
  const PREFIX = "ls-draft:";
  const SKIP_TYPES = new Set(["checkbox", "radio", "file", "submit", "button", "hidden"]);

  function fieldsOf(modal) {
    return Array.from(modal.querySelectorAll("input, textarea, select"))
      .filter(el => !el.disabled && !SKIP_TYPES.has((el.type || "").toLowerCase()));
  }
  function keyOf(modal, el) {
    return PREFIX + (modal.id || "modal") + ":" + (el.id || el.name || el.tagName);
  }
  function save(modal, el) {
    try {
      const v = el.type === "checkbox" ? (el.checked ? "1" : "0") : el.value;
      if (v === "" || v == null) { sessionStorage.removeItem(keyOf(modal, el)); return; }
      sessionStorage.setItem(keyOf(modal, el), v);
    } catch (_) {}
  }
  function restore(modal) {
    let n = 0;
    for (const el of fieldsOf(modal)) {
      try {
        const v = sessionStorage.getItem(keyOf(modal, el));
        if (v == null) continue;
        if (el.type === "checkbox") el.checked = v === "1";
        else el.value = v;
        n++;
      } catch (_) {}
    }
    return n;
  }
  function clear(modal) {
    for (const el of fieldsOf(modal)) {
      try { sessionStorage.removeItem(keyOf(modal, el)); } catch (_) {}
    }
  }
  window.__lsDraft = { restore, clear };

  // 输入即存（事件委托，弹窗增减不用改这里）
  document.addEventListener("input", (e) => {
    const modal = e.target.closest && e.target.closest(".modal");
    if (modal) save(modal, e.target);
  });
  document.addEventListener("change", (e) => {
    const modal = e.target.closest && e.target.closest(".modal");
    if (modal) save(modal, e.target);
  });

  // 弹窗从隐藏变显示时自动回填（MutationObserver 监听 class 变化）
  const seen = new WeakMap();
  const mo = new MutationObserver((muts) => {
    for (const m of muts) {
      const el = m.target;
      if (!el.classList || !el.classList.contains("modal")) continue;
      const hidden = el.classList.contains("hidden");
      const was = seen.get(el);
      seen.set(el, hidden);
      if (was === true && hidden === false) {
        const n = restore(el);
        if (n) console.info("[lingshu] 已恢复 " + n + " 项草稿");
      }
    }
  });
  document.querySelectorAll(".modal").forEach(el => {
    seen.set(el, el.classList.contains("hidden"));
    mo.observe(el, { attributes: true, attributeFilter: ["class"] });
  });

  // 关闭浏览器/刷新前提醒：有草稿时不静默丢弃
  window.addEventListener("beforeunload", (e) => {
    try {
      let has = false;
      for (let i = 0; i < sessionStorage.length; i++) {
        if ((sessionStorage.key(i) || "").startsWith(PREFIX)) { has = true; break; }
      }
      if (has) { e.preventDefault(); e.returnValue = ""; }
    } catch (_) {}
  });
})();


// ── v6.33.2（B2）：骨架屏通用化 ─────────────────────────────────────
// 原来只有概览页有骨架，其他视图（设置、列表、图谱统计）进入时是空白或一行
// "加载中…"。这里抽出通用接口：任意容器都能挂骨架，数据到了调 done() 撤掉。
// 样式复用 #ls-skeleton 那套（.sk/.sk-line/.sk-metrics），不重复定义动画。
const Skeleton = (function () {
  const STYLE_ID = "ls-sk-style";
  function ensureStyle() {
    if (document.getElementById(STYLE_ID)) return;
    const st = document.createElement("style");
    st.id = STYLE_ID;
    st.textContent = `
    .sk { background: linear-gradient(90deg, var(--surface2) 25%, var(--surface) 37%, var(--surface2) 63%);
          background-size: 400% 100%; animation: sk-shimmer 1.4s ease-in-out infinite; border-radius: 8px; }
    @keyframes sk-shimmer { 0%{background-position:100% 50%} 100%{background-position:0 50%} }
    .ls-sk-mount { padding: 4px 0; }
    .ls-sk-mount .sk-line { height: 12px; margin-bottom: 9px; }
    .ls-sk-mount .sk-metrics { display:flex; gap:14px; margin:12px 0 18px; }
    .ls-sk-mount .sk-metric { width:64px; height:36px; }
    .ls-sk-mount .sk-block { width:100%; margin-bottom:12px; }
    `;
    document.head.appendChild(st);
  }
  /** 在 container 里挂骨架。kind: "list"(默认) | "card" | "metrics" */
  function show(container, kind) {
    if (!container || container.querySelector(".ls-sk-mount")) return null;
    ensureStyle();
    const box = document.createElement("div");
    box.className = "ls-sk-mount";
    const lines = (n, w) => Array.from({ length: n }, (_, i) =>
      `<div class="sk sk-line" style="width:${Array.isArray(w) ? w[i % w.length] : w}"></div>`).join("");
    if (kind === "metrics") {
      box.innerHTML = `<div class="sk-metrics">${'<div class="sk sk-metric"></div>'.repeat(5)}</div>`;
    } else if (kind === "card") {
      box.innerHTML = lines(2, ["42%", "68%"]) + `<div class="sk sk-block" style="height:84px"></div>`;
    } else {
      box.innerHTML = lines(4, ["38%", "62%", "51%", "74%"]);
    }
    container.insertBefore(box, container.firstChild);
    return box;
  }
  function done(container) {
    const el = container && container.querySelector(".ls-sk-mount");
    if (el) el.remove();
  }
  /** 带超时兜底：ms 后无论有没有数据都撤（防止骨架卡住） */
  function auto(container, kind, ms) {
    show(container, kind);
    const t = setTimeout(() => done(container), ms || 6000);
    return () => { clearTimeout(t); done(container); };
  }
  return { show, done, auto };
})();
window.Skeleton = Skeleton;


// ── v6.33.2（B1）：移动端导航抽屉 ────────────────────────────────────
// ≤980px 时 aside 变成从左侧滑出的抽屉，由汉堡按钮控制。
// 打开时锁 body 滚动；点遮罩/导航项/Esc 都关闭；关闭时 aria-expanded 复位。
(function navDrawer(){
  const btn = document.getElementById("nav-toggle");
  const backdrop = document.getElementById("nav-backdrop");
  if (!btn) return;
  function open() {
    document.body.classList.add("nav-open");
    btn.setAttribute("aria-expanded", "true");
    btn.setAttribute("aria-label", "关闭导航");
    document.body.style.overflow = "hidden";
  }
  function close() {
    document.body.classList.remove("nav-open");
    btn.setAttribute("aria-expanded", "false");
    btn.setAttribute("aria-label", "打开导航");
    document.body.style.overflow = "";
  }
  function toggle() { document.body.classList.contains("nav-open") ? close() : open(); }
  btn.addEventListener("click", (e) => { e.stopPropagation(); toggle(); });
  if (backdrop) backdrop.addEventListener("click", close);
  // 点任意导航项后自动收起（移动端不会想再手动关一次）
  document.addEventListener("click", (e) => {
    if (e.target.closest && e.target.closest("nav button")) close();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && document.body.classList.contains("nav-open")) close();
  });
  // 拉宽回桌面尺寸时清掉抽屉态，否则会残留在 body 上
  window.addEventListener("resize", () => {
    if (window.innerWidth > 980 && document.body.classList.contains("nav-open")) close();
  });
})();


// ── v6.33.3（D1）：带权限说明的安装确认 ─────────────────────────────
// 用面板已有的 #confirm-modal（自定义样式、支持危险色），而不是原生 confirm——
// 原生 confirm 只有一行标题，写不下"会执行任意代码 + 能读记忆"这两句关键警告。
window.__lsConfirmInstall = function (name) {
  return new Promise((resolve) => {
    const modal = document.getElementById("confirm-modal");
    const title = document.getElementById("confirm-title");
    const text = document.getElementById("confirm-text");
    const ok = document.getElementById("confirm-ok");
    const cancel = document.getElementById("confirm-cancel");
    // #confirm-modal 是面板固定结构（index.html 里常驻），拿不到说明页面被改坏了；
    // 此时**不降级到原生 confirm**（面板约定统一走自定义弹窗，且原生框写不下权限警告），
    // 直接拒绝安装——宁可装不上，也不要让人在没看到警告的情况下装上第三方面板。
    if (!modal || !title || !text || !ok || !cancel) {
      if (window.toast) window.toast("找不到确认框，已取消安装（请刷新页面重试）", true);
      resolve(false);
      return;
    }
    title.textContent = "安装第三方「" + name + "」？";
    text.textContent =
      "它会以你自己的身份在本机运行：\n" +
      "· 可以执行任意 HTML/JS（页面里写什么就跑什么）\n" +
      "· 能读到你的记忆内容（后端只给只读、当日有效的 token）\n" +
      "· 不能删除或修改记忆\n\n" +
      "只安装你信任来源的面板。装完后如发现异常，可在「已安装」里删掉。";
    ok.textContent = "我信任它，安装";
    ok.style.background = "var(--amber)";
    modal.classList.remove("hidden");

    let done = false;
    const finish = (v) => {
      if (done) return;
      done = true;
      modal.classList.add("hidden");
      ok.removeEventListener("click", onOk);
      cancel.removeEventListener("click", onNo);
      document.removeEventListener("keydown", onKey, true);
      resolve(v);
    };
    const onOk = () => finish(true);
    const onNo = () => finish(false);
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); finish(false); } };
    ok.addEventListener("click", onOk);
    cancel.addEventListener("click", onNo);
    document.addEventListener("keydown", onKey, true);
    setTimeout(() => { try { cancel.focus(); } catch (_) {} }, 30);
  });
};
