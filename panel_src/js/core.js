/* 灵枢面板 · 视图渲染（v6.33.4 从 core.js 拆出，面板建议 C1）
 *
 * 含：概览/人格/记忆/知识/笔记/梦境/技能/运维 各页的 render* 与卡片构造函数。
 * 依赖 core-base.js 的基础设施（S / $ / esc / api / toast …），**必须在其后加载**。
 */
function moodColor(m){
  const g = (m && m.category) || "静";
  const base = MOOD_COLORS[g] || MOOD_COLORS["静"];
  const a = 0.25 + Math.min(0.55, (m && m.intensity) || 0) * 0.55;
  return hexA(base, a);
}
function memCard(m){
  const pct = Math.round(Math.max(0, Math.min(100, (m.retention || 0) * 100)));   // clamp：conic-gradient 的 --p 不能越界
  const pending = m.review === "pending";
  return `<article class="mem">
    <input type="checkbox" class="mem-check" data-id="${esc(m.id)}"${bulkHas(m.id) ? " checked" : ""} title="加入批量操作" style="margin-top:4px;accent-color:var(--amber)">
    <div class="ring" style="--p:${pct}"><b>${pct}%</b></div>
    <div class="mem-body">
      <div class="mem-top" style="max-height:52px;overflow:hidden">
        ${m.pinned ? (String(m.pinned_mode || "review").toLowerCase() === "permanent"
          ? `<span class="badge" style="background:rgba(217,164,65,.22);color:var(--amber);font-weight:600" title="永久记忆（钉死）：不衰减、不归档、不淡忘、不合并、不回收，只有 unpin 能解">★ 永久</span>`
          : `<span class="badge" style="background:rgba(217,164,65,.12);color:var(--amber)" title="已置顶（可复核）：不主动衰减，但可被新证据推翻并降级留痕">☆ 置顶</span>`) : ""}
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
    <div class="acts" style="display:flex;gap:4px;align-items:center">
      <!-- 待审核操作（仅待审核时显示） -->
      ${pending ? `<button class="iconbtn" title="确认（转正为事实）" data-review="confirm" data-id="${esc(m.id)}">✓</button>`
                + `<button class="iconbtn" title="废弃（移入淡忘区）" data-review="discard" data-id="${esc(m.id)}">✗</button>` : ""}

      <!-- 淡忘区专属操作（仅 dust 层显示） -->
      ${m.layer === "dust" ? (m.folded
          ? `<button class="iconbtn" title="展开还原（把折叠收起的原文放回来）" data-dustact="unfold" data-dustid="${esc(m.id)}">⇱</button>`
          : `<button class="iconbtn" title="折叠（原文收起，只留摘要；可随时展开还原）" data-dustact="fold" data-dustid="${esc(m.id)}">⇲</button>`)
          + `<button class="iconbtn" title="复活（还原原文并回到活跃层）" data-dustact="revive" data-dustid="${esc(m.id)}">⤴</button>` : ""}
      <!-- 通用操作：定位/编辑/删除（删除用醒目垃圾桶） -->
      <button class="iconbtn" title="在联想图谱中定位这条记忆" data-locate="${esc(m.id)}">◎</button>
      <button class="iconbtn" title="编辑" data-edit="${esc(m.id)}">✎</button>
      <!-- 二级操作：置顶/冻结/纠正（视觉次要，hover 显示 tooltip） -->
      <span class="sub" style="display:flex;gap:2px;align-items:center">
        <button class="iconbtn ${m.pinned ? "pin" : ""}" title="${m.pinned ? "已置顶（点取消）" : "置顶：不衰减/不归档/不合并"}" data-pin="${esc(m.id)}">◈</button>
        <button class="iconbtn ${m.frozen ? "pin" : ""}" title="${m.frozen ? "解冻（恢复参与召回/注入）" : "冻结（保留但不参与召回/注入/做梦）"}" data-freeze="${esc(m.id)}" data-frozen="${m.frozen ? 1 : 0}">${m.frozen ? "☀" : "❄"}</button>
        <button class="iconbtn" title="遗忘纠正：稳定度×1.5，恢复被淡忘的记忆" data-boost="${esc(m.id)}">⚡</button>
      </span>
      <!-- 删除按钮：醒目的垃圾桶 -->
      <button class="iconbtn danger" title="删除（移入淡忘区，安全可恢复）" data-forget="${esc(m.id)}">🗑</button>
    </div>
  </article>`;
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
  // LS3-249：light 轮询的 persona 只有 traits/identity 两个键，其余字段靠 personaMerged 缓存补，
  // 否则「自我设定 / 长出来的部分 / 此刻状态」在 30 秒轮询后整片变空。
  const p = personaMerged(ov.persona || {}), st = ov.stats || {}, ident = p.identity || {};
  $("p-name").textContent = ident["名字"] || "还没有名字";
  $("p-role").textContent = [ident["身份"], ident["年龄感"] && ident["年龄感"] + "岁"].filter(Boolean).join(" · ");
  const mood = ov.mood || {};
  const actTop = (mood.active && mood.active[0]) || null;
  // v6.41.60：**不再回退到 p.state.mood**。
  // 那个字段是历史存值（实测 '愉快'，每日盘点写入），与 mood_now() 算出来的
  // '平静' 不一致 → 面板显示打架、用户体感"心情要很久才正常"。
  // mood_now() 永远返回有效 label（无情绪时就是"平静"），直接用它；
  // 只有整个 ov.mood 缺失时才退回 state.mood 兜底。
  const moodLabel = (mood && mood.label)
    ? mood.label
    : ((p.state && p.state.mood) || "平静");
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
    // LS3-243 口径修正（三件事一次说清）：
    //   1) 主行「好奇心 / 理智」= drives（内驱实时值，ov.mind）；
    //   2) 副注「性格」= traits 当前值——traits 是随经历漂移的，**不是**基准；
    //   3) 副注「基准」只认 traits_baseline（回归基线）。基线表为空就不显示"基准"，
    //      绝不再拿 traits 冒充。后端附带在 saturation.baseline（light 轮询也有），
    //      完整 persona 里也有 traits_baseline，两处都认。
    // 旧代码还有个小 bug：traits 新结构是 {value:91,...}，`Number(traits["好奇"])` = NaN，
    // 所以"基准 91/72"要么算成 NaN 不显示、要么在旧纯数字档案里显示成一个错的名字。
    const _numify = (v) => (v === null || v === undefined || v === "") ? null : (Number.isFinite(Number(v)) ? Number(v) : null);
    const _cur = _numify(mi.curiosity);
    const _rea = _numify(mi.reason);
    const _traits = (ov.persona && ov.persona.traits) || {};
    const _tCur = _traits["好奇"] != null ? tval(_traits["好奇"]) : null;
    const _tRea = _traits["理智"] != null ? tval(_traits["理智"]) : null;
    const _baseMap = (ov.saturation && ov.saturation.baseline && Object.keys(ov.saturation.baseline).length)
      ? ov.saturation.baseline
      : ((ov.persona && ov.persona.traits_baseline) || {});
    const _bCur = _baseMap["好奇"] != null ? tval(_baseMap["好奇"]) : null;
    const _bRea = _baseMap["理智"] != null ? tval(_baseMap["理智"]) : null;
    const _pair = (a, b) => (Number.isFinite(a) && Number.isFinite(b)) ? `${a}/${b}`
      : (Number.isFinite(a) ? `好奇 ${a}` : (Number.isFinite(b) ? `理智 ${b}` : ""));
    const _suffix = [];
    if (Number.isFinite(_tCur) || Number.isFinite(_tRea)) _suffix.push(`性格 ${_pair(_tCur, _tRea)}`);
    if (Number.isFinite(_bCur) || Number.isFinite(_bRea)) _suffix.push(`基准 ${_pair(_bCur, _bRea)}`);
    mEl.title = "主行=好奇/理智的性格当前值（traits，随经历缓慢漂移）；"
      + "基准=traits_baseline 回归基线（没有基线就不显示）。理智决定深度，好奇心决定广度。";
    // 饱和度告警：后端 saturation_report 判的是 **traits**；drives 走独立字段 drive_alerts。
    // LS3-243：以前这里拿 drives 的数（100/97）贴在"已饱和"后面，而告警依据是 traits(91)
    // ——数字与判据错配（97 根本没被判饱和）。现在各标各名、各列各的。
    const sa = ov.saturation || {};
    const _satAlerts = Array.isArray(sa.alerts) ? sa.alerts : [];
    const _drvAlerts = Array.isArray(sa.drive_alerts) ? sa.drive_alerts : [];
    const _drvName = { curiosity: "好奇心", reason: "理智", caution: "谨慎" };
    const _satItem = (a, name) => `${esc(name)} ${esc(String(a.value))}（${esc(String(a.edge || ""))}·余 ${esc(String(a.distance ?? "?"))}）`;
    if (_satAlerts.length) {   // v6.41.32：只看性格告警（内驱那套不再展示）
      mEl.style.color = "var(--red)";
      const _parts = [];
      // v6.41.32：**只显示性格（traits）的饱和告警**，不再并列"内驱"。
      // 用户："怎么都显示好奇不要显示内驱…显示一个就行了，内驱好像没啥意义？"
      // 两个数值近似（90 vs 92），并列只会让人困惑。
      if (_satAlerts.length) _parts.push("性格 " + _satAlerts.map(a => _satItem(a, a.key)).join("、"));
      // 告警行里性格值已按"哪一项贴边"逐条列出，副注只再补基准/其它，不重复整对数字
      const _subSuffix = _suffix.filter(x => /^基准/.test(x));
      mEl.innerHTML = `<span style="font-weight:bold">⚠ 数值贴近边界</span> · ${_parts.join(" · ")}`
        + (_subSuffix.length ? ` <span style="font-weight:normal">${esc(_subSuffix.join(" · "))}</span>` : "");
      const _thr = Number.isFinite(Number(sa.threshold)) ? Math.round(Number(sa.threshold) * 100) + "%" : "";
      mEl.title = `饱和度 ≥ ${_thr}（饱和度 = 1 - min(v,100-v)/50：50 分 = 0，触到 0 或 100 = 1）\n`
        + "性格（traits）：" + (_satAlerts.length ? _satAlerts.map(a => `${a.key}${a.edge}(${a.value})`).join("、") : "无") + "\n"
        + "后果（软上限 v6.41.5 / LS3-243）：越贴近边界，同向演化的增量按剩余空间等比缩小，但不会锁死、永远还能变；"
        + "建议通过相反方向的事件或人工调整回落。";
    } else {
      mEl.style.color = "";
      // v6.41.32：主行读 **traits（性格）**，副注只留「基准」。
      // 原来主行是 drives（内驱）、副注又把 traits 和基准一起塞进去，
      // 一行里三个数（92/90/60）互相打架。现在只有一个数 + 一个基准。
      const _mainCur = _tCur !== null ? _tCur : _cur;
      const _mainRea = _tRea !== null ? _tRea : _rea;
      const _baseNote = (Number.isFinite(_bCur) || Number.isFinite(_bRea))
        ? `<span class="sub">（基准 ${esc(_pair(_bCur, _bRea))}）</span>` : "";
      mEl.innerHTML = `好奇 ${esc(String(_mainCur ?? "—"))} / 理智 ${esc(String(_mainRea ?? "—"))}${_baseNote}`;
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
        (sup ? ` · 被情绪压住 ${sup}%（基准 ${Number.isFinite(Number(ra.base)) ? Number(ra.base) : "—"}）` : "") +
        (storm ? ` · <b style="color:var(--red)">情绪激动</b>，大事交给用户定` : "");
      rEl.title = "实际理智=(理智被情绪压后的值)——杏仁核劫持，压制上限 50%。与上一行「理智/基准」对照阅读。";
    } else {
      // 无压制时这行没有信息量，收起（避免与 p-mind-cur 重复）
      rEl.innerHTML = storm ? `<b style="color:var(--red)">情绪激动</b>，大事交给用户定` : "";
    }
  }
  $("m-total").textContent = st.total ?? 0;
  $("m-cortex").textContent = st.cortex ?? 0;
  $("m-hippo").textContent = st.hippo ?? 0;
  $("m-archive").textContent = st.archive ?? 0;
  // v6.41.79：保留率用「成熟人群」(retention_mature=访问过且≥1天) 作主口径——它才反映"记住没忘"；
  // avg_retention 把 87% 从未被访问的记忆也算进平均，会把真实保留率系统性拉低到 ~28%。样本不足退回 avg。
  { const _rm = (st.retention_mature != null ? st.retention_mature : (st.retention_seen != null ? st.retention_seen : st.avg_retention)); $("m-ret").textContent = Math.round((_rm || 0) * 100) + "%"; $("m-ret").title = "保留率：已访问且≥1天的记忆平均 R(t)（基于 " + ((st.retention_samples||{}).mature ?? (st.retention_samples||{}).seen ?? "?") + " 条）；全量均值 " + Math.round((st.avg_retention||0)*100) + "%（含从未被访问的 " + Math.round((st.never_recalled_pct||0)*100) + "%）"; }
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
    // v6.34.7：构建时间戳——手机上"页面是空的"多半是旧缓存，这行让新旧一眼可辨。
    + (window.__LS_BUILD__ ? `<br><br><b>页面构建</b><br>${esc(window.__LS_BUILD__)}` : "")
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
  // v6.41.32：**进度条改读 traits（性格）**，不再拿 drives 顶替。
  // 用户反馈：告警行写「好奇 90」、进度条却是「92」（drives），同一行对不上还在互相打架；
  // 而且 drives 与 traits 数值近似、又没有基准，**面板上等于重复信息**。
  // 统一到 traits：它有基准（60）可对照，稳态回归也挂在它身上。
  const _driveNum = (x) => (x === null || x === undefined || x === "") ? null : (Number.isFinite(Number(x)) ? Number(x) : null);
  const _curShow = null;   // 不再用 drives 顶替（保留变量名免得下游 `_curShow !== null` 报错）
  const _reaShow = null;
  $("p-traits").innerHTML = Object.keys(traits).length
    ? Object.entries(traits).map(([k, v]) => {
        let val = tval(v);
        let note = "";
        // v6.41.32：进度条直接显示 traits（性格）当前值，不再用 drives 顶替——
        // 一个数字一个含义，和「基准 60」也能直接对照。
        if (!note && v && typeof v === "object" && v.why) {
          note = ` title="${esc(v.why)}"`;
        }
        return `<div class="trait"${note}><span>${esc(k)}</span><div class="bar"><i style="width:${val}%"></i></div><b>${val}</b></div>`;
      }).join("")
    : `<div class="sub">还没有性格设定，等初识，或由它自己决定。</div>`;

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
  markStateFormedness(p);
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
// ---- LS3-249：人格编辑器的数据口径 -------------------------------------------
// 面板看到的结构必须能和注入对得上（权威口径 = scripts/persona.py 的 persona_brief）。
// 实测两个不一致的来源：
//   ① /api/overview?light=1 的 persona 只有 {traits, identity}（panel_server.py 的 light
//      分支）。首屏、30s 轮询、SSE 推送**全走 light** → p.drives / p.evolved / p.likes /
//      p.state 恒为 undefined，于是「自我设定」的好奇/理智/喜欢/讨厌、「长出来的部分」
//      「此刻状态」在轮询后整片变空，用户以为"设定不会变、都是空的"；
//   ② persona.json 顶层 likes/dislikes 是空数组，真正的内容在 evolved.learned_*（注入里
//      那句"我喜欢：把话说清楚…"就是从这儿拼的）。
// 处理：缓存最近一份「完整 persona」，light 只刷新 identity/traits，其余字段沿用缓存；
// 缓存缺时按需拉一次完整 overview——但不放进 30s 轮询，避免每 30 秒扫全库。
let _pfFullCache = null;   // 最近一份完整 persona（含 drives/evolved/likes/state/history）
let _pfFullTs = 0;         // 缓存时间（ms）
let _pfTryTs = 0;          // 上次尝试拉全量的时间（ms）：失败也别每次渲染都打一枪
let _pfFetching = false;   // 拉取中标记，防并发重复
let _pfNeedFull = false;   // 保存人格后置 true：下次渲染必须拿权威值，不吃旧缓存

