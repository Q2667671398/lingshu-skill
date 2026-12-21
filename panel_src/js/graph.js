// ---------------- 记忆联想 · 3D 空间（零依赖力导向） ----------------
// hideIsolated：默认只看"真有联想关系"的记忆。孤立记忆不是被丢了，是被收起——
//   它们在图里既不贡献结构、又用斥力把可见部分挤成一坨（毛球的主要成因之一）。
const GRAPH = { data: null, pos: [], yaw: 0.6, pitch: -0.35, dist: 360,
                focus: {x: 0, y: 0, z: 0}, target: {x: 0, y: 0, z: 0}, targetDist: 360,
                selected: null, hover: null, loaded: false, nbrs: null, anim: null,
                pathEdges: null, hideIsolated: false, stats: null, deg: null,
                colorBy: "importance", communityHue: null, communities: null,
                layout: "force", timePct: 100, timeMin: 0, timeMax: 0, hoverEdge: null,
                // LS5（v6.9.1）可读性三件套：
                //   lod        —— 语义缩放级别（按 dist 自动推：far/mid/near）
                //   aggregate  —— 屏幕空间密度聚合（挤成一点的节点合成 +N）
                //   labelMode  —— 标签策略：auto（碰撞检测）/ all（全显示）/ none
                lod: "mid", aggregate: true, labelMode: "auto",
                // 显示密度档位（LS5 v6.9.1）：clean 清爽 / balanced 平衡 / full 全部
                density: "balanced" };
const LAYER_COLOR = { cortex: "#d9a441", hippo: "#5fa8a0", dust: "#5d646e", archive: "#8f92b8" };
// 颜色 = 重要程度（与图例一致）：红=很重要 / 金=较重要 / 青=一般 / 灰=不重要；人格星核专属暖金
// 主题跟随：取 --node-* RGB 三元组（浅色主题在 enhance.css 里覆盖为深色版本）
function nodeColor(n, P){
  if (n.layer === "persona" || n.kind === "persona") return "rgb(" + P.persona + ")";
  // 按主题簇上色：同一社区同色，一眼看出"我的记忆分成哪几块"
  if (GRAPH.colorBy === "community" && n.community && GRAPH.communityHue){
    const hue = GRAPH.communityHue.get(n.community);
    if (hue != null) return `hsl(${hue},58%,62%)`;
  }
  // v6.41.33：改用**实际重要度**（原始重要度 × 强度折扣，后端算好带过来）。
  // 用户反馈："重要记忆会降记忆强度，降到一定程度就把重要程度改低点，不然联想老是红色。"
  // 实测有 26 条强度只有 0.07~0.35 的仍按 importance>=0.8 画成红色。
  // 没有该字段时退回 importance（老接口/旧缓存仍能显示）。
  const imp = n.effective_importance != null ? n.effective_importance
            : (n.importance == null ? 0.5 : n.importance);
  if (imp >= 0.8) return "rgb(" + P.high + ")";
  if (imp >= 0.6) return "rgb(" + P.mid + ")";
  if (imp >= 0.35) return "rgb(" + P.low + ")";
  // 低重要度也用可辨识的灰蓝：太深的灰在暗背景上像半透明/隐形
  return "rgb(" + P.min + ")";
}
// 星图调色板：从 CSS 变量读一次，data-theme 变化时自动重取
function graphPalette(){
  const t = document.documentElement.getAttribute("data-theme") || "dark";
  if (graphPalette._theme === t && graphPalette._cache) return graphPalette._cache;
  const cs = getComputedStyle(document.documentElement);
  const g = n => { const v = (cs.getPropertyValue(n) || "").trim(); return v || null; };
  const P = {
    persona: g("--node-persona") || "240,208,120",
    high: g("--node-high") || "224,92,79",
    mid: g("--node-mid") || "217,164,65",
    low: g("--node-low") || "95,168,160",
    min: g("--node-min") || "125,137,150",
    edge: g("--edge") || "120,140,170",
    path: g("--path") || "233,196,106",
    search: g("--search") || "95,168,160",
    label: g("--graph-label") || "233,230,223",
    focus: g("--graph-focus") || "242,239,230",
    focusRing: g("--graph-focus-ring") || "255,255,255"
  };
  graphPalette._theme = t; graphPalette._cache = P;
  return P;
}