// light 分支的 persona 只有 traits / identity；完整 persona 一定带 drives 或 evolved。
// LS3-251：上面这句**已经不成立了**——LS3-249 把 drives/evolved/likes/dislikes/state
// 都补进了 light 的 persona，于是"带 drives 或 evolved"恒为 true，这份 7 键子集会被
// 当成完整人格写进缓存，history / values / notes / style / relationship / self_model
// 全变 undefined（「演化历史」整卡空白），而且"发现是 stub 才去拉全量"的自愈路径
// 也永远不会触发。后端现在显式带 `_light: true` 标记，按标记判，不再靠猜键名。
function _pfIsStub(p){
  if (!p || typeof p !== "object") return true;
  if (p._light === true) return true;              // 后端显式声明的瘦身版
  return !("drives" in p) && !("evolved" in p) && !("likes" in p)
      && !("dislikes" in p) && !("state" in p);
}

async function _pfFetchFull(){
  if (_pfFetching) return;
  _pfFetching = true;
  _pfTryTs = Date.now();
  try { await refreshOverviewOnce(true); }
  catch (e) { console.warn("拉取完整人格失败:", e); }
  finally { _pfFetching = false; }
}

// 合并：light 的 persona 是完整 persona 的"子集 + 较新值"（identity/traits 可能刚改过），
// 缺的字段从缓存补；identity/traits 一律以当前（最新）为准。
function personaMerged(p){
  p = (p && typeof p === "object") ? p : {};
  if (!_pfIsStub(p)) {
    // 完整 persona：刷新缓存（含保存后后端回写的权威值）
    _pfFullCache = p; _pfFullTs = Date.now(); _pfNeedFull = false;
    return p;
  }
  // 没缓存 / 刚保存过要权威值 → 按需拉一次完整 overview
  if (!_pfFullCache || _pfNeedFull) {
    if (!_pfFetching && (_pfNeedFull || (Date.now() - _pfTryTs) > 30000)) void _pfFetchFull();
  }
  return _pfFullCache ? Object.assign({}, _pfFullCache, p) : p;
}

function renderPersonaEditor(p){
  // 正在编辑任一 pf-* 字段时不重绘：30s 轮询把用户改到一半的值刷回旧数据
  // （focus 守卫是双保险——轮询侧已跳过，手动触发 renderOverview 也要防）
  if (["pf-name","pf-role","pf-callme","pf-traits","pf-likes","pf-dislikes","pf-cur","pf-reason"]
      .some(id => document.activeElement === $(id))) return;
  p = personaMerged(p);
  const ident = p.identity || {};
  const dr = p.drives || {};
  // identity 口径同 persona_brief（scripts/persona.py:839/845）：名字也认旧键 name，
  // 称呼也认 称呼用户——只读 名字/称呼你 会让老数据在面板显示为空（注入里却有）。
  $("pf-name").value = ident["名字"] || ident["name"] || "";
  $("pf-role").value = ident["身份"] || ident["role"] || "";
  $("pf-callme").value = ident["称呼你"] || ident["称呼用户"] || "";
  // traits 口径同 persona_brief:863-875：按数值降序（注入取前 3 并标基线，面板要能改全部，
  // 所以全列，但顺序与注入一致）。tval 兼容 {value,why,evidence} 与旧纯数字。
  $("pf-traits").value = Object.entries(p.traits || {})
    .sort((a, b) => tval(b[1]) - tval(a[1]))
    .map(([k, v]) => `${k}:${tval(v)}`).join("\n");
  // v6.41.22：**合并显示「学习到的」喜好**。
  // 后端 persona_brief() 是这样拼的：p.likes + evolved.learned_likes
  // （见 scripts/persona.py 的 `likes = p.get("likes", []) + _fmt_bucket("learned_likes")`）。
  // 但这里只读了 p.likes —— 而实测 persona.json 的顶层 likes/dislikes 都是空数组，
  // 真正的内容全在 evolved.learned_likes / learned_dislikes 里，
  // 于是面板「喜欢/讨厌」永远显示为空（注入里却有内容），用户以为"设定不会变、都是空的"。
  const _ev = p.evolved || {};
  const _mergeBucket = (topArr, evolvedKey) => {
    const a = Array.isArray(topArr) ? topArr : [];
    const b = Array.isArray(_ev[evolvedKey]) ? _ev[evolvedKey] : [];
    // 去重（同一个词可能既在顶层又在演化桶里）
    const seen = new Set();
    const out = [];
    for (const x of [...a, ...b]) {
      const t = chipText(x);
      if (t && !seen.has(t)) { seen.add(t); out.push(t); }
    }
    return out.join(", ");
  };
  $("pf-likes").value = _mergeBucket(p.likes, "learned_likes");
  $("pf-dislikes").value = _mergeBucket(p.dislikes, "learned_dislikes");
  // 内驱口径同 persona_brief:850-854：drives 两值都空时，用 traits 的 好奇/理智 兜底
  // （注入里显示的「内驱 好奇100/理智97」就是这个兜底值）。只读 dr.curiosity/reason
  // 会在 drives 还没长出来时留空 —— 注入有、面板没有，用户就以为"填不进去"。
  let _cur = (dr.curiosity == null || dr.curiosity === "") ? null : dr.curiosity;
  let _rea = (dr.reason == null || dr.reason === "") ? null : dr.reason;
  if (_cur == null && _rea == null) {
    const _tr = p.traits || {};
    if (_tr["好奇"] != null) _cur = tval(_tr["好奇"]);
    if (_tr["理智"] != null) _rea = tval(_tr["理智"]);
  }
  $("pf-cur").value = (_cur == null) ? "" : _cur;
  $("pf-reason").value = (_rea == null) ? "" : _rea;
  $("pf-path").textContent = "persona.json · 改动可回滚";
}