function hashStr(s){
  let h = 2166136261;
  for (let i = 0; i < s.length; i++){ h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return (h >>> 0) / 4294967295;
}

function stopGraphAnim(){
  if (GRAPH.anim != null){ cancelAnimationFrame(GRAPH.anim); GRAPH.anim = null; }
}

// 持续物理模拟：斥力 + 弹簧 + 微弱噪声漂浮 + 阻尼。
// 总动能低于阈值自动休眠（省电省 CPU），autoWake() 唤醒——借鉴 Obsidian graph 的做法。
// 时间轴布局：关掉物理，按「写下时间」横排、按主题簇分带。
// 为什么不用力导向排时间轴：力导向追求"边长一致"，会把时间顺序碾平；
// 时间轴要的是**可读的顺序**，位置必须由时间决定，不能被弹簧拉动。
function applyTimelineLayout(){
  const nodes = GRAPH.data.nodes;
  const t0 = GRAPH.timeMin || 0;
  const t1 = (GRAPH.timeMax && GRAPH.timeMax > t0) ? GRAPH.timeMax : t0 + 1;
  stopPhysics();
  // 每条横带 = 一个主题簇。带太少时补随机散开，避免全挤一条线上
  const cids = [...new Set(nodes.map(n => n.community).filter(Boolean))];
  const bandOf = new Map(cids.map((c, i) => [c, i]));
  const bands = Math.max(1, cids.length);
  const spreadX = 560;
  const spreadY = Math.min(460, Math.max(120, bands * 30));
  GRAPH.pos = nodes.map(n => {
    if (n.layer === "persona" || n.kind === "persona") return { x: 0, y: 0, z: 0 };
    const t = n.created || t0;
    const fx = (t - t0) / Math.max(1, t1 - t0);       // 0..1 时间位置
    const bi = bandOf.get(n.community);
    const y = bi == null
      ? (hashStr(n.id) - 0.5) * spreadY                // 无簇：按 hash 散开
      : ((bands === 1 ? 0.5 : bi / (bands - 1)) - 0.5) * spreadY;
    return { x: (fx - 0.5) * spreadX, y, z: (hashStr(n.id + "z") - 0.5) * 50 };
  });
  GRAPH.vel = nodes.map(() => ({ x: 0, y: 0, z: 0 }));
}

// 边上命中：点到线段的距离 < 5px 就算贴上。用 renderGraph 缓存的屏幕坐标，
// 不重投影——600 节点时每次 mousemove 重投影会明显掉帧。
function edgeHit(mx, my){
  const segs = GRAPH.edgeSegs;
  if (!segs || !segs.length) return null;
  let best = null, bestD = 5 * 5;
  for (const s of segs){
    const dx = s.x2 - s.x1, dy = s.y2 - s.y1;
    const len2 = dx * dx + dy * dy;
    let t = len2 ? ((mx - s.x1) * dx + (my - s.y1) * dy) / len2 : 0;
    t = Math.max(0, Math.min(1, t));
    const px = s.x1 + t * dx, py = s.y1 + t * dy;
    const d = (mx - px) * (mx - px) + (my - py) * (my - py);
    if (d < bestD){ bestD = d; best = s; }
  }
  return best;
}

function startPhysics(){
  stopPhysics();
  let idle = 0;
  const step = () => {
    const nodes = GRAPH.data && GRAPH.data.nodes, pos = GRAPH.pos, vel = GRAPH.vel;
    if (!nodes || !pos || !vel || !GRAPH.loaded){ GRAPH.phys = null; return; }
    const n = Math.min(nodes.length, 260);
    const kk = 24, rep = 5200;
    // 初始半径随节点数放大：节点多时还按 24 的"理想边长"铺，力不够撑开，
    // 一堆节点只能互相重叠着挤在中心——那是"一个球"的另一半原因。
    const ideal = kk * Math.max(1, Math.sqrt(nodes.length / 12));
    // 防重叠：硬斥力只对"贴在一起"的节点生效，避免大图里互相穿透成一坨；>250 个节点跳过保性能
    const overlap = nodes.length <= 250;
    let energy = 0;
    for (let i = 0; i < n; i++){
      let fx = 0, fy = 0, fz = 0;
      // 微弱噪声：稳定后轻微漂浮（振幅很小，只求"活着"的感觉不乱飞）；
      // 有选中焦点时完全静止——相机在追焦点，节点再漂会晕
      if (GRAPH.selected == null){
        const t = performance.now() * 0.0004 + i * 1.7;
        fx += Math.sin(t) * 0.22; fy += Math.cos(t * 0.83) * 0.22; fz += Math.sin(t * 0.71 + i) * 0.22;
      }
      for (let j = 0; j < n; j++){
        if (j === i) continue;
        const dx = pos[i].x - pos[j].x, dy = pos[i].y - pos[j].y, dz = pos[i].z - pos[j].z;
        const d2 = dx*dx + dy*dy + dz*dz + 1e-6, d = Math.sqrt(d2);
        if (d > 260) continue;   // 远距斥力截断：O(n²) 里省掉无效计算
        const f = rep / d2;
        fx += dx / d * f; fy += dy / d * f; fz += dz / d * f;
      }
      (GRAPH.springs[i] || []).forEach(([j, w]) => {
        const dx = pos[j].x - pos[i].x, dy = pos[j].y - pos[i].y, dz = pos[j].z - pos[i].z;
        const d = Math.sqrt(dx*dx + dy*dy + dz*dz) + 1e-6;
        // 弹簧力按两端度数归一（除以 sqrt(deg)）：枢纽节点连了十几条边时，
        // 每条边都按原样拉会让整个子图被拽进一点、坍缩成球。
        // 归一后"每个连接的权重"相近，结构才铺得开——这是力导向做密度补偿的常规做法。
        const di = Math.max(1, (GRAPH.deg && GRAPH.deg[i]) || 1);
        const dj = Math.max(1, (GRAPH.deg && GRAPH.deg[j]) || 1);
        const norm = 1 / Math.sqrt(di * dj);
        const f = (d - ideal) * 0.03 * (0.5 + w * 0.5) * norm;
        fx += dx / d * f; fy += dy / d * f; fz += dz / d * f;
      });
      vel[i].x = (vel[i].x + fx * 0.06) * 0.86;
      vel[i].y = (vel[i].y + fy * 0.06) * 0.86;
      vel[i].z = (vel[i].z + fz * 0.06) * 0.86;
    }
    // 防重叠碰撞步：两两距离小于"半径和+4"时沿连线推开（0.5 阻尼），直接改位置不进速度，避免震荡
    if (overlap){
      for (let i = 0; i < nodes.length; i++){
        const ri = 3 + (nodes[i].importance || 0.5) * 11;
        for (let j = i + 1; j < nodes.length; j++){
          const dx = pos[i].x - pos[j].x, dy = pos[i].y - pos[j].y, dz = pos[i].z - pos[j].z;
          const d2 = dx*dx + dy*dy + dz*dz;
          const minD = ri + 3 + (nodes[j].importance || 0.5) * 11 + 4;
          if (d2 >= minD * minD || d2 === 0) continue;   // d2===0 时跳过：方向向量未定义，硬推会出 NaN
          const d = Math.sqrt(d2), push = (minD - d) / d * 0.5;
          pos[i].x += dx * push; pos[i].y += dy * push; pos[i].z += dz * push;
          pos[j].x -= dx * push; pos[j].y -= dy * push; pos[j].z -= dz * push;
        }
      }
    }
    // 超出物理预算(n)的尾部节点不做两两斥力/弹簧，但要给一个"径向归位"力并照常前进：
    // 否则它们永远停在初始随机球心附近、位置从不更新，大图中心会挤成一团死点
    for (let i = n; i < nodes.length; i++){
      const p = pos[i];
      const d = Math.sqrt(p.x*p.x + p.y*p.y + p.z*p.z) + 1e-6;
      const f = (d - ideal) / d * -0.006;   // 远的往回收、近的往外推，缓慢归位到 ideal 半径
      vel[i].x = (vel[i].x + p.x * f) * 0.9;
      vel[i].y = (vel[i].y + p.y * f) * 0.9;
      vel[i].z = (vel[i].z + p.z * f) * 0.9;
    }
    // 人格星核**钉死在原点**：它是全图的根，一旦自己也受力漂移，
    // 整个图会缓慢平移、旋转中心跟着跑，看起来就是"一团在晃"。
    // 它仍然对别人施加斥力/弹簧（位置固定即可），只是自己不动。
    if (nodes.length && (nodes[0].layer === "persona" || nodes[0].kind === "persona")){
      pos[0].x = 0; pos[0].y = 0; pos[0].z = 0;
      vel[0].x = 0; vel[0].y = 0; vel[0].z = 0;
    }
    // 位置推进遍历全部节点（不能只推前 n 个，否则尾部节点被冻结在初始位置）
    for (let i = 0; i < nodes.length; i++){
      if (i === 0 && (nodes[0].layer === "persona" || nodes[0].kind === "persona")) continue;  // 星核不动
      pos[i].x += vel[i].x; pos[i].y += vel[i].y; pos[i].z += vel[i].z;
      if (i < n) energy += vel[i].x*vel[i].x + vel[i].y*vel[i].y + vel[i].z*vel[i].z;
    }
    renderGraph();
    // 动能连挂 40 帧都极低 → 休眠；任何交互 autoWake() 重新启动
    idle = energy / Math.max(1, n) < 0.02 ? idle + 1 : 0;
    GRAPH.phys = idle < 40 ? requestAnimationFrame(step) : null;
  };
  GRAPH.phys = requestAnimationFrame(step);
}
function stopPhysics(){
  if (GRAPH.phys != null){ cancelAnimationFrame(GRAPH.phys); GRAPH.phys = null; }
}
function autoWake(){
  if (GRAPH.loaded && GRAPH.phys == null) startPhysics();
}

// 相机缓动：朝目标焦点平滑靠近（像视线慢慢落在一件事上）
function startGraphAnim(){
  stopGraphAnim();
  const k = (GRAPH.focus.x !== GRAPH.target.x || GRAPH.focus.y !== GRAPH.target.y
    || GRAPH.focus.z !== GRAPH.target.z || GRAPH.dist !== GRAPH.targetDist);
  if (!k) return;
  const step = () => {
    GRAPH.focus.x += (GRAPH.target.x - GRAPH.focus.x) * 0.13;
    GRAPH.focus.y += (GRAPH.target.y - GRAPH.focus.y) * 0.13;
    GRAPH.focus.z += (GRAPH.target.z - GRAPH.focus.z) * 0.13;
    GRAPH.dist += (GRAPH.targetDist - GRAPH.dist) * 0.13;
    renderGraph();
    const d = Math.hypot(GRAPH.target.x - GRAPH.focus.x, GRAPH.target.y - GRAPH.focus.y, GRAPH.target.z - GRAPH.focus.z)
      + Math.abs(GRAPH.targetDist - GRAPH.dist);
    GRAPH.anim = d > 0.6 ? requestAnimationFrame(step) : null;
  };
  step();
}

/**
 * v6.32.3（LS3-167）：按记忆 id 在图谱里定位并选中。
 * 记忆列表的"定位"按钮调用：切到图谱页 → 确保数据已载 → 找到索引 → 选中。
 * 返回 true 表示定位成功（节点在当前 limit 范围内）。
 */
async function focusNodeById(id, tries) {
  const n = tries || 0;
  if (!GRAPH.loaded) {
    // 图谱可能还没加载：等它加载完（最多重试 20 次 ≈ 2s）
    if (n > 20) return false;
    if (typeof loadGraph === "function") { try { await loadGraph(); } catch (_) {} }
    return await new Promise(r => setTimeout(() => focusNodeById(id, n + 1).then(r), 100));
  }
  const nodes = (GRAPH.data && GRAPH.data.nodes) || [];
  const idx = nodes.findIndex(x => x.id === id);
  if (idx < 0) return false;              // 不在当前 limit 内
  GRAPH.selected = idx;
  GRAPH.nbrs = null;
  try { if (typeof drawGraph === "function") drawGraph(); } catch (_) {}
  try { if (typeof showNodeDetail === "function") showNodeDetail(idx); } catch (_) {}
  return true;
}

async function loadGraph(limit){
  const canvas = $("graph-canvas"); if (!canvas) return;
  $("graph-hint").textContent = "正在把记忆铺进 3D 空间…";
  $("graph-neighbors").innerHTML = "点一个节点，看它连着什么。";
  $("graph-detail").classList.add("hidden");
  GRAPH.selected = null; GRAPH.hover = null; GRAPH.nbrs = null;
  GRAPH.searchHits = null; GRAPH.searchPos = 0; GRAPH.pathEdges = null;
  stopGraphAnim();
  stopPhysics();
  // 加载/空态提示：画布是异步数据，先给"在做了"的反馈，避免像卡死
  const loadTip = $("graph-loadtip");
  if (loadTip){ loadTip.textContent = "正在构建联想空间…"; loadTip.classList.remove("hidden"); }
  GRAPH.focus = {x: 0, y: 0, z: 0}; GRAPH.target = {x: 0, y: 0, z: 0};
  GRAPH.targetDist = 360;
  try {
    // v6.41.36：层分类补齐——「淡忘」原来选了必空白（后端永远排除 dust）；
    // 归档层默认隐藏（900+ 条，进来会卡），勾「显示归档」才拉。
    const _wantDust = (GRAPH.layerFilter === "dust");
    const _wantArch = !!(document.getElementById("graph-archive")
                         && document.getElementById("graph-archive").checked);
    // v6.41.57（用户要求）：「显示不重要」默认不勾 → 传 min_importance=0.5 隐藏 84%。
    // 实测 importance<0.5 占活跃记忆 84%，全画进来又密又卡。
    const _showUnimp = !!(document.getElementById("graph-unimportant")
                          && document.getElementById("graph-unimportant").checked);
    const _minImp = _showUnimp ? "" : "&min_importance=0.5";
    GRAPH.data = await api("/api/graph?limit=" + (limit || 300)
      + (GRAPH.hideIsolated ? "&hide_isolated=1" : "&hide_isolated=0")
      + (_wantDust ? "&include_dust=1" : "")
      + (_wantArch ? "&include_archive=1" : "")
      + _minImp);
    GRAPH.stats = GRAPH.data.stats || null;
    // 社区色表：id -> hue。按主题簇上色时用
    GRAPH.communities = GRAPH.data.communities || [];
    GRAPH.communityHue = new Map(GRAPH.communities.map(c => [c.id, c.hue]));
    // 时间范围（时间轴视图 / 双时态过滤都靠它）
    // 注意用 GRAPH.data.nodes 而不是后面的 const nodes —— 那行在下面才声明，
    // 这里引用会踩 TDZ（ReferenceError 被 loadGraph 的 try 吞掉，整张图静默不加载）。
    const ts = GRAPH.data.nodes.map(n => n.created || 0).filter(t => t > 0);
    GRAPH.timeMin = ts.length ? Math.min(...ts) : 0;
    GRAPH.timeMax = ts.length ? Math.max(...ts) : 0;
    // 节点从中心附近"绽放"散开（借鉴 Obsidian graph view 的加载动效）
    GRAPH.vel = GRAPH.data.nodes.map(() => ({ x: 0, y: 0, z: 0 }));
    GRAPH.pos = GRAPH.data.nodes.map((n, i) => {
      // 人格星核从原点出发（它钉死在这里）；其余记忆从外壳向内绽放
      if (n.layer === "persona" || n.kind === "persona") return { x: 0, y: 0, z: 0 };
      const a = hashStr(n.id) * Math.PI * 2, b = Math.acos(2 * hashStr(n.id + "#") - 1);
      const r0 = 10 + hashStr(n.id + "@") * 30;
      return { x: Math.sin(b) * Math.cos(a) * r0, y: Math.sin(b) * Math.sin(a) * r0, z: Math.cos(b) * r0 };
    });
    // 弹簧表：物理模拟用；邻接表：选中时"激活扩散"高亮
    const nodes = GRAPH.data.nodes, edges = GRAPH.data.edges;
    edges.forEach((e, i) => { e._ei = i; });   // 边序号：路径高亮按序号记录，重载后失效自动清空
    const idx = new Map(nodes.map((x, i) => [x.id, i]));
    GRAPH.springs = Array.from({length: nodes.length}, () => []);
    edges.forEach(e => { const a = idx.get(e.src), b = idx.get(e.dst);
      if (a != null && b != null){ GRAPH.springs[a].push([b, e.weight]); GRAPH.springs[b].push([a, e.weight]); } });
    GRAPH.nbrs = new Map();
    nodes.forEach((_, i) => GRAPH.nbrs.set(i, new Set()));
    edges.forEach(e => { const a = idx.get(e.src), b = idx.get(e.dst);
      if (a != null && b != null){ GRAPH.nbrs.get(a).add(b); GRAPH.nbrs.get(b).add(a); } });
    // 真实关联度数（不含人格星核）：孤立节点判定、LOD 都用它
    GRAPH.deg = nodes.map(() => 0);
    edges.forEach(e => {
      if (e.src === "__persona__" || e.dst === "__persona__") return;
      const a = idx.get(e.src), b = idx.get(e.dst);
      if (a != null) GRAPH.deg[a]++;
      if (b != null) GRAPH.deg[b]++;
    });
    GRAPH.loaded = true;
    if (GRAPH.layout === "timeline"){
      applyTimelineLayout();      // 时间轴：位置由时间决定，不跑物理
      renderGraph();
    } else {
      startPhysics();   // 持续物理模拟：节点像活物一样漂浮舒展
      renderGraph();
    }
    // 时间滑杆的范围/文案跟着数据走（时间轴视图用）
    const tr = $("graph-time-range");
    if (tr){
      tr.value = String(GRAPH.timePct);
      tr.max = "100";
    }
    updateTimeLabel();
    // 库里没有可画的记忆时给明确的空态引导，别让一片空白被当成"加载失败"
    if (!nodes.length){
      if (loadTip){ loadTip.textContent = "还没有可联想的记忆节点"; loadTip.classList.remove("hidden"); }
      $("graph-hint").textContent = "还没有可展示的记忆（或都在淡忘区/归档层）。先聊几句让它记点东西，或到「梦」页做一次做梦沉淀。";
      $("graph-stat").textContent = "";
      $("graph-neighbors").innerHTML = "";
    } else {
      if (loadTip) loadTip.classList.add("hidden");
      const nAuto = edges.filter(e => e.auto).length;
      const s = GRAPH.stats || {};
      // 把"为什么边这么少"讲明白：拦下了哪几个泛标签、收起了多少孤立记忆。
      // 不解释的话，用户会以为记忆丢了——这是比"球"更难查的误解。
      const gb = (s.generic_buckets || []).slice(0, 3)
        .map(b => `${b.name}(${b.count})`).join("、");
      const bits = [`${nodes.length} 条记忆`, `${edges.length} 条关联`];
      if (s.auto_candidates != null) bits.push(`真实关联 候选 ${s.auto_candidates} → 保留 ${s.auto_kept}`);
      if (gb) bits.push(`泛标签已忽略：${gb}${s.generic_bucket_count > 3 ? " 等" + s.generic_bucket_count + "个" : ""}`);
      if (s.boot_edges) bits.push(`自举 ${s.boot_orphans} 条孤立记忆（稀有词重叠接进网）`);
      if (s.orphan_count) bits.push(`⚠ ${s.orphan_count} 条连不到人格`);
      else bits.push("全部可追溯到人格（无断点）");
      $("graph-hint").textContent = bits.join(" · ") + " · 点节点：以它为中心 + 激活相邻记忆";
      $("graph-stat").textContent = `${nodes.length} 节点 · ${edges.length} 关联边 · 手动 ${edges.length - nAuto} / 自动 ${nAuto}`;
    }
  } catch (e) {
    toast("加载联想图谱失败：" + e.message, true);
    $("graph-hint").textContent = "加载失败：" + e.message + "。若是刚更新过代码，重启面板服务再试。";
  }
}

// 投影：绕 GRAPH.focus 旋转（focus = 视线落点），所以选中后旋转缩放都以它为中心
function project(p){
  const fx = GRAPH.focus.x, fy = GRAPH.focus.y, fz = GRAPH.focus.z;
  const px = p.x - fx, py = p.y - fy, pz = p.z - fz;
  const cy = Math.cos(GRAPH.pitch), sy = Math.sin(GRAPH.pitch);
  const c2 = Math.cos(GRAPH.yaw), s2 = Math.sin(GRAPH.yaw);
  let x = px * c2 + pz * s2;
  let z = -px * s2 + pz * c2;
  let y = py * cy - z * sy;
  z = py * sy + z * cy;
  const f = GRAPH.dist / (GRAPH.dist + z);
  return { x: x * f, y: y * f, z, s: f };
}

function renderGraph(){
  const canvas = $("graph-canvas"); if (!canvas || !GRAPH.loaded || !GRAPH.data) return;
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = canvas.clientHeight;
  if (canvas.width !== W * dpr || canvas.height !== H * dpr){ canvas.width = W * dpr; canvas.height = H * dpr; }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  const P = graphPalette();
  const cx = W / 2, cy = H / 2;
  const nodes = GRAPH.data.nodes, edges = GRAPH.data.edges;
  // 层筛选：选定层之外全部隐藏（边两端都可见才画）；人格星核是放射中心，始终显示
  const visible = GRAPH.layerFilter
    ? nodes.map((n, i) => {
        if (n.layer === "persona") return i;              // 星核常显
        if (GRAPH.layerFilter === "pin") return n.pinned ? i : -1;   // 永久=跨层标记
        return n.layer === GRAPH.layerFilter ? i : -1;
      }).filter(i => i >= 0)
    : null;
  const visSet = visible ? new Set(visible) : null;
  const proj = GRAPH.pos.map(project);
  const shown = new Set();
  // 双时态时间闸：滑杆拖到 T，就只看"T 时刻已经存在、且还没失效"的记忆与关联。
  // 判据用边的 t_from / t_to（后端按记忆 created、forgotten_at 推出来的生效窗口）。
  const cut = (GRAPH.timePct >= 100 || !GRAPH.timeMax)
    ? Infinity
    : GRAPH.timeMin + (GRAPH.timeMax - GRAPH.timeMin) * (GRAPH.timePct / 100);
  const inTimeNode = i => !isFinite(cut) || (nodes[i].created || 0) <= cut;
  const inTimeEdge = e => {
    if (!isFinite(cut)) return true;
    if (e.t_from && e.t_from > cut) return false;     // 还没发生
    if (e.t_to && e.t_to <= cut) return false;        // 已经失效
    return true;
  };
  proj.forEach((p, i) => {
    if (visSet && !visSet.has(i)) return;
    if (!inTimeNode(i)) return;
    if (p.z < GRAPH.dist * 0.9 && p.s > 0.12) shown.add(i);
  });

  // ---- LS5（v6.9.1）clean 档信息量剪枝：从源头减少节点，而非事后聚合 ----
  // 诊断：456 条记忆里绝大多数度数为 1（只连人格星核）——它们贡献拥挤却不含结构。
  // clean 档只画"有结构"的：星核 / 度数≥2 / 重要度≥0.7 / 选中及邻居。
  if (GRAPH.density === "clean"){
    const _keep = new Set();
    shown.forEach(i => {
      const n = nodes[i];
      const _deg = (GRAPH.deg && GRAPH.deg[i]) || 0;
      const _imp = n.importance == null ? 0.5 : n.importance;
      const _isCore = (n.layer === "persona" || n.kind === "persona");
      const _sel = (GRAPH.selected === i);
      const _nbr = (GRAPH.selected != null && GRAPH.nbrs && GRAPH.nbrs.has(i));
      const _search = (GRAPH.searchHits && GRAPH.searchHits.includes(i));
      if (_isCore || _deg >= 2 || _imp >= 0.7 || _sel || _nbr || _search) _keep.add(i);
    });
    // 原地收缩 shown（用 delete 而非重新赋值，避免影响下游闭包）
    [...shown].forEach(i => { if (!_keep.has(i)) shown.delete(i); });
  }

  // ---- LS5（v6.9.1）语义缩放：按相机距离自动定 LOD 级别 ----
  // 远景(>520) 只给簇名；中景(300~520) 给 hub+高重要度节点的名字；近景(<300) 全给（仍走碰撞检测）。
  // 这样"节点多的时候不乱"，缩近才逐层展开细节——就是语义缩放。
  let _lod = GRAPH.dist > 520 ? "far" : (GRAPH.dist > 300 ? "mid" : "near");
  // 密度档位强制覆盖自动 LOD（用户手动选择优先于自动判断）
  if (GRAPH.density === "clean") _lod = "far";
  else if (GRAPH.density === "full") _lod = "near";
  GRAPH.lod = _lod;
  // 聚合与标签策略随档位联动
  GRAPH.aggregate = GRAPH.density !== "full";
  GRAPH.labelMode = GRAPH.density === "full" ? "all" : "auto";

  // ---- LS5 屏幕空间密度聚合：把挤在 ~14px 内的节点合成一个簇点（+N）----
  // 只在"远景/中景"或节点数超过 120 时启用，近景不聚合（要看单个节点）。
  const _groups = new Map();     // key -> {x, y, members:[i], topImp, topDeg}
  const _aggOn = GRAPH.aggregate && GRAPH.density !== "full" && (_lod !== "near" || shown.size > 160);
  if (_aggOn){
    // LS5：聚合格子大小随缩放联动——缩得越远格子越大、聚合越强（LOD 聚合的经典做法）。
    // 这样远景一眼看结构（几十个大团），近景才逐个数节点。
    let CELL = 14;
    if (GRAPH.density === "clean")  CELL = 30;
    else if (_lod === "far")        CELL = 26;
    else if (_lod === "mid")        CELL = 18;
    shown.forEach(i => {
      const p = proj[i];
      const gx = Math.round(p.x / CELL), gy = Math.round(p.y / CELL);
      const key = gx + ":" + gy;
      const cur = _groups.get(key);
      const imp = nodes[i].importance == null ? 0.5 : nodes[i].importance;
      const deg = (GRAPH.deg && GRAPH.deg[i]) || 0;
      if (!cur) _groups.set(key, { x: p.x, y: p.y, members: [i], topImp: imp, topDeg: deg, top: i });
      else {
        cur.members.push(i);
        if (imp > cur.topImp || (imp === cur.topImp && deg > cur.topDeg)){
          cur.topImp = imp; cur.topDeg = deg; cur.top = i; cur.x = p.x; cur.y = p.y;
        }
      }
    });
  }

  // 注意力焦点：选中的节点 + 它的直接邻居被"点亮"，其余压暗（激活扩散 / 侧抑制）
  const sel = GRAPH.selected;
  const hot = new Set();
  if (sel != null){
    hot.add(sel);
    const ns = GRAPH.nbrs && GRAPH.nbrs.get(sel);
    if (ns) ns.forEach(j => hot.add(j));
  }

  // 边：粗细随权重（联系强弱），焦点相关边更亮，无关边压暗
  const idIdx = new Map(nodes.map((x, i) => [x.id, i]));
  GRAPH.edgeSegs = [];   // 投影后的线段缓存：鼠标悬停时用来命中"最近的边"
  edges.forEach(e => {
    const ai = idIdx.get(e.src), bi = idIdx.get(e.dst);
    if (ai == null || bi == null) return;
    if (!shown.has(ai) || !shown.has(bi)) return;
    if (!inTimeEdge(e)) return;                       // 双时态：还没生效/已失效的边不画
    const pa = proj[ai], pb = proj[bi];
    const touchSel = sel != null && (ai === sel || bi === sel);
    // hover 高亮：未选中节点时点亮与 hover 节点相连的边（选中态优先，hover 不覆盖）
    const touchHover = sel == null && GRAPH.hover != null && (ai === GRAPH.hover || bi === GRAPH.hover);
    // 联想路径边：找关联路径的结果临时高亮，帮助看清"A 怎么到 B"
    const onPath = GRAPH.pathEdges != null && GRAPH.pathEdges.includes(e._ei);
    const edgeHot = sel == null || touchSel || (hot.has(ai) && hot.has(bi));
    const w = Math.min(1.8, 0.3 + e.weight * 0.35);
    // 边分三类，视觉上要能一眼分开：
    //   anchor（人格接入点，很少几条）  —— 实线偏亮，它是"根"
    //   manual/auto（真实关联）        —— 实线/虚线，主体
    //   boot（孤立自举，稀有词重叠）    —— 极淡虚线，只为连通，不抢注意力
    const spoke = !!e.anchor;
    const boot = !!e.boot;
    const isHoverEdge = GRAPH.hoverEdge && GRAPH.hoverEdge.e === e;
    ctx.lineWidth = (isHoverEdge || touchSel || onPath) ? w + 1.6 : (w + 0.5) * (edgeHot || touchHover ? 1 : 0.55);
    if (isHoverEdge){
      ctx.globalAlpha = 1;
    } else if (boot && !touchSel && !onPath){
      ctx.globalAlpha = sel != null && !hot.has(ai) && !hot.has(bi) ? 0.05 : 0.16;
    } else {
      ctx.globalAlpha = 1;
    }
    // 路径边必须看清走向，用实线盖过自动联想的虚线
    ctx.setLineDash(e.auto && !onPath ? [3, 5] : []);
    ctx.strokeStyle = onPath
      ? "rgba(" + P.path + ",.9)"
      : isHoverEdge
        ? "rgba(" + P.path + ",.95)"
        : touchSel || touchHover
        ? "rgba(" + P.path + ",.85)"
        : e.auto
        ? "rgba(" + P.edge + "," + (edgeHot ? 0.04 + Math.min(0.28, e.weight * 0.07) : 0.025 + Math.min(0.12, e.weight * 0.03)) + ")"
        : "rgba(" + P.edge + "," + (edgeHot ? 0.05 + Math.min(0.4, e.weight * 0.1) : 0.03 + Math.min(0.18, e.weight * 0.04)) + ")";
    // v6.41.35：**桥接补线画虚线**（evidence=bridge）。
    // 那些边只说明"为了让图不断开而连上"，不代表内容真的相关；实测占 41%。
    // 画成虚线，用户一眼就能分清"骨架线"和"真实关联"。
    const _bridge = (e.evidence === "bridge");
    if (_bridge) ctx.setLineDash([3, 4]);
    ctx.beginPath(); ctx.moveTo(cx + pa.x, cy + pa.y); ctx.lineTo(cx + pb.x, cy + pb.y); ctx.stroke();
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;   // 每轮复位：否则星形边的低透明度会漏到后面画的节点上
    // 缓存线段供悬停命中（只存屏幕坐标，避免每次 mousemove 重投影）
    GRAPH.edgeSegs.push({
      x1: cx + pa.x, y1: cy + pa.y, x2: cx + pb.x, y2: cy + pb.y,
      e, label: e.why || "",
    });
  });

  // 节点（先画非焦点，再画焦点；近的压在上面）
  const order = nodes.map((n, i) => i).sort((a, b) => proj[a].z - proj[b].z);
  const drawNode = i => {
    if (!shown.has(i)) return;   // 层筛选/背面/太小的节点不画（否则筛选只隐藏了边，节点还全在）
    const n = nodes[i], p = proj[i];
    const r = (3 + (n.importance || 0.5) * 11) * Math.max(0.4, p.s);
    const base = nodeColor(n, P);
    const dim = sel != null && !hot.has(i);
    const focusHit = GRAPH.hover === i || GRAPH.selected === i;
    // 焦点/展示中的节点永远实心不透底（否则能透过节点看见后面的连线，像透明玻璃珠）；
    // 选中态下背景节点压暗但不至于隐形：0.14 太透像玻璃珠，提到 0.3 保轮廓可辨识
    ctx.globalAlpha = dim ? 0.3 : 1;
    // 焦点选中：外圈呼吸光环（注意力）
    if (GRAPH.selected === i){
      ctx.beginPath(); ctx.arc(cx + p.x, cy + p.y, r + 6, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(" + P.path + ",.5)"; ctx.lineWidth = 1.5; ctx.stroke();
    }
    // 搜索命中：青色描边标记
    if (GRAPH.searchHits && GRAPH.searchHits.includes(i)){
      ctx.beginPath(); ctx.arc(cx + p.x, cy + p.y, r + 3.5, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(" + P.search + ",.9)"; ctx.lineWidth = 1.5; ctx.stroke();
    }
    ctx.beginPath(); ctx.arc(cx + p.x, cy + p.y, focusHit ? r + 2 : r, 0, Math.PI * 2);
    // 发光：重要节点和焦点节点带柔光晕（类星图质感）
    if (focusHit || (n.importance || 0) > 0.75){ ctx.shadowColor = base; ctx.shadowBlur = focusHit ? 16 : 9; }
    ctx.fillStyle = focusHit ? "rgb(" + P.focus + ")" : base;
    ctx.fill();
    ctx.shadowBlur = 0;
    if (focusHit){ ctx.lineWidth = 2; ctx.strokeStyle = "rgb(" + P.focusRing + ")"; ctx.stroke(); }
    const labelable = (GRAPH.selected === i || (sel != null && hot.has(i) && i !== sel) || (GRAPH.selected == null && n.importance >= 0.8));
    // LS5 标签策略：按 LOD 收紧阈值，再走屏幕空间碰撞检测——重叠的只留"更要紧"的那个。
    // 远景只给高重要度 + hub；中景放宽；近景几乎全给（但仍防重叠）。
    const _imp = n.importance == null ? 0.5 : n.importance;
    const _deg = (GRAPH.deg && GRAPH.deg[i]) || 0;
    const _hub = _deg >= 4;
    let _lodOk;
    if (_lod === "far")       _lodOk = (_imp >= 0.75 || _hub || GRAPH.selected === i);
    else if (_lod === "mid")  _lodOk = (_imp >= 0.5 || _hub || GRAPH.selected === i);
    else                      _lodOk = true;
    // 优先级：选中 > 搜索命中 > 高重要度 > hub > 其余
    const _pri = (GRAPH.selected === i ? 1000 : 0)
               + (GRAPH.searchHits && GRAPH.searchHits.includes(i) ? 500 : 0)
               + _imp * 100 + Math.min(_deg, 10) * 5;
    if (labelable && shown.has(i) && _lodOk && GRAPH.labelMode !== "none" && p.s > 0.18){
      const _txt = (n.gist || "").slice(0, GRAPH.selected === i ? 16 : 12);
      if (_txt){
        ctx.font = (GRAPH.selected === i ? "bold 11px" : "10px") + " system-ui,sans-serif";
        const _tw = ctx.measureText(_txt).width;
        const _lx = cx + p.x + r + 4, _ly = cy + p.y + 4;
        // 碰撞检测：与已画标签的矩形比（留 2px 边距）
        let _clash = false;
        if (GRAPH.labelMode === "auto" && GRAPH.selected !== i){
          for (const rc of _labelRects){
            if (_lx < rc.x + rc.w + 2 && _lx + _tw + 2 > rc.x
                && _ly - 9 < rc.y + rc.h && _ly + 3 > rc.y){ _clash = true; break; }
          }
        }
        if (!_clash){
          _labelRects.push({ x: _lx, y: _ly - 9, w: _tw, h: 12, pri: _pri });
          ctx.globalAlpha = dim ? 0.35 : ctx.globalAlpha;
          ctx.fillStyle = GRAPH.selected === i ? "rgba(" + P.path + ",.98)" : "rgba(" + P.label + ",.95)";
          ctx.fillText(_txt, _lx, _ly);
        }
      }
    }
    ctx.globalAlpha = 1;
  };
  // LS5：标签碰撞检测的占位表——重要的先画先占位，不重要的被挤掉，
  // 密集区域里保住的总是最该读的那几个标签（drawNode 内按需 push/查询）。
  const _labelRects = [];
  order.forEach(i => { if (hot.size && !hot.has(i)) drawNode(i); });
  order.forEach(i => { if (!hot.size || hot.has(i)) drawNode(i); });

  // ---- LS5 聚合点渲染：密集区合成一个「+N」大点，避免一片糊在一起 ----
  // 只在 _aggOn 时有内容；单成员组跳过（那本来就有自己的节点点了）。
  if (_aggOn && _groups.size){
    for (const g of _groups.values()){
      if (g.members.length < 2) continue;
      const n0 = nodes[g.top];
      const base = nodeColor(n0, P);
      // 圆半径随合并成员数增长（封顶），让"大团"在远景也能一眼看出
      const rr = 4 + Math.min(g.members.length, 24) * 0.85 + g.topImp * 5;
      ctx.globalAlpha = 0.92;
      ctx.beginPath(); ctx.arc(cx + g.x, cy + g.y, rr, 0, Math.PI * 2);
      ctx.fillStyle = base; ctx.fill();
      ctx.lineWidth = 1.2; ctx.strokeStyle = "rgba(" + P.label + ",.35)"; ctx.stroke();
      // 数量角标
      ctx.globalAlpha = 1;
      ctx.font = "bold 9px system-ui,sans-serif";
      ctx.fillStyle = "rgba(" + P.focus + ",.95)";
      ctx.textAlign = "center";
      ctx.fillText("+" + g.members.length, cx + g.x, cy + g.y + 3);
      ctx.textAlign = "left";
    }
    ctx.globalAlpha = 1;
  }

  // ---- 簇标签（LOD）：缩远时在每簇重心写名字 ----
  // 为什么需要：171 个点 + 231 条边，缩到全景时单个节点的标签全挤在一起没法读。
  // 画在簇重心上，缩放越小越有用——这就是"语义缩放"（GraphRAG 的社区报告在
  // 视觉上的对应物：不展开内容，先告诉你"这一块讲什么"）。
  if (GRAPH.colorBy === "community" && GRAPH.communities && GRAPH.communities.length){
    const acc = new Map();      // cid -> {x,y,n}
    proj.forEach((p, i) => {
      const cid = nodes[i].community;
      if (!cid || !shown.has(i)) return;
      const a = acc.get(cid) || { x: 0, y: 0, n: 0 };
      a.x += p.x; a.y += p.y; a.n++;
      acc.set(cid, a);
    });
    ctx.textAlign = "center";
    GRAPH.communities.forEach(c => {
      const a = acc.get(c.id);
      if (!a || a.n < 3) return;          // 太小的簇不标注，免得满屏字
      const x = cx + a.x / a.n, y = cy + a.y / a.n;
      const label = `${c.label} · ${c.size}`;
      ctx.font = "600 12px system-ui,sans-serif";
      const w = ctx.measureText(label).width;
      ctx.globalAlpha = 0.9;
      ctx.fillStyle = "rgba(10,12,15,.72)";
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(x - w / 2 - 6, y - 10, w + 12, 20, 6);
      else ctx.rect(x - w / 2 - 6, y - 10, w + 12, 20);
      ctx.fill();
      ctx.fillStyle = `hsl(${c.hue},70%,72%)`;
      ctx.fillText(label, x, y + 4);
      ctx.globalAlpha = 1;
    });
    ctx.textAlign = "start";
  }
  const t = $("graph-tip");
  if (t) t.textContent = GRAPH.hoverEdge
    ? "边：" + (GRAPH.hoverEdge.e.why || "关联")
    : (GRAPH.hover != null && nodes[GRAPH.hover]
      ? docsOf(nodes[GRAPH.hover]) : (sel != null
        ? "已聚焦 1 条记忆 + " + ((hot.size - 1) || 0) + " 条被激活的相邻记忆 · 按 Esc 或点「重置视角」回到全景"
        : "总记忆 " + nodes.length + " · 拖动旋转"));
}

// 搜索定位：按 gist/id 找节点，选中并聚焦到它；回车循环看下一条
function graphSearch(q, advance){
  const data = GRAPH.data; if (!data || !GRAPH.loaded) return;
  q = (q || "").trim().toLowerCase();
  if (!q){ GRAPH.searchHits = null; GRAPH.searchPos = 0; GRAPH.pathEdges = null; renderGraph(); return; }
  const hits = [];
  data.nodes.forEach((n, i) => {
    if (GRAPH.layerFilter && n.layer !== GRAPH.layerFilter) return;
    if ((n.gist || "").toLowerCase().includes(q) || (n.id || "").toLowerCase().includes(q)) hits.push(i);
  });
  GRAPH.searchHits = hits;
  if (hits.length){
    if (advance) GRAPH.searchPos = ((GRAPH.searchPos || 0) + 1) % hits.length;
    else GRAPH.searchPos = 0;
    pickGraphNode(hits[GRAPH.searchPos]);
    if (!advance) toast(`找到 ${hits.length} 条匹配，已定位第 1 条（回车看下一条）`);
  } else {
    GRAPH.searchPos = 0;
    toast("没有匹配的记忆节点", true);
    renderGraph();
  }
}
// 层筛选：只显示选定层的节点（空 = 全部）
function graphLayerFilter(){
  GRAPH.layerFilter = $("graph-layer").value || null;
  // v6.41.36：淡忘 / 归档这两层默认不在已加载数据里（后端按开关给），
  // 选中它们要**重新拉一次**，否则筛出来是空的（原来「淡忘」永远空白就是这个原因）。
  if (GRAPH.layerFilter === "dust" || GRAPH.layerFilter === "archive"){
    loadGraph(Number(($("graph-limit") || {}).value) || 300);
    return;
  }
  const node = GRAPH.data && GRAPH.data.nodes[GRAPH.selected];
  // 切层后焦点/路径可能落在被筛掉的层上：清掉，否则详情卡指着图上看不见的节点、路径线悬空
  if (GRAPH.layerFilter && node && node.layer !== GRAPH.layerFilter){
    GRAPH.selected = null;
    GRAPH.pathEdges = null;
    $("graph-detail").classList.add("hidden");
    $("graph-neighbors").innerHTML = "点一个节点，看它连着什么。";
  }
  renderGraph();
}
function docsOf(n){
  return `${n.gist ? n.gist.slice(0, 40) : ""}${n.kind ? " · " + n.kind : ""} · 重要 ${Math.round((n.importance || 0) * 100)}% · ${LAYER[n.layer] || n.layer || ""}${n.emotion ? ` · ♡ ${n.emotion}` : ""}`;
}

// 关键词 → 节点索引：与 graphSearch 同款匹配（gist/id 子串），命中多条取第一条
function graphResolveNode(q){
  const nodes = GRAPH.data && GRAPH.data.nodes; if (!nodes) return null;
  q = (q || "").trim().toLowerCase();
  if (!q) return null;
  for (let i = 0; i < nodes.length; i++){
    if ((nodes[i].gist || "").toLowerCase().includes(q) || (nodes[i].id || "").toLowerCase().includes(q)) return i;
  }
  return null;
}

// 联想路径：无权重 BFS，最多 3 跳；返回节点索引链，同时把途经边序号写进 GRAPH.pathEdges 供高亮
function findGraphPath(qa, qb){
  const nodes = GRAPH.data.nodes, edges = GRAPH.data.edges;
  const a = graphResolveNode(qa), b = graphResolveNode(qb);
  if (a == null){ toast("找不到起点：" + qa, true); return null; }
  if (b == null){ toast("找不到终点：" + qb, true); return null; }
  if (a === b){ toast("A 和 B 是同一条记忆", true); return null; }
  // BFS 记 parent + 深度，找到即停；限制 MAX_HOPS 跳——不限制会绕出十几跳的"路径"，
  // 既看不懂也失去"两跳联想"的意义
  const MAX_HOPS = 3;
  const prev = new Map([[a, -1]]);
  const depth = new Map([[a, 0]]);
  const queue = [a];
  let found = false;
  while (queue.length){
    const cur = queue.shift();
    if (cur === b){ found = true; break; }
    const dcur = depth.get(cur) || 0;
    if (dcur >= MAX_HOPS) continue;
    const ns = GRAPH.nbrs && GRAPH.nbrs.get(cur);
    if (!ns) continue;
    for (const nx of ns){
      if (!prev.has(nx)){ prev.set(nx, cur); depth.set(nx, dcur + 1); queue.push(nx); }
    }
  }
  if (!found){ toast("3 跳内没有关联路径", true); return null; }
  // 回溯节点链，再由相邻节点对找到对应边序号
  const chain = [];
  for (let cur = b; cur !== -1; cur = prev.get(cur)) chain.unshift(cur);
  const edgeIdx = new Map(edges.map(e => {
    const ai = nodes.findIndex(x => x.id === e.src), bi = nodes.findIndex(x => x.id === e.dst);
    return [ai + "-" + bi, e._ei != null ? e._ei : edges.indexOf(e)];
  }));
  const pathEdges = [];
  for (let k = 0; k + 1 < chain.length; k++){
    const ei = edgeIdx.get(chain[k] + "-" + chain[k+1]) ?? edgeIdx.get(chain[k+1] + "-" + chain[k]);
    if (ei != null) pathEdges.push(ei);
  }
  return { chain, pathEdges };
}

function focusGraphNode(i){
  GRAPH.selected = i;
  const p = GRAPH.pos[i];
  GRAPH.target = {x: p.x, y: p.y, z: p.z};
  GRAPH.targetDist = 175;   // 选中即拉近，以它为中心
  autoWake();
  startGraphAnim();
}

function resetGraphView(){
  GRAPH.selected = null;
  GRAPH.pathEdges = null;   // 退出全景时清掉路径高亮，星图回到干净状态
  GRAPH.target = {x: 0, y: 0, z: 0};
  GRAPH.targetDist = 360;
  startGraphAnim();
  $("graph-detail").classList.add("hidden");
}

async function pickGraphNode(i){
  const nodes = GRAPH.data.nodes;
  focusGraphNode(i);
  const n = nodes[i];
  $("graph-detail").classList.remove("hidden");
  $("graph-detail").innerHTML = `<h2 style="margin-bottom:6px">${esc(n.gist || "")}</h2>
    <div class="sub">${esc(n.kind || "")} · 重要 ${Math.round((n.importance || 0) * 100)}% · ${esc(n.layer || "")} · 新鲜度 ${Math.round((n.recency ?? 0.5) * 100)}%${n.emotion ? ` · ♡ ${esc(n.emotion)}` : ""}</div>
    <div class="sub" style="margin-top:6px">${esc(n.id || "")}</div>`;
  $("graph-neighbors").innerHTML = "<div class='sub' style='margin-bottom:6px'>正在找它连着什么…</div>";
  try {
    const r = await api("/api/assoc?id=" + encodeURIComponent(n.id));
    const nbrs = r.neighbors || [];
    // id → 节点索引，邻居卡片可点击直接跳转到那个节点
    const idxById = new Map(nodes.map((x, i) => [x.id, i]));
    $("graph-neighbors").innerHTML = nbrs.length
      ? nbrs.map(x => {
          const j = idxById.get(x.id);
          return `<div class="mem" data-node="${j != null ? j : ""}" data-mid="${esc(x.id || "")}" style="margin-top:6px;padding:10px 12px;${j != null ? "cursor:pointer" : ""}">
          <div class="mem-body"><div class="mem-top">
            <span class="badge">${esc(x.relation || "相关")}</span>
            <span class="sub" style="margin-left:auto">权重 ${Math.round((x.weight || 1) * 100) / 100}</span>
          </div>
          <p style="font-size:12.5px">${esc(x.gist || "")}</p>
          ${x.why ? `<div class="sub" style="font-size:11px;color:var(--faint)">${esc(x.why)}</div>` : ""}
        </div></div>`;
        }).join("")
      : `<div class="empty" style="padding:18px">这条记忆还没连上谁。点「自动联想」按共享实体/标签批量补边。</div>`;
  } catch (err) {
    console.error("加载记忆关联:", err);
    $("graph-neighbors").innerHTML = `<div class="sub">${esc(err.message)}</div>`;
  }
}

function graphHit(x, y){
  const canvas = $("graph-canvas");
  if (!canvas || !GRAPH.loaded) return null;
  const W = canvas.clientWidth, H = canvas.clientHeight, cx = W / 2, cy = H / 2;
  const nodes = GRAPH.data.nodes;
  const proj = GRAPH.pos.map(project);
  let best = null, bestD = 14;
  nodes.forEach((n, i) => {
    if (GRAPH.layerFilter && n.layer !== GRAPH.layerFilter) return;   // 被筛选掉的层点不到
    const p = proj[i];
    if (p.z >= GRAPH.dist * 0.9 || p.s <= 0.12) return;   // 背面/缩得太小的节点同 renderGraph 一样不可见
    const r = (3 + (n.importance || 0.5) * 11) * Math.max(0.4, p.s);
    const dx = x - (cx + p.x), dy = y - (cy + p.y);
    const d = Math.sqrt(dx * dx + dy * dy);
    if (d < r + 5 && d < bestD){ bestD = d; best = i; }
  });
  return best;
}

function initGraphInteractions(){
  const canvas = $("graph-canvas"); if (!canvas) return;
  let dragging = false, panning = false, lastX = 0, lastY = 0, downX = 0, downY = 0, downBtn = 0, _gRaf = null;
  // pointermove 每次都全量重绘（600 节点投影），低配机会卡——按帧合并，一帧最多画一次
  const scheduleGraph = () => {
    if (_gRaf) return;
    _gRaf = requestAnimationFrame(() => { _gRaf = null; renderGraph(); });
  };
  const onDown = e => {
    downBtn = e.button; downX = lastX = e.clientX; downY = lastY = e.clientY;
    dragging = true; panning = e.button === 2;   // 左键=旋转，右键=平移
    canvas.style.cursor = e.button === 2 ? "move" : "grabbing";
    canvas.setPointerCapture(e.pointerId);
    autoWake();
  };
  canvas.addEventListener("pointerdown", onDown);
  canvas.addEventListener("pointermove", e => {
    if (dragging){
      const dx = e.clientX - lastX, dy = e.clientY - lastY;
      if (panning){
        // 右键平移：把焦点沿屏幕平面移动（视野跟随手势，不旋转）
        const s = GRAPH.dist * 0.0016;
        const cy = Math.cos(GRAPH.yaw), sy = Math.sin(GRAPH.yaw);
        GRAPH.target.x += (dx * cy - dy * sy * Math.sin(GRAPH.pitch)) * s * -1;
        GRAPH.target.z += (dx * sy + dy * cy * Math.sin(GRAPH.pitch)) * s * -1;
        GRAPH.target.y += dy * Math.cos(GRAPH.pitch) * s;
        GRAPH.focus.x = GRAPH.target.x; GRAPH.focus.y = GRAPH.target.y; GRAPH.focus.z = GRAPH.target.z;
      } else {
        GRAPH.yaw += dx * 0.006;
        GRAPH.pitch = Math.max(-1.4, Math.min(1.4, GRAPH.pitch + dy * 0.006));
      }
      lastX = e.clientX; lastY = e.clientY;
      stopGraphAnim();
      autoWake();
      scheduleGraph();
    } else {
      const rect = canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      GRAPH.hover = graphHit(mx, my);
      // 没命中节点时，再看有没有贴着某条边——贴上了就把"为什么连"显示出来。
      // 边证据是这张图最有价值的部分之一：不解释的话，用户只能看到一堆凭空的线。
      GRAPH.hoverEdge = GRAPH.hover == null ? edgeHit(mx, my) : null;
      if (GRAPH.hoverEdge){
        canvas.style.cursor = "help";
        const t = $("graph-tip");
        if (t) t.textContent = "边：" + (GRAPH.hoverEdge.e.why || "关联");
      } else {
        canvas.style.cursor = GRAPH.hover != null ? "pointer" : "grab";
      }
      scheduleGraph();
    }
  });
  const endDrag = e => {
    if (!dragging) return;
    const rect = canvas.getBoundingClientRect();
    const moved = Math.hypot(e.clientX - downX, e.clientY - downY);
    dragging = false; panning = false; canvas.style.cursor = "grab";
    if (e.button === 2) return;                  // 右键只负责平移，不选不退
    if (moved < 6){                              // 左键短按才算点击（按下与抬起位移都算）
      const i = graphHit(e.clientX - rect.left, e.clientY - rect.top);
      if (i != null) pickGraphNode(i);           // 点空白不再退出选中——防误触，退出走右键/Esc/按钮
    }
  };
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("contextmenu", e => e.preventDefault());
  canvas.addEventListener("pointercancel", () => { dragging = false; panning = false; canvas.style.cursor = "grab"; });
  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    stopGraphAnim();
    autoWake();
    GRAPH.targetDist = GRAPH.dist = Math.max(90, Math.min(1200, GRAPH.dist * (e.deltaY > 0 ? 1.1 : 0.9)));
    renderGraph();
  }, { passive: false });
  // 惯例操作：右键平移 / 左键拖旋转 / 滚轮缩放 / 点节点聚焦 / Esc 或点「回到全景」退出选中
  canvas.title = "左键拖动=旋转 · 右键拖动=平移 · 滚轮=缩放 · 单击节点=聚焦 · Esc=回到全景";
}

// 键盘退出：Esc 回全景（点节点后按 Esc，不用找按钮）
// v6.33.2（B6）：星图键盘遍历——方向键在节点间移动选中，Enter 打开详情。
// 无鼠标也能用；配合已有的搜索定位，形成完整的无障碍路径。
document.addEventListener("keydown", e => {
  if (!$("view-graph") || !$("view-graph").classList.contains("active")) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const tag = (e.target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  const nodes = (GRAPH.data && GRAPH.data.nodes) || [];
  if (!nodes.length) return;

  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
  if (step !== undefined) {
    e.preventDefault();
    const cur = GRAPH.selected == null ? -1 : GRAPH.selected;
    let next = cur + step;
    if (next < 0) next = nodes.length - 1;
    if (next >= nodes.length) next = 0;
    GRAPH.selected = next;
    GRAPH.nbrs = null;
    try { if (typeof showNodeDetail === "function") showNodeDetail(next); } catch (_) {}
    try { renderGraph(); } catch (_) {}
    // 读屏可用：把当前选中节点名播报出去
    try {
      const box = $("graph-hint");
      if (box) box.textContent = "已选中 " + (nodes[next].gist || nodes[next].id) +
        "（" + (next + 1) + "/" + nodes.length + "）";
    } catch (_) {}
    return;
  }
  if (e.key === "Enter" && GRAPH.selected != null) {
    e.preventDefault();
    try { if (typeof showNodeDetail === "function") showNodeDetail(GRAPH.selected); } catch (_) {}
    return;
  }
  if (e.key === "Escape" && GRAPH.selected != null
      && $("view-graph").classList.contains("active")){   // view 用 active 切换，旧写法 hidden 恒为真（在别的 tab 按 Esc 也会误重绘）
    resetGraphView();
    renderGraph();
  }
});