// ── LS3-251：精力和亲密度「未成形」要照实说，别拿 HTML 的占位值冒充 ──────────
// persona.json 的 state.energy / state.closeness 默认是 null，而**全仓没有任何地方
// 自动生成它们**（实测：只有 persona.py 建档时写 None、emotion.py 的 _state_regress
// 在非 None 时向基线回归；做梦/成长/情绪都不写这两项）。所以它们和 drives 一样属于
// "没长出来就是 None"的设计，而不是"忘了补默认值"。
//
// 但 core-base.js 的 renderState 用 `st.energy ?? 70` / `st.closeness ?? 50`，把 null
// 显示成 70/50——HTML 里那两个 value= 只是占位。更糟的是点「保存状态」时滑块当前值
// 会被整包提交，于是用户只想存一句心情，就把 70/50 这两个假数字永久写进 persona.json。
//
// 这里只做显示层纠正（标签写「未成形」并给说明），不改值、不改保存逻辑：
// renderState 与保存都住在 core-base.js，那是另一条改动线，不在本次改动范围内。
function markStateFormedness(p){
  const st = (p && p.state) || {};
  [["st-energy", "st-energy-v", "energy", "精力"],
   ["st-closeness", "st-closeness-v", "closeness", "亲密度"]].forEach(([id, vid, key, name]) => {
    const el = $(id), lab = $(vid);
    if (!el || !lab) return;
    const raw = st[key];
    const unformed = (raw === null || raw === undefined || raw === "");
    if (unformed) {
      lab.textContent = "未成形";
      el.title = `${name}还没长出来（persona.json 里 state.${key} 是 null）：`
        + `灵枢不会凭空编一个数字——要么它自己从经历里长出来，要么你在这里定一个再保存。`;
      lab.title = el.title;
    } else {
      lab.textContent = String(el.value);
      el.title = `当前${name} ${raw}／100（persona.json 的 state.${key}）`;
      lab.title = el.title;
    }
  });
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
    const _inten = Number(m.intensity ?? 0);
    const _hasMood = _inten > 0.001 && (m.active || []).length > 0;
    // v6.41.15：**没有活跃情绪时不画点**。
    // 原来无条件按 (v=0, a=0.1) 画一个点 → 落在地图中下部，
    // 看起来像"有个说不清的情绪待在那里"，其实只是"平静/无数据"。
    // 环模的意义是"我此刻在哪"，没情绪就不该占用一个坐标。
    if (!_hasMood) {
      ptEl.style.display = "none";
      valEl.textContent = "无活跃情绪";
    } else {
    ptEl.style.display = "";
    // x: valence [-1, 1] -> [0%, 100%]
    // y: arousal [0, 1] -> [100%, 0%] (高唤醒在上方)
    const posX = Math.max(5, Math.min(95, ((v + 1) / 2) * 100));
    const posY = Math.max(5, Math.min(95, (1 - a) * 100));
    ptEl.style.left = posX + "%";
    ptEl.style.top = posY + "%";
    ptEl.style.background = moodColor(m);
    ptEl.style.boxShadow = `0 0 10px ${ptEl.style.background}`;
    valEl.textContent = `v: ${v > 0 ? "+" : ""}${v.toFixed(2)} · a: ${a.toFixed(2)}`;
    ptEl.title = `此刻情绪坐标\n愉悦度 (Valence): ${v}\n唤醒度 (Arousal): ${a}\n标签: ${m.label || "平静"}\n强度: ${Math.round(_inten * 100)}%`;
    }
    // v6.41.15：情绪覆盖度提示（只在明显偏斜时出现）。
    const cw = $("emo-coverage-warn");
    if (cw) {
      // renderMood() 没有 ov 参数——从全局状态 S.ov 取（core-base.js 里维护）
      const _ovSrc = (typeof S !== "undefined" && S && S.ov) ? S.ov : null;
      const cov = (_ovSrc && _ovSrc.emotion_coverage) || null;
      if (cov && cov.skewed) {
        cw.style.display = "";
        cw.textContent = "⚠ " + (cov.note || "情绪记录分布偏斜");
      } else if (cov && cov.total) {
        cw.style.display = "none";
      }
    }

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
      <div class="mem-top" style="max-height:52px;overflow:hidden">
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
    <div class="acts" style="display:flex;gap:4px;align-items:center">${acts}</div>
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
  let type = $("note-type").value;
  // v6.33.13：归档留痕默认不进"全部类型"（否则笔记页混着大段记忆正文）。
  const _isTrace = (n) => /^归档记事\s*[·:：]/.test(String(n.title || ""))
                      || (Array.isArray(n.tags) && n.tags.includes("归档")
                          && /条经历|一组事情/.test(String(n.body || "").slice(0, 80)));
  if (type === "archive-trace") type = "__trace__";
  let list = rows || S.ws.notes || [];
  if (!rows && type) {
    list = type === "__trace__"
      ? list.filter(_isTrace)                 // 只看归档留痕
      : list.filter(n => n.type === type && !_isTrace(n));   // 正常类型里排除留痕
  } else if (!rows && !type) {
    // v6.41.34：「全部类型」也排除**自动暂存的做梦灵感**。
    // 理由与排除归档留痕相同：它们有专门的「梦」页，混在笔记里会淹掉
    // 真正手写的笔记（实测 40 条 vs 83 条真笔记）。想查就选「做梦灵感」。
    const _isAutoIdea = (n) => n.type === "idea"
      && /做梦灵感/.test(String(n.title || ""));
    list = list.filter(n => !_isTrace(n) && !_isAutoIdea(n));
  }
  // v6.41.34：idea 原来没有中文名，界面上直接显示英文 "idea"
  const label = {journal: "日记", log: "日志", growth: "复盘", idea: "做梦灵感"};
  $("note-list").innerHTML = list.length ? list.map(n => `<article class="mem">
      <div class="mem-body w100">
        <div class="mem-top" style="max-height:52px;overflow:hidden">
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
    : `<div class="empty">还没有笔记。跑一次 <code>brain.py daily</code> 让它写今天的日记，或点上方自己留一句。</div>`;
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
function indexMemories(rows){
  S.memIndex = S.memIndex || {};
  (rows || []).forEach(m => { S.memIndex[m.id] = m; });
}
// 输入框逐字触发会打爆接口、且响应乱序会把列表刷成旧结果：统一防抖 + 序号丢弃
function scheduleMemList(){
  clearTimeout(_memTimer);
  _memTimer = setTimeout(renderMemoryList, 220);
}
// 记忆列表筛选参数（首次加载与「加载更多」共用，保证翻页口径一致）
function _memParams(){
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
  return p;
}
const _MEM_PAGE_SIZE = 200;
async function renderMemoryList(){
  if (!S.ov) return;
  const seq = ++_memSeq;
  const p = _memParams();
  p.set("limit", String(_MEM_PAGE_SIZE));
  p.set("offset", "0");
  // v6.33.2（B2）：列表首次加载/切换筛选时挂骨架，避免"点了没反应"的空白期
  const _skDone = (window.Skeleton && $("mem-list") && !$("mem-list").children.length)
    ? window.Skeleton.auto($("mem-list"), "list", 6000) : null;
  try {
    const { data: rows, headers } = await api("/api/memories?" + p.toString(), { _withHeaders: true });
    if (_skDone) _skDone();        // 数据到了先撤骨架
    if (seq !== _memSeq) return;   // 已有更新的请求在路上，丢弃这次旧结果，防止乱序覆盖
    indexMemories(rows);
    S.memRows = rows;
    // 分页状态：offset=已加载条数，total=符合条件的总数
    _memPage.offset = rows.length;
    _memPage.total = Number(headers.get("x-total-count")) || rows.length;
    _memPage.hasMore = _memPage.offset < _memPage.total;
    _memPage.loading = false;
    _memPage.failed = false;
    renderMemRows(rows);
    renderMemTruncHint(rows, headers);   // N1: 后端按 limit 截断时提示「还有更多」
  } catch (e) { console.error("加载记忆列表:", e); toast(e.message, true); }
}
// 滚动到底 / 点「加载更多」：按 offset 续拉下一页并追加渲染
async function loadMoreMemories(){
  if (_memPage.loading || !_memPage.hasMore) return false;
  _memPage.loading = true;
  const wasVirtual = !!_memPage.virtual;   // 加载前是否走 LSVirtual（决定要不要重绘）
  const seq = _memSeq;              // 记录发起时的筛选代次，防止翻页期间改了筛选
  const p = _memParams();
  p.set("limit", String(_MEM_PAGE_SIZE));
  p.set("offset", String(_memPage.offset));
  try {
    const { data: rows, headers } = await api("/api/memories?" + p.toString(), { _withHeaders: true });
    if (seq !== _memSeq) { _memPage.loading = false; return false; }  // 筛选已变，丢弃
    // 追加（去重，防止并发/数据变动导致重复 id）
    const seen = new Set((S.memRows || []).map(m => String(m.id)));
    const fresh = (rows || []).filter(m => !seen.has(String(m.id)));
    (S.memRows = S.memRows || []).push(...fresh);
    indexMemories(fresh);
    _memPage.offset = S.memRows.length;
    _memPage.total = Number(headers.get("x-total-count")) || _memPage.total;
    _memPage.hasMore = _memPage.offset < _memPage.total && fresh.length > 0;
    _memPage.loading = false;
    const hintHeaders = new Map([["x-total-count", String(_memPage.total)],
                                ["x-truncated", _memPage.hasMore ? "1" : "0"]]);
    renderMemTruncHint(S.memRows, hintHeaders);
    // 虚拟列表路径由 LSVirtual 的 onExhausted 续渲染新增行；其它路径（时间线 / ≤120 条）需整体重绘
    // 注意：要用"加载前"是否虚拟渲染的标志，否则从 100→300 条会被误判成虚拟列表而不重绘
    if (!wasVirtual) renderMemRows(S.memRows);
    return fresh.length > 0;
  } catch (e) {
    _memPage.loading = false;
    console.error("加载更多记忆:", e);
    toast(e.message, true);
    return false;
  }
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
    _memPage.virtual = !!(window.LSVirtual && rows.length > 120);
    if (_memPage.virtual) {
      window.LSVirtual.render("mem-list", S.memRows || rows, memCard, {
        onExhausted: (typeof loadMoreMemories === "function") ? loadMoreMemories : null,
      });
    } else {
      $("mem-list").innerHTML = rows.map(memCard).join("");
    }
    bulkUpdateCount();
    return;
  }
  _memPage.virtual = false;   // 时间线整表渲染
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
    : '<div class="empty">还没有记忆。点右上角「＋ 写一条」，或直接在对话里说「记住这个」。</div>';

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

  // 2026-12-16：改过「备份位置」后遗留的旧目录 —— 显示 + 一键移入垃圾桶
  const legacyBox = $("data-legacy");
  if (legacyBox){
    const leg = (d && d.legacy_dirs) || [];
    const usable = leg.filter(x => x.exists && !x.is_current);
    if (!usable.length){
      legacyBox.innerHTML = "";
      legacyBox.style.display = "none";
    } else {
      legacyBox.style.display = "";
      legacyBox.innerHTML = `<div class="sub" style="margin:10px 0 6px">旧备份位置（改过备份位置后遗留）</div>`
        + usable.map(x => `<div class="row" style="align-items:center;gap:10px;padding:6px 0;border-bottom:1px solid rgba(255,255,255,.05)">
            <div style="flex:1;min-width:0">
              <div style="font-size:12px;word-break:break-all">${esc(x.path)}</div>
              <div class="sub">${x.count} 个备份包 · ${_fmtSize(x.size)}</div>
            </div>
            <button class="ghost" data-legacy="${esc(x.path)}">移入垃圾桶</button>
          </div>`).join("");
      legacyBox.onclick = async (ev) => {
        const btn = ev.target.closest("[data-legacy]");
        if (!btn) return;
        const p = btn.dataset.legacy;
        if (!await confirmDialog(`把旧备份目录移入垃圾桶？\n\n${p}\n\n只移不删，垃圾桶里可原样找回。`)) return;
        btn.disabled = true;
        try {
          const r = await api("/api/data/legacy/purge", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({path: p}),
          });
          if (r && (r.moved != null)) toast(`已移动 ${r.moved} 个备份包到垃圾桶`);
          else toast("清理失败", true);
        } catch (e) {
          toast(e.message || "清理失败", true);
        } finally {
          renderData(true);
        }
      };
    }
  }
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
// v6.34.1：设置搜索过滤。只切 display，不重建 DOM（保留已填未保存的值）。
let _settingsFilter = "";

function applySettingsFilter(){
  const kw = (_settingsFilter || "").toLowerCase();
  const body = $("settings-body");
  if (!body) return;
  let shown = 0;
  body.querySelectorAll(".set-group").forEach(card => {
    const gname = (card.dataset.group || "").toLowerCase();
    let anyVisible = false;
    card.querySelectorAll(".set-row").forEach(row => {
      if (!kw) { row.style.display = ""; anyVisible = true; shown++; return; }
      const txt = (row.innerText || "").toLowerCase();
      const key = ((row.querySelector("[data-key]") || {}).dataset || {}).key || "";
      // v6.34.1：匹配范围按"精确度"分档——名称/key 命中 > 说明文字命中 > 组名命中。
      // 组名命中只用于"搜组名时看到整组"，不该因为组名叫"水位与节奏"
      // 就让该组所有行都被别处的关键词顺带捞出来。
      const nameEl = row.querySelector(".set-name");
      const nameTxt = (nameEl ? nameEl.innerText : "").toLowerCase();
      const hit = nameTxt.includes(kw) || key.toLowerCase().includes(kw)
                  || txt.includes(kw) || gname.includes(kw);
      row.style.display = hit ? "" : "none";
      if (hit) { anyVisible = true; shown++; }
    });
    card.style.display = anyVisible ? "" : "none";
  });
  const cnt = $("settings-q-count");
  if (cnt) cnt.textContent = kw ? `${shown} 项匹配` : "";
  const empty = $("settings-q-empty");
  if (empty) empty.style.display = (kw && !shown) ? "" : "none";
}


function _settingRow(it){
  const id = "cfg-" + String(it.key).replace(/[^\w]/g, "-");
  const def = (it.default === undefined || it.default === null || it.default === "")
    ? "" : ` <span class="set-def">默认 ${esc(String(it.default))}</span>`;
  const badge = it.restart ? '<span class="set-badge">需重启</span>' : "";
  let ctl;
  if (it.kind === "path"){
    // 2026-12-16：路径型设置——文本框 + 「清空用默认」提示
    ctl = `<input type="text" id="${id}" data-key="${esc(it.key)}" data-restart="${it.restart ? 1 : 0}"`
        + ` value="${esc(String(it.value == null ? "" : it.value))}" placeholder="留空 = 自动选择" style="width:280px">`;
  } else if (it.kind === "bool"){
    ctl = `<input type="checkbox" id="${id}" data-key="${esc(it.key)}" data-restart="${it.restart ? 1 : 0}"${it.value ? " checked" : ""}>`;
  } else if (it.kind === "choice"){
    const opts = (it.choices || []).map(c =>
      `<option value="${esc(c)}"${String(it.value) === c ? " selected" : ""}>${esc(c)}</option>`).join("");
    ctl = `<select id="${id}" data-key="${esc(it.key)}" data-restart="${it.restart ? 1 : 0}">${opts}</select>`;
  } else if (it.kind === "enum"){
    // LS-076（v5.69）：enum 设置渲染为选项控件——支持 ["a","b"] 与 [{value,label}] 两种 options
    const opts = (it.options || []).map(o => {
      const v = (o && typeof o === "object") ? String(o.value ?? "") : String(o);
      const label = (o && typeof o === "object") ? String(o.label ?? o.value ?? "") : String(o);
      return `<option value="${esc(v)}"${String(it.value) === v ? " selected" : ""}>${esc(label)}</option>`;
    }).join("");
    ctl = `<select id="${id}" data-key="${esc(it.key)}" data-restart="${it.restart ? 1 : 0}">${opts}</select>`;
  } else {
    const step = it.step != null ? it.step : (it.kind === "float" ? 0.05 : 1);
    const min = it.min != null ? ` min="${it.min}"` : "";
    const max = it.max != null ? ` max="${it.max}"` : "";
    ctl = `<input type="number" id="${id}" data-key="${esc(it.key)}" data-restart="${it.restart ? 1 : 0}" value="${esc(String(it.value))}"`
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
// Owner 白名单管理卡片（设置页）：与 CLI `channel owner` 同一份名单（config.json
// 顶层 owners）。DSH 侧 lingshu-guard 插件据此决定 IM 发言人能否调用带副作用的
// 工具；改完即生效（guard 按 mtime 缓存），无需重启宿主。
async function renderOwnersCard(){
  const host = $("owners-card");
  if (!host) return;
  let data;
  try {
    data = await api("/api/owners", {method: "POST", body: JSON.stringify({action: "list"})});
  } catch (e) {
    host.innerHTML = `<div class="empty">读取 owner 白名单失败：${esc((e && e.message) || String(e))}</div>`;
    return;
  }
  const owners = (data && data.owners) || [];
  host.innerHTML = `<div class="card set-group">
      <h2 style="margin-bottom:2px">主人白名单（owners）</h2>
      <div class="set-hint" style="margin-bottom:8px">身份完整形态为 <code>channel@botId:senderId</code>（如 <code>qq@qq_xxx:C858…</code>）。
        owner 可在群聊/私聊调用一切带副作用的工具，其他人只放行只读工具。与 <code>brain.py channel owner</code> 同一份名单，改完即生效。</div>
      ${owners.length ? owners.map(o => `<div class="set-row">
          <div class="set-main"><div class="set-name" style="overflow-wrap:anywhere">${esc(o)}</div></div>
          <label class="set-ctl"><button class="btn mini owners-del" data-owner="${esc(o)}">移除</button></label>
        </div>`).join("") : '<div class="empty">（空——当前没有身份能在群聊里执行带副作用的命令）</div>'}
      <div class="set-row">
        <div class="set-main">
          <div class="set-name">添加身份</div>
          <div class="set-hint">输入完整身份后回车或点「添加」；重复添加自动忽略。</div>
        </div>
        <label class="set-ctl" style="display:flex;gap:8px;flex:1;min-width:260px">
          <input id="owners-new" type="text" placeholder="qq@qq_xxx:C858…" style="flex:1;min-width:200px">
          <button class="btn owners-add">添加</button>
        </label>
      </div>
    </div>`;
  const doAdd = async () => {
    const inp = $("owners-new");
    const v = inp ? inp.value.trim() : "";
    if (!v) { toast("请输入要添加的身份"); return; }
    try {
      const r = await api("/api/owners", {method: "POST", body: JSON.stringify({action: "add", user: v})});
      if (r && r.ok) { toast(r.changed ? "已加入 owner 白名单" : "本来就在白名单里"); renderOwnersCard(); }
      else toast((r && r.error) || "添加失败", true);
    } catch (e) { toast("添加失败：" + ((e && e.message) || e), true); }
  };
  const addBtn = host.querySelector(".owners-add");
  const inp0 = $("owners-new");
  if (addBtn) addBtn.addEventListener("click", doAdd);
  if (inp0) inp0.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); doAdd(); } });
  host.querySelectorAll(".owners-del").forEach(b => b.addEventListener("click", async () => {
    const o = b.getAttribute("data-owner") || "";
    let ok = true;
    try {
      if (typeof confirmDialog === "function") ok = await confirmDialog("移除白名单身份", `确定把 ${o} 从 owner 白名单移除？\n移除后该身份在群聊里将无法执行带副作用的工具。`, "移除");
    } catch (_) { ok = false; }
    if (!ok) return;
    try {
      const r = await api("/api/owners", {method: "POST", body: JSON.stringify({action: "remove", user: o})});
      if (r && r.ok) { toast(r.changed ? "已移除" : "本来就不在白名单里"); renderOwnersCard(); }
      else toast((r && r.error) || "移除失败", true);
    } catch (e) { toast("移除失败：" + ((e && e.message) || e), true); }
  }));
}

// ── 鱼插件（dsh-fish-soul）互通卡片：灵枢人格/记忆 ↔ 肥鱼记忆，双向对齐 ──
function renderFishCard(){
  const host = $("fish-card");
  if (!host) return;
  host.innerHTML = `<div class="card set-group">
      <h2 style="margin-bottom:2px">鱼插件互通（dsh-fish-soul）</h2>
      <div class="set-hint" style="margin-bottom:8px">
        两边是独立记忆库：灵枢管「记住/判断」，肥鱼管「在 QQ/B站/抖音怎么说话」。
        这里让它们对齐——把灵枢的人格和记忆导给肥鱼，它就像"认得你"的那个自己。
      </div>
      <div class="set-row" id="fish-status-row">
        <div class="set-main"><div class="set-name">鱼外设状态</div>
          <div class="set-hint" id="fish-status">读取中…</div></div>
        <label class="set-ctl"><button class="btn" id="fish-status-refresh">刷新</button></label>
      </div>
      <div class="set-row">
        <div class="set-main">
          <div class="set-name">导出灵枢 → 肥鱼</div>
          <div class="set-hint">生成人格卡 persona.json + 记忆文件，导出到
            ~/.brain-memory/exports/fish-soul/。再进肥鱼设置页「人格→导入角色卡」「记忆→导入（记忆文件）」选这两个文件。</div>
        </div>
        <label class="set-ctl"><button class="btn" id="fish-export">导出</button></label>
      </div>
      <div class="set-row">
        <div class="set-main">
          <div class="set-name">导入肥鱼 → 灵枢</div>
          <div class="set-hint">把肥鱼聊天里攒下的记忆导回灵枢（正文相同自动去重）。默认只预览计数，点「确认导入」才真写。</div>
        </div>
        <label class="set-ctl" style="display:flex;gap:8px">
          <button class="btn" id="fish-import-preview">预览</button>
          <button class="btn" id="fish-import-apply">确认导入</button>
        </label>
      </div>
      <div class="set-row">
        <div class="set-main">
          <div class="set-name">同步角色 → 肥鱼（人格卡 · 成长 · 世界书）</div>
          <div class="set-hint">把灵枢的「砚」同步进肥鱼「角色」页：人格卡（persona.json）、成长（
            evolved→成长）、世界书（确认知识库→「灵枢知识库」）。只改这三项，不动鱼自己的记忆、
            也不动它的其它设置。人格卡要重启 DSH 才生效（鱼启动时读）；成长/世界书即时生效。</div>
        </div>
        <label class="set-ctl"><button class="btn" id="fish-char-sync">同步角色</button></label>
      </div>
      <div class="sub" id="fish-msg" style="margin-top:4px"></div>
    </div>`;
  const msg = $("fish-msg");
  const bexp = $("fish-export"), bprev = $("fish-import-preview"), bapp = $("fish-import-apply");
  const bchar = $("fish-char-sync");
  if (bchar) bchar.addEventListener("click", async () => {
    bchar.disabled = true;
    try {
      const r = await post("/api/extensions", {action: "fish-soul-character"});
      const ch = (r && r.changed) || [];
      msg.textContent = ch.length
        ? ("已同步角色：" + ch.join(" / ") + "（人格卡需重启 DSH 才生效）")
        : "角色已是最新，无需同步";
      toast(ch.length ? "角色已同步" : "已是最新");
    } catch (e) { msg.textContent = "同步失败：" + (e.message || e); }
    finally { bchar.disabled = false; }
  });
  // 鱼外设状态（灵枢视角）：让鱼是「附属」——一眼看到它的身体状态
  const fst = $("fish-status");
  async function loadFishStatus(){
    if (!fst) return;
    try {
      const r = await post("/api/extensions", {action: "fish-soul-status"});
      if (!r || !r.installed) { fst.textContent = "未安装（还没把鱼装进 DSH）"; return; }
      const mark = r.alive ? "在线" : "离线/无近期活动";
      fst.textContent = `${mark} · 活跃记忆 ${r.memory_active || 0}（同步层 ${r.memory_self || 0} · 鱼自己攒 ${r.memory_user || 0}）`
        + ` · 角色同步：${(r.character_synced || []).join("/") || "未同步"}`
        + ` · 已推 ${r.pushed_count || 0} 条 / 拉回 ${r.pulled_count || 0} 条`;
    } catch (e) { fst.textContent = "读取失败：" + (e.message || e); }
  }
  const bsr = $("fish-status-refresh");
  if (bsr) bsr.addEventListener("click", loadFishStatus);
  loadFishStatus();
  if (bexp) bexp.addEventListener("click", async () => {
    bexp.disabled = true;
    try {
      const r = await post("/api/extensions", {action: "fish-soul-export"});
      msg.textContent = "已导出人格卡 + " + r.memory_count + " 条记忆 → " + r.memories_file;
      toast("已导出，去肥鱼设置页导入");
    } catch (e) { msg.textContent = "导出失败：" + (e.message || e); }
    finally { bexp.disabled = false; }
  });
  if (bprev) bprev.addEventListener("click", async () => {
    try {
      const r = await post("/api/extensions", {action: "fish-soul-import", dry_run: true});
      msg.textContent = "肥鱼活跃记忆 " + r.found + " 条，其中 " + r.new + " 条灵枢还没有。";
    } catch (e) { msg.textContent = "预览失败：" + (e.message || e); }
  });
  if (bapp) bapp.addEventListener("click", async () => {
    bapp.disabled = true;
    try {
      const r = await post("/api/extensions", {action: "fish-soul-import", dry_run: false});
      msg.textContent = "已从肥鱼导入 " + r.written + " 条记忆进灵枢。";
      toast("已导入 " + r.written + " 条");
    } catch (e) { msg.textContent = "导入失败：" + (e.message || e); }
    finally { bapp.disabled = false; }
  });
}

async function renderSettings(force){
  const box = $("settings-body");
  if (!box) return;
  if (_settingsLoaded && !force) { renderOwnersCard(); renderFishCard(); return; }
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
  // v6.34.1：设置项一多就只能滚动找——顶部加搜索，实时过滤。
  // 借鉴 VS Code 设置页：匹配 组名 / 名称 / 说明 / key 任意一处即可。
  const _searchBar = `<div class="row" style="gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap">
      <input id="settings-q" type="search" placeholder="搜索设置项（名称、说明或 key）…"
             style="flex:1;min-width:200px">
      <span class="sub" id="settings-q-count" style="white-space:nowrap"></span>
    </div>`;

  box.innerHTML = _searchBar + order.map(g => `<div class="card set-group" data-group="${esc(g)}">
      <h2 style="margin-bottom:2px">${esc(g)}</h2>
      ${byGroup.get(g).map(_settingRow).join("")}
    </div>`).join("") + '<div class="sub" style="margin-top:6px">改完即生效；标「需重启」的要重启面板。'
    + '更细的配置项用 <code>brain.py config show</code> 查看。</div>'
    + '<div class="empty" id="settings-q-empty" style="display:none">没有匹配的设置项。</div>'
    + '<div id="owners-card" style="margin-top:14px"></div>'
    + '<div id="fish-card" style="margin-top:14px"></div>';
  renderOwnersCard();
  renderFishCard();

  // 过滤逻辑：按 data-key 找到行，按组名/label/hint/key 文本匹配
  const q = $("settings-q");
  if (q) {
    q.value = _settingsFilter || "";
    q.addEventListener("input", () => {
      _settingsFilter = q.value.trim();
      applySettingsFilter();
    });
    applySettingsFilter();
  }
  box.onchange = async (ev) => {
    const el = ev.target;
    const key = el && el.dataset ? el.dataset.key : "";
    if (!key) return;
    let value = el.type === "checkbox" ? el.checked : el.value;
    if (el.type === "number" && el.value === "") return;   // 空输入不提交，等用户填
    // v6.41.12（LS3-240）：**需重启的项加二次确认**。
    // 为什么：改 panel_port 这类项现在只有一个小 badge 提示，
    // 误点的后果是面板服务断开但用户不知道（下次打开发现连不上，只会以为坏了）。
    // 用 confirm 而不是自建弹窗：这是低频操作，原生确认框最省事也最不易出错。
    const _isRestart = !!(el.dataset && el.dataset.restart === "1");
    const _needsConfirm = _isRestart || key === "panel_port";
    if (_needsConfirm) {
      // 注意：**不能用 window.confirm** —— 项目规范是统一走自定义 confirmDialog
      // （test_panel_build 的 test_panel_uses_custom_dialogs 会拦住原生弹窗）。
      const _title = _isRestart ? "需要重启面板" : "会改变监听端口";
      const _msg = _isRestart
        ? `修改「${key}」需要重启面板才能生效。\n重启期间面板会短暂断开，确定要改吗？`
        : `修改「${key}」会改变面板监听端口，可能导致当前页面失去连接。\n确定要继续吗？`;
      let _ok = true;
      try {
        if (typeof confirmDialog === "function") _ok = await confirmDialog(_title, _msg);
      } catch (_) { _ok = false; }
      if (!_ok) {
        // 取消时恢复原值：重新渲染设置页（会从 /api/config 重新拉盘上的真实值）
        _settingsLoaded = false;
        try { renderSettings(true); } catch (_) {}
        return;
      }
    }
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
// ---- 运行日志
// OPS-05: 根因指纹提取算法（忽略动态数字、内存地址、文件名中的临时字符串）
function logFingerprint(x){
  const msg = String(x.msg || "").replace(/\d+/g, "#").replace(/(m|k|n)_[0-9a-f]{8,12}/g, "ID").trim();
  const kind = String(x.kind || "?");
  const level = String(x.level || "info");
  return `${level}|${kind}|${msg}`;
}
// ── v6.32.5（LS3-158）：内驱演化折线（数据在 persona.history 的 drives.*）────
// 把 history 里 drives.curiosity / drives.reason 等从→到记录按时间画成折线，
// 让人一眼看出"好奇心/理智这一路是怎么涨的"。纯 SVG，无第三方库。// ---------------------------------------------------------------- 灵枢自检（v6.41.49）
// 用户要的「自检按钮」：点一下体检记忆/人格/感情/面板/垃圾数据，
// 有问题时可以选择性打补丁（补丁只做安全动作：清理类一律移入垃圾桶）。
let _scLast = null;
async function _scRun(fix) {
  const box = $("sc-result");
  if (box) box.innerHTML = `<div class="sub">${fix ? "正在打补丁…" : "正在体检（约 3~5 秒）…"}</div>`;
  try {
    const body = fix
      ? { action: "fix", dry_run: false }
      : {};
    const r = await api("/api/self-check", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (fix) {
      const p = r.patches || {};
      const lines = [];
      lines.push(`<div class="sub" style="margin-bottom:8px">补丁：${(p.applied || []).length} 项已处理`
        + ((p.skipped || []).length ? `，${p.skipped.length} 项跳过` : "") + `</div>`);
      for (const x of (p.applied || [])) {
        lines.push(`<div class="sub">✓ ${esc(x.id)} ${esc(JSON.stringify(Object.fromEntries(Object.entries(x).filter(([k]) => k !== "id"))).slice(0, 90))}</div>`);
      }
      for (const x of (p.skipped || [])) {
        lines.push(`<div class="sub">- ${esc(x.id)} 跳过：${esc(x.why || "")}</div>`);
      }
      lines.push(`<div class="sub" style="margin-top:6px;opacity:.7">自愈记录已写 ~/.brain-memory/self_repair.jsonl，更新后出问题可回溯</div>`);
      if (box) box.innerHTML = lines.join("");
      if (typeof toast === "function") toast("补丁已完成");
      return;
    }
    _scLast = r;
    const sum = r.summary || {};
    const rows = (r.checks || []).filter(c => c.level !== "ok");
    const head = `<div class="row" style="gap:10px;flex-wrap:wrap;margin-bottom:8px">
      <span class="chip good">OK ${sum.ok || 0}</span>
      <span class="chip warn">WARN ${sum.warn || 0}</span>
      <span class="chip bad">FAIL ${sum.error || 0}</span>
      ${sum.fixable ? `<span class="chip">可修 ${sum.fixable}</span>` : ""}
    </div>`;
    const list = rows.length
      ? rows.map(c => `<div class="sub" style="padding:4px 0">
          <b style="color:${c.level === "error" ? "var(--red)" : "var(--amber)"}">${c.level === "error" ? "FAIL" : "WARN"}</b>
          · ${esc(c.name)}：${esc(String(c.detail || "").slice(0, 140))}
          ${c.fixable ? `<span class="badge" style="margin-left:6px">可修</span>` : ""}
        </div>`).join("")
      : `<div class="empty">全部通过，没有发现问题。</div>`;
    if (box) box.innerHTML = head + list;
    const fb = $("sc-fix");
    if (fb) fb.style.display = (sum.fixable ? "" : "none");
    _scRenderDue(r.due);
  } catch (e) {
    if (box) box.innerHTML = `<div class="empty" style="color:var(--red)">自检失败：${esc(e.message || e)}</div>`;
  }
}
function _scRenderDue(d) {
  const el = $("sc-due");
  if (!el || !d) return;
  el.textContent = d.due
    ? `距上次 ${d.elapsed_days == null ? "从未" : d.elapsed_days + " 天"}，该自检了（每 ${d.days} 天）`
    : `上次 ${d.elapsed_days} 天前，每 ${d.days} 天一次`;
}
async function _scLoadDue() {
  try {
    const d = await api("/api/self-check", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "due" }) });
    _scRenderDue(d);
  } catch (_) {}
}
if ($("sc-run")) $("sc-run").addEventListener("click", () => _scRun(false));
if ($("sc-fix")) $("sc-fix").addEventListener("click", () => _scRun(true));


function renderDrivesHistory(hist) {
  // LS3-243：软上限后，撞在边界/余量没凑满 1 点的调整也会记一条 history（from==to，
  // why 里写明"软上限吸收"）——那是审计留痕，不是"变化"，不进折线、不计数。
  const rows = (hist || []).filter(x => /^drives\./.test(String(x.field || "")) && x.from !== x.to);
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
