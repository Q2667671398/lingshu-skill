// 灵枢 · DSH/Cordis 启动注入插件
//
// 为什么需要它：DSH 的技能 catalog 只把 name+description 给模型，正文要不要读
// 全凭模型自觉。本插件把"自觉"变成"机制"——每个新会话（agent/created，
// source ∈ startup/resume）时自动跑灵枢的 `brain.py startup`，把人格、记忆、
// 待办、行为指引注入会话上下文，模型想忘都忘不掉。
//
// 事件与注入（对齐 DSH 真实 API）：
// - 监听 `agent/created`（serial 事件，监听器会被 await，失败会回滚会话创建——
//   所以本插件任何路径都不允许抛异常），payload 为
//   { agent, source: 'startup'|'resume'|'clear'|'compact', signal? }。
//   只对 startup/resume 注入；clear/compact 是同会话重建上下文，不重复注入。
// - 投递用 agent/pre-step 钩子：agent/created 里只跑 startup 并把文本存进
//   pending Map；pre-step（构建 messages 之后、请求之前）await next() 后把文本
//   追加进 enter 分支的 messages——不排队、不经过 inbox 消费逻辑，必然进模型
//   上下文。此前试过 inject（写 next-step，turn/start 清空丢注入）与
//   send('next-turn')（进待发送队列，模型看不到），都实测失败。
//
// 数据安全：本插件只读记忆库（startup 内部只读+写 last_startup），不碰
// 技能目录；brain.py 自身保证只读降级（HOME 不可写时照样注入）。

import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { createHash, randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { sampleContextPressure } from './context-pressure.js'
import { applyFolds } from './context-fold.js'
import { foldTimeContext } from './time-context-fold.js'
import { createPriorBackoff, createPressureThrottle } from './resilience.js'

// 刻意零外部依赖：不 import @deepseek-ai/schemastery。原因——link: 安装时模块
// 真实路径留在技能目录，Node 从那里向上找 node_modules 一路到盘符根都找不到
// DSH 内置包，import 失败 → cordis 静默跳过整个插件（UI 里装了却不动）。
// 去掉依赖后 link 安装也能工作，改 plugin.js 即时生效，不必每次重打包。

export const name = 'dsh-lingshu-startup'

/** 注入消息的 source.name：与 cron 的 'lingshu-cron'、im 的 'lingshu-im' 区分开。 */
const INJECT_SOURCE = 'lingshu-startup'

// 本插件文件在 <包根>/cordis-plugin/lingshu-startup/plugin.js，
// 往上一级是 cordis-plugin/，再上一级就是包根（含 scripts/brain.py 与 SKILL.md）。
const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))
const PACKAGE_ROOT = join(PLUGIN_DIR, '..', '..')

/**
 * 把"找不到 brain.py / python"这类静默失败写进 ~/.dsh/lingshu-diag.json。
 * 为什么需要：插件里所有失败都必须吞掉（事件串行、抛异常会回滚会话），
 * 结果就是"记忆不录入了"却没有任何痕迹可查——2026-11-20 那次排障就卡在这。
 */
export function writeDiag(kind, detail) {
  try {
    const base = process.env.APP_DSH || join(homedir(), '.dsh')
    const payload = {
      ts: new Date().toISOString(),
      plugin: 'lingshu-startup',
      kind,
      detail: detail && typeof detail === 'object' ? detail : { message: String(detail ?? '') },
    }
    writeFileSync(join(base, 'lingshu-diag.json'), JSON.stringify(payload, null, 2), 'utf8')
  } catch {}
}

// 默认配置（纯普通对象，零依赖）。DSH 对导出 Config 的插件会喂用户配置，
// 不导出 Config 时喂默认空对象——两种情况本插件都能工作。
const DEFAULTS = {
  brainPy: '',     // brain.py 绝对路径；留空自动探测 ~/.dsh/skills/lingshu、~/.trae-cn/skills/lingshu
  python: '',      // python.exe 绝对路径；留空自动探测 DSH 自带运行时等位置（spawn 不解析 PATHEXT）
  // v6.41.58：**0 = 用灵枢 config 的 budget_tokens**（默认 2400）。
  // 原来写死 1400，把用户 config 无声覆盖掉，于是每轮都超预算、
  // 4 个可丢段（dynamic/mistakes/recent/skills）被整段丢弃。
  // 传 0 时 Python 侧 `budget_tokens > 0` 判否 → 回落 config。
  // 想强制固定值就在 DSH 插件配置里填个正数。
  budget: 0,
  timeoutMs: 3000, // startup 子进程超时；agent/created 是串行事件，超时太久拖慢新会话
  resumeBudget: 400,  // v3.59：resume 用极简版预算（人格+待办+水位，约 640 字符）。
                      // 为什么：会话历史里已有一份完整记忆块，resume 再注入一整份
                      // 就是同一段上下文出现两遍（实测 1214 tokens x 2）。
  injectResume: true, // resume 来源（续聊）是否也注入
  // —— P9 #61 开工前查（借鉴 ShellBrain CBR / mem0 proactive memory）——
  // 每轮首个 pre-step 抽取用户消息，自动跑 `brain.py prior`，命中就注入
  // "这件事以前做过吗"块，避免模型把已经做过/调研过的事重新来一遍。
  priorAuto: true,    // 关掉则只在模型主动调 `prior` 时生效
  priorBudget: 1200,  // prior 注入块字符上限（比 startup 小，它是每轮附加）
  priorTimeoutMs: 6000, // prior 子进程超时（在请求关键路径上，宁可放弃也不拖住）
  priorMinChars: 12,  // 用户消息长度少于这个不查（"继续""好"之类没有检索价值）
  // —— v5.34 上下文折叠（默认关闭）——
  // 账本由 `brain.py context fold --turn N` 生成；这里只负责把「生效中」的
  // 整轮替换成摘要。默认关闭：它改的是每条请求的消息列表，先让人确认再开。
  // v6.32.6：**默认开启**。理由（实测数据支撑）：
  //   账本里 65 轮可折、理论压缩率 99.3%（3185411 → 23286 字符），但开关默认关
  //   导致只有 1 轮真正生效——等于白记账不省钱。
  // 打开的安全网（都在，已逐一核对）：
  //   · 只折"已结束的轮"，末尾 KEEP_RECENT=6 条、最近 2 轮一律不碰；
  //   · 宿主自己做过 compaction（compact-checkpoint）时**让位**，不重复压缩；
  //   · 只折有 summary 且未 restored 的轮次；summary 落进上下文有 maxChars 上限；
  //   · 想找回被折的原文：`brain.py recall-raw <id>`（v6.32.5 已提供）。
  contextFold: true,
  contextFoldMaxChars: 1600, // 单条折叠摘要落进上下文的字符上限
  // —— TIME-CTX（v5.47）历史时间戳归并（默认开）——
  // DSH 每轮注入的 time-context 消息在历史里无引用价值且打断 KV 缓存；
  // 归并成一条占位（保留首末时间），最近 2 轮保留原样。
  timeCtxFold: true,
  // —— 自动压缩（v6.41.55，默认关）——
  // 水位 ≥ autoCompactPct 时由灵枢调 DSH 的 compaction 服务
  // （compactIfNeeded + trigger='pressure'）= DSH 自己自动压缩那条路径，安全。
  // 不是"注入 /compact 文本"（斜杠命令由 UI 解析，不是消息内容，没用）。
  autoCompact: false,
  autoCompactPct: 88,
}

/** 合并用户配置与默认值（用户值非空/存在才覆盖） */
function mergeConfig(user) {
  const merged = { ...DEFAULTS }
  if (user && typeof user === 'object') {
    for (const k of Object.keys(DEFAULTS)) {
      const v = user[k]
      if (v !== undefined && v !== null && v !== '') merged[k] = v
    }
  }
  return merged
}

/** 依次探测常见安装位置的 brain.py */
async function findBrainPy(configured, ctx) {
  if (configured) return existsSync(configured) ? configured : null
  // ① 先看本包自带：插件就在 <包根>/cordis-plugin/lingshu-startup/ 里，
  //    ../../scripts/brain.py 一定和它同包发布。这一条不依赖任何宿主状态，
  //    也不依赖"技能注册表带路径"（v3.53 之前正是缺了这一条：注册 runtime 技能
  //    时没给 resourceBase/path，子插件就永远找不到 brain.py，整条自动注入/
  //    即记即存/天级任务全部静默停摆）。
  for (const p of brainPyCandidates()) {
    if (existsSync(p)) return p
  }
  // ② 再问技能注册表（装了全局技能副本时更准；字段名跨版本不同，逐个试）
  try {
    const registry = ctx?.get?.('skills') ?? ctx?.skills
    let items = registry?.list?.()
    if (items?.then) items = await items
    const hit = Array.isArray(items) ? items.find((s) => s?.name === 'lingshu') : null
    if (hit) {
      const bases = [
        [hit.path, true], [hit.location, true],
        [hit?.resourceBase?.path, false], // DSH 的 runtime 技能可带资源根目录
        [hit.dir, false], [hit.baseDir, false], [hit.directory, false],
      ]
      for (const [raw, isFile] of bases) {
        if (typeof raw !== 'string' || !raw) continue
        const root = isFile ? dirname(raw) : raw
        const p = join(root, 'scripts', 'brain.py')
        if (existsSync(p)) return p
      }
    }
  } catch (e) {
    // 技能注册表探测失败不该静默——留一条日志方便排障（但不在群/会话里打扰）
    try { ctx?.logger?.warn?.('lingshu-startup: 技能注册表探测异常，走环境变量/默认路径兜底', e) } catch {}
  }
  return null
}

/** 有可能藏着 brain.py 的绝对路径清单（纯函数，便于测试与排障打印） */
export function brainPyCandidates() {
  const out = [join(PACKAGE_ROOT, 'scripts', 'brain.py')]
  const envDir = (process.env.LINGSHU_SKILL_DIR || '').trim()
  if (envDir) out.push(join(envDir, 'scripts', 'brain.py'))
  const home = homedir()
  out.push(
    join(home, '.dsh', 'skills', 'lingshu', 'scripts', 'brain.py'),
    join(home, '.trae-cn', 'skills', 'lingshu', 'scripts', 'brain.py'),
  )
  return out
}

/** 有可能可用的 python 可执行文件清单（纯函数，便于测试与排障打印） */
export function pythonCandidates() {
  const home = homedir()
  const out = []
  for (const app of [process.env.APP_DSH, join(home, '.dsh')].filter(Boolean)) {
    out.push(join(app, 'app-runtimes', 'app-primary-runtime', 'dependencies', 'python', 'python.exe'))
    out.push(join(app, 'runtimes', 'app-primary-runtime', 'dependencies', 'python', 'python.exe'))
  }
  // PATH 里的 python.exe / python3.exe（ServBay、Store、conda 等布局都能命中）。
  // 刻意不选 .cmd shim：spawn 走 CreateProcess 不解析 PATHEXT。
  for (const dir of (process.env.PATH || '').split(delimiter)) {
    if (!dir) continue
    out.push(join(dir, 'python.exe'), join(dir, 'python3.exe'))
  }
  out.push(
    join(home, 'AppData', 'Local', 'Programs', 'Python', 'python.exe'),
    'C:\\Python313\\python.exe',
    'C:\\Python312\\python.exe',
    'C:\\Program Files\\Python313\\python.exe',
  )
  return out
}

/**
 * 探测可用的 python.exe。spawn 走 CreateProcess，不解析 PATHEXT——
 * PATH 里只有 python.cmd 的机器上 spawn('python') 直接 ENOENT。
 * 优先级：用户配置 > DSH 自带运行时（确定的 exe）> 常见安装位置 > 系统常见位置。
 * 都没命中返回 null（由调用方走 cmd 兜底）。
 */
function findPythonExe(configured) {
  if (configured) return existsSync(configured) ? configured : null
  for (const p of pythonCandidates()) {
    if (existsSync(p)) return p
  }
  return null
}

/**
 * 跑 brain.py startup，返回注入文本；失败返回 null（绝不抛异常、绝不阻塞会话）。
 * 找不到 python.exe 时退回 ComSpec 让 cmd 解析 PATHEXT（python.cmd 也能跑）。
 */
function runBrainText(pythonExe, pythonCmdFallback, brainPy, extraArgs, timeoutMs, sessionId) {
  // v6.41.53（用户报「多开对话水位检测失误」的根因修复）：
  // Python 侧 `_session_id_env()` 读 DSH_SESSION_ID 来挑**本会话**的
  // `.context-pressure-<sid>.json`；原来 spawn 时只传了 PYTHONIOENCODING，
  // 于是永远取不到 sid → 退回"目录里最新样本" → 多会话并行时读到别人的水位。
  // 这里把当前 agent 的 session id 显式带下去。
  const _sid = String(sessionId ?? '').trim()
  const _extraEnv = _sid ? { DSH_SESSION_ID: _sid } : {}
  return new Promise((resolve) => {
    let settled = false
    const done = (v) => { if (!settled) { settled = true; resolve(v) } }
    const args = [brainPy, ...(extraArgs || [])]
    let child
    try {
      if (pythonExe) {
        child = spawn(pythonExe, args, {
          windowsHide: true,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8', ..._extraEnv },
          // 显式把工作目录挪到用户主目录：绝不继承宿主 cwd。宿主 cwd 若在插件
          // 目录内，Windows 会因"目录被进程占用"拒绝 pnpm 的目录 rename，
          // 导致市场更新（remove+add）报"文件被占用、请退出 DSH"。
          cwd: homedir(),
          // 不用 spawn 的 timeout 选项：它只杀直接子进程，见下方手动兜底说明
        })
      } else {
        // 兜底：让 cmd 去解析 .cmd（/d 关 autorun，/s 规范引号解析，/c 执行后退出）。
        // 注意命令行必须带上 python 命令本身（pythonExe 没找到时用裸 'python'，
        // 由 cmd 按 PATHEXT 解析成 python.cmd）——只拼 brain.py 会依赖 .py 文件关联。
        const comspec = process.env.ComSpec ?? 'cmd.exe'
        const pythonCmd = pythonCmdFallback || 'python'
        const cmdline = [`"${pythonCmd}"`, ...args.map((a) => `"${a}"`)].join(' ')
        child = spawn(comspec, ['/d', '/s', '/c', cmdline], {
          windowsHide: true,
          windowsVerbatimArguments: true, // 命令行已手工加引号，阻止 Node 再转义一层
          env: { ...process.env, PYTHONIOENCODING: 'utf-8', ..._extraEnv },
          cwd: homedir(), // 同上：不把宿主 cwd（可能在插件目录内）占给子进程
        })
      }
    } catch {
      return done(null)
    }
    let out = ''
    child.stdout?.on('data', (d) => { out += d.toString('utf8') })
    child.stderr?.resume() // 必须 drain：traceback 超 64KB 会塞满管道缓冲，子进程写阻塞永不退出
    child.on('error', () => done(null))
    // 手动超时兜底（不靠 spawn 的 timeout 选项，它只杀直接子进程）：
    // taskkill /T /F 杀整棵进程树——cmd 兜底分支里直接子进程是 cmd.exe，
    // 只杀它会留下 python.exe 孙进程残留。
    const killer = setTimeout(() => {
      try {
        if (child.pid) {
          const tk = spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
          tk.on('error', () => {}) // 无 taskkill（非 Windows）时静默，下面还有 child.kill() 托底
        }
      } catch {}
      try { child.kill() } catch {}
      done(null)
    }, timeoutMs + 500)
    killer.unref?.()
    child.on('close', (code) => {
      clearTimeout(killer) // 正常退出清掉兜底定时器，别留着空转
      // 返回码 0=正常注入；10=只读降级注入（照样有效）；2=未初始化（跳过）
      done(code === 0 || code === 10 ? out.trim() : null)
    })
  })
}

// ---------------------------------------------------------------- 自动压缩（v6.41.55）
// 用户问：「能不能让灵枢触发 DSH 的 compaction 来压缩上下文？」
// 答案：能，但不是"注入 /compact 文本"（斜杠命令由 UI 解析，不是消息内容），
// 而是直接调 host 的 compaction 服务：
//   ctx.get("compaction").compactIfNeeded({session, options}, 'pressure', signal)
// 契约来自 cordis_inspect：
//   CompactionAgentContext = { session: Session; options: { provider?, model? } }
//   CompactionTrigger = 'pressure' | 'context-overflow'
//   compactIfNeeded -> CompactionResult | null（无可压缩区间就 null，安全）
// 保守策略：默认关闭、阈值 88%、每会话冷却 5 分钟、任何异常都不冒泡。
const compactCooldown = new Map() // sessionKey -> lastAttemptMs
const COMPACT_MIN_INTERVAL_MS = 5 * 60 * 1000

function maybeAutoCompact(hostCtx, agent, cfg) {
  try {
    if (!cfg.autoCompact) return
    const threshold = Number(cfg.autoCompactPct) > 0 ? Number(cfg.autoCompactPct) : 88
    const session = agent?.session
    if (!session) return
    const key = String(session.id ?? agent?.id ?? 'default')
    const now = Date.now()
    const last = compactCooldown.get(key) || 0
    if (now - last < COMPACT_MIN_INTERVAL_MS) return

    // 先读压力：不够高就不打扰
    let pct = 0
    try {
      const meter = hostCtx.tokenMeter
      if (meter && typeof meter.contextPressure === 'function') {
        const snap = meter.contextPressure(session) || {}
        const pt = Number(snap.pressureTokens) || 0
        const cw = Number(snap.contextWindow) || 0
        if (cw > 0) pct = (pt / cw) * 100
      }
    } catch { return }
    if (!(pct >= threshold)) return

    // 取服务（可选依赖，必须判 undefined）
    let svc = null
    try { svc = hostCtx.get ? hostCtx.get('compaction') : null } catch { svc = null }
    if (!svc || typeof svc.compactIfNeeded !== 'function') {
      try { hostCtx.logger?.debug?.('[lingshu-startup] compaction 服务不可用，跳过自动压缩') } catch {}
      return
    }

    compactCooldown.set(key, now)
    const agentCtx = {
      session,
      options: {
        provider: agent?.options?.provider,
        model: agent?.options?.model,
      },
    }
    const ac = new AbortController()
    // 不 await：压缩是慢操作，绝不能拖住这一步请求
    Promise.resolve()
      .then(() => svc.compactIfNeeded(agentCtx, 'pressure', ac.signal))
      .then((r) => {
        try {
          if (r && r.compactionId) {
            hostCtx.logger?.info?.(
              `[lingshu-startup] 自动压缩完成：水位 ${pct.toFixed(1)}% ≥ ${threshold}%，` +
              `省 ${Number(r.shadowedTokenCount) || 0} token（compactionId=${r.compactionId}）`)
          } else {
            hostCtx.logger?.debug?.(
              `[lingshu-startup] 水位 ${pct.toFixed(1)}% 超阈值但无可压缩区间，跳过`)
          }
        } catch {}
      })
      .catch((e) => {
        try { hostCtx.logger?.warn?.('[lingshu-startup] 自动压缩失败（已忽略）', e) } catch {}
      })
  } catch { /* 绝不冒泡 */ }
}

/**
 * 本轮模式+档位判定：brain.py turn-plan --query-file <tmp> --json
 *
 * 为什么走文件传文本：用户消息里常有中文引号、& | > 等，拼进命令行在
 * cmd 兜底分支就是命令注入（prior 早就踩过同款坑）。
 * 为什么每轮跑：startup 发生在用户说话之前，拿不到任务文本 →
 * auto 模式永远判 human、档位永远 T1（用户实测「你怎么没用档位」的根因）。
 */
function runTurnPlan(pythonExe, pythonCmdFallback, brainPy, text, timeoutMs, sessionId) {
  let qf = ''
  try {
    const dir = join(tmpdir(), 'lingshu-turnplan')
    mkdirSync(dir, { recursive: true })
    qf = join(dir, `q-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}.txt`)
    writeFileSync(qf, String(text || '').slice(0, 4000), 'utf8')
  } catch {
    return Promise.resolve(null)
  }
  return runBrainText(pythonExe, pythonCmdFallback, brainPy,
    ['turn-plan', '--query-file', qf, '--json'],
    timeoutMs, sessionId).then((out) => {
    try { rmSync(qf, { force: true }) } catch {}
    if (!out) return null
    const line = String(out).trim().split('\n').pop()
    try {
      const d = JSON.parse(line)
      return d && d.notice ? d.notice : null
    } catch {
      return null
    }
  }, (e) => {
    try { rmSync(qf, { force: true }) } catch {}
    throw e
  })
}

/**
 * v6.41.63 turn-plan 回归测试纯函数（BUG-01/02 修复的内联逻辑原样抽出，行为不变）。
 * 导出只为可测：测试\tests\test_turn_plan_branch.mjs 直接 import 这三个。
 */
export function tpDedupeKey(agent) {
  return String(agent?.session?.id ?? agent?.session ?? '__noagent__')
}

export function tpDigestOf(text) {
  return createHash('sha256').update(String(text ?? '')).digest('hex').slice(0, 16)
}

export function tpTrimSeen(list) {
  return list.slice(-100)
}

/** 启动注入：brain.py startup --budget N */
function runStartup(pythonExe, pythonCmdFallback, brainPy, budget, timeoutMs, sessionId) {
  return runBrainText(pythonExe, pythonCmdFallback, brainPy,
    ['startup', '--budget', String(budget)], timeoutMs, sessionId)
}

/**
 * 开工前查：brain.py prior --task-file <tmp> --render --budget N
 *
 * 任务文本来自**用户消息**，绝不拼进命令行——用户一句话里带引号/`&`/`|`
 * 在 cmd 兜底分支就是命令注入（lingshu-im 那边踩过同款坑）。这里写临时文件、
 * 只传路径，python 侧读完即删。
 */
function runPrior(pythonExe, pythonCmdFallback, brainPy, taskText, budget, timeoutMs, sessionId) {
  let taskFile = ''
  try {
    const dir = join(tmpdir(), 'lingshu-prior')
    mkdirSync(dir, { recursive: true })
    taskFile = join(dir, `t-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}.txt`)
    writeFileSync(taskFile, String(taskText || '').slice(0, 2000), 'utf8')
  } catch {
    return Promise.resolve(null)
  }
  return runBrainText(pythonExe, pythonCmdFallback, brainPy,
    ['prior', '--task-file', taskFile, '--render', '--budget', String(budget)],
    timeoutMs, sessionId).finally(() => {
    // python 侧正常会删；异常/超时时这里兜底清理，避免临时文件堆积
    try { rmSync(taskFile, { force: true }) } catch {}
  })
}

/** 从 pre-step 决策的 messages 里抽出最后一条用户文本（含多模态里的 text 段）。
 *  LS-112（v5.69）：排除插件注入的用户角色消息！
 *  cron / IM / startup 等灵枢插件注入的消息也带 role='user'，但不代表用户真的
 *  说了话——拿它们去查 prior 会触发无关检索。同时检查 source.name 与 source.kind。 */
export function lastUserText(messages) {
  if (!Array.isArray(messages)) return ''
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    if (!m || m.role !== 'user') continue
    // 插件注入的 user 消息（source.name 或 source.kind 标明来源）跳过
    const srcName = m?.source?.name || ''
    const srcKind = m?.source?.kind || ''
    if (srcName && srcName !== 'user') continue
    if (srcKind && srcKind !== 'user') continue
    const c = m.content
    if (typeof c === 'string') return c.trim()
    if (Array.isArray(c)) {
      const t = c.filter((x) => x && x.type === 'text' && x.text).map((x) => x.text).join('\n')
      if (t.trim()) return t.trim()
    }
  }
  return ''
}

/** 像"要做的事"吗：够长、不是纯问候/确认。避免每轮都白跑一次 python。 */
export function looksLikeTask(text, minChars) {
  const t = String(text || '').trim()
  if (t.length < Math.max(4, Number(minChars) || 12)) return false
  // 纯确认/寒暄短句（"继续""好的""嗯"…）没有检索价值
  if (/^(继续|好的?|嗯+|行|可以|收到|谢谢|ok|okay|yes|no|继续吧|接着来)[。！!.\s]*$/i.test(t)) return false
  return true
}

export function apply(ctx, config) {
  // v3.23：重复挂载守卫。profile 同时启用独立包与根包时，同一进程会出现两份 startup，
  // 每会话注入两遍人格/记忆（白烧 ~3k token，且两份可能来自不同版本引擎）。
  if (globalThis.__lingshuStartupApplied) {
    try { ctx.logger?.warn?.('lingshu-startup: 已有一份灵枢 startup 在运行，跳过重复挂载') } catch {}
    return
  }
  globalThis.__lingshuStartupApplied = true
  const cfg = mergeConfig(config)
  // pending：agent -> 注入文本。agent/created 只负责把文本存进来，
  // 真正投递在 agent/pre-step 里做（见下）。
  const pending = new Map()
  // v3.59：每个 agent 已注入过的内容指纹（sha256 前 16 位）。
  // 解决同一对话里注入第二份一模一样内容——resume、agent 重建、
  // 宿主重复派发 agent/created 都可能触发重注入。同一份内容只进一次上下文，
  // 这也正是提示词缓存友好的做法（只在末尾追加、不重复历史）。
  const injectedDigests = new Map()
  // P9 #61：每个 agent 已查过「开工前」的用户消息指纹（sha256 前 16 位）。
  // 同一条消息只查一次，避免模型多步工具调用时反复触发 python 子进程。
  const priorDigests = new Map()
  // v6.41.63（BUG-02 修复）：每轮模式/档位判定的**独立**去重表（agent -> Set）。
  // 不再借用 prior 的 seen 集合：priorAuto 的开关、退避、冷却只影响 prior 自己，
  // 判档是独立每轮功能，不能被它们的失败状态绑住。
  const tpDigests = new Map()
  // #45：digest -> 上次查询时间（毫秒）
  let priorCooldown = new Map()
  // RESILIENCE（v5.48）：prior 连续失败退避 + 压力采样节流器
  const priorBackoff = createPriorBackoff()
  const pressureThrottle = createPressureThrottle()
  // 配置类失败只告警一次：静默吞掉配置错误会让插件"看似在工作、实际没注入"
  let warnedOnce = false

  ctx.on('agent/created', async (payload) => {
    try { // 顶层兜底：serial 监听器 reject 会回滚会话创建，这里绝不允许冒泡
      const { agent, source } = payload || {}
      if (!agent) return
      // 白名单：只有新开会话（startup）与续聊（resume）注入；
      // clear / compact 是同会话上下文重建，重复注入只会浪费 token。
      if (source !== 'startup' && source !== 'resume') return
      if (source === 'resume' && !cfg.injectResume) return
      if (pending.has(agent)) return
      // P9 #57 + v5.36：startup 时先试采一次 tokenMeter。
      // v5.37 改：不再清空旧样本。原因：新会话首轮 tokenMeter 往往还没 usage（还没发 API），
      // 之前清空导致 Python 只能显示"未知 + 上次 47%（17.5h 前）"——用户看不到任何有用数字。
      // 现在改成：采到了新数据就覆盖，采不到就保留旧样本；Python 侧 `_water_level()` 会按
      // ts 判定 stale（超 4h 标"上次会话"），所以不会误报为"本会话实测"。

      const brainPy = await findBrainPy(cfg.brainPy, ctx)
      if (!brainPy) {
        // 静默失败必须有痕迹：doctor / 面板 / 手工排障都读这个文件
        writeDiag('brainPy-not-found', {
          tried: brainPyCandidates(),
          packageRoot: PACKAGE_ROOT,
          configured: cfg.brainPy || null,
        })
        if (!warnedOnce) { warnedOnce = true; try { ctx.logger?.warn?.('lingshu-startup: 未找到 brain.py（未安装灵枢？），跳过注入') } catch {} }
        return
      }
      const pythonExe = findPythonExe(cfg.python)
      // v3.59：resume 走极简版预算——历史里已有完整记忆块，不必再来一份
      const budget = source === 'resume'
        ? (Number(cfg.resumeBudget) > 0 ? Number(cfg.resumeBudget) : cfg.budget)
        : cfg.budget
      // v6.41.53：把当前会话 id 传下去，让 Python 读**本会话**的压力样本
      const sessionId = agent?.session?.id ?? agent?.session ?? ''
      const text = await runStartup(pythonExe, cfg.python, brainPy, budget, cfg.timeoutMs, sessionId)
      if (!text) {
        writeDiag('startup-no-output', {
          brainPy,
          pythonExe: pythonExe || null,
          pythonConfigured: cfg.python || null,
          pythonTried: pythonCandidates().slice(0, 12),
        })
        if (!warnedOnce) { warnedOnce = true; try { ctx.logger?.warn?.('lingshu-startup: brain.py startup 未产出注入文本（python 不在/超时/未初始化），跳过注入') } catch {} }
        return
      }
      // 成功时清掉上一次的失败痕迹，避免旧 diag 一直误导排障
      try {
        const base = process.env.APP_DSH || join(homedir(), '.dsh')
        rmSync(join(base, 'lingshu-diag.json'), { force: true })
      } catch {}
      // v3.59：内容指纹去重——同一份文本在同一 agent 只注入一次。
      // 场景：resume、agent 重建、宿主重复派发 agent/created。不加这道闸，
      // 同一个对话里会出现两份一样的记忆块（实测 1214 tokens x 2），
      // 既费 token 又让提示词缓存从重复处开始失效。
      const digest = createHash('sha256').update(text).digest('hex').slice(0, 16)
      let seen = injectedDigests.get(agent)
      if (seen === undefined) {
        seen = new Set()
        injectedDigests.set(agent, seen)
      }
      if (seen.has(digest)) {
        // 已经注入过一模一样的内容：直接跳过，不占上下文（也算成功，清掉旧 diag）
        return
      }
      seen.add(digest)
      // 只存不投递：send/inject 走 inbox 都有生命周期坑（实测坐实），真正进模型
      // 上下文要在 agent/pre-step 里追加 messages（见下）。
      pending.set(agent, text)
    } catch (e) {
      // 任何意外都不能让监听器 reject（agent/created 失败会回滚会话创建）
      try { ctx.logger?.warn?.('lingshu-startup: 未捕获异常', e) } catch {}
    }
  })

  // 每步构建 messages 之后、发起请求之前：把注入文本追加进这批 messages。
  // 这条通道不排队、不经过 inbox 消费逻辑——enter 分支的 messages 就是模型看到的。
  ctx.on('agent/pre-step', async (payload, next) => {
    try {
      // 先 await next()：让其他（wrapping）监听器先改完，保住它们的
      // startsRequestSeries / batch 语义，再在结果上追加。
      const decision = await next()
      // v3.86：每轮请求前采一次 DSH 的准确 token 压力（ctx.tokenMeter），
      // 写 HOME/.context-pressure.json 给 brain.py 读。必须在决策之后也不影响
      // 注入语义；采集器自身吞掉所有异常，绝不让 pre-step 冒泡。
      // RESILIENCE（v5.48）：节流到 30s 一次——密集对话下每步都读 tokenMeter+写盘
      // 纯属浪费，30s 的压力读数对水位判断足够新鲜（借鉴 zep 增量更新）。
      try {
        const { agent: pa } = payload || {}
        if (pa) {
          const key = pa.id || pa.name || 'default'
          if (pressureThrottle.shouldSample(key)) sampleContextPressure(ctx, pa)
          // v6.41.55（用户要求）：水位过高时**灵枢主动触发 DSH 的 compaction**。
          // 默认关闭（cfg.autoCompact），阈值 cfg.autoCompactPct（默认 88）。
          // 走 compactIfNeeded + 'pressure' = DSH 自己的自动压缩路径，安全。
          maybeAutoCompact(ctx, pa, cfg)
        }
      } catch { /* 采集失败不影响请求/注入 */ }
      if (!decision || decision.kind !== 'enter') return decision
      const { agent } = payload || {}
      // v5.34：上下文折叠（默认关闭）。把账本里生效中的整轮换成摘要。
      // 只按消息 id 匹配、只改 decision.messages；任何异常吞掉，不影响本轮。
      if (cfg.contextFold) {
        try {
          const r = applyFolds(decision, Number(cfg.contextFoldMaxChars) || 1600)
          if (r && r.changed) {
            try { ctx.logger?.debug?.(`[lingshu-startup] 折叠 ${r.folded} 轮`) } catch {}
          }
        } catch { /* 折叠失败照常发请求 */ }
      }
      // TIME-CTX（v5.47）：把历史轮次的 time-context 时间戳消息归并成一条占位。
      // 每轮一条 ~200-400 字符的时间戳，长会话积到 100+ 条 = 数千 token 死重，
      // 且逐条不同的时间戳打断 KV 前缀缓存。默认开（timeCtxFold !== false）。
      if (cfg.timeCtxFold !== false) {
        try {
          const _curTurn = decision?.messages?.reduce((mx, m) => {
            const t = m?.data?.turn ?? m?.turn
            return typeof t === 'number' && t > mx ? t : mx
          }, 0) || undefined
          const r = foldTimeContext(decision, _curTurn)
          if (r && r.changed) {
            try { ctx.logger?.debug?.(`[lingshu-startup] 归并历史时间戳 ${r.folded} 条（省 ${r.savedChars || 0} 字符）`) } catch {}
          }
        } catch { /* 失败照常发请求 */ }
      }
      const extra = []
      // ① 启动注入（每次会话一次）
      const text = agent && pending.get(agent)
      if (text) {
        pending.delete(agent) // 只注入一次：不删的话每条 pre-step 都会重复塞
        extra.push(text)
      }
      // ②③ 共用：一次性定位 brain.py / python.exe。
      // BUG-01 修复：原来 brainPy/pythonExe 用 const 声明在 `if (!seen.has(dig))`
      // 块内，turn-plan 的调用却在块外 → 必现 ReferenceError，又被空 catch 静默
      // 吞掉 → 每轮模式/档位判定从未真正执行过。声明提升到同一作用域共用。
      let brainPy = null
      let pythonExe = null
      try {
        brainPy = await findBrainPy(cfg.brainPy, ctx)
        pythonExe = findPythonExe(cfg.python)
      } catch { /* 留空，②③各自兜底 */ }
      const userText = lastUserText(decision.messages)
      // ② 开工前查（P9 #61）：每轮首个 pre-step 抽用户消息 → prior → 命中才注入。
      // 同一条消息只查一次（digest 去重）；查不到就不注入，避免白占上下文。
      // RESILIENCE（v5.48）：prior 连续失败退避——宿主高负载/Python 异常时子进程
      // 连续超时，每次白付 6s 还拖慢请求；连续 3 次失败退避 10 分钟静默跳过。
      // BUG-02 修复：priorAuto/退避/冷却只影响 prior 自己，不再绑住 ③ 的判档。
      if (cfg.priorAuto && agent) {
        try {
          if (priorBackoff.blocked()) {
            try { ctx.logger?.debug?.('[lingshu-startup] prior 退避窗口内，跳过') } catch {}
          } else if (looksLikeTask(userText, cfg.priorMinChars)) {
              const dig = createHash('sha256').update(userText).digest('hex').slice(0, 16)
              let seen = priorDigests.get(agent)
              if (seen === undefined) {
                seen = new Set()
                priorDigests.set(agent, seen)
              }
              // LS2-141（v5.92）：单回合多轮次进程内短效缓存——同一 digest 在
              // 60 秒内的重复查询直接复用上次结果（命中时），不再起子进程。
              if (!seen.has(dig)) {
                // #45：同一 digest 的 prior 查询冷却（缓存守卫代理）。
                // 为什么：每轮都查 prior 会让'稳定前缀'反复变化，宿主缓存命中率下降；
                // 而我们拿不到命中率信号，只能用'刚查过就别再查'来降频。
                // BUG-06 修复：冷却只跳过这一次 prior 查询（cdHit 标志），
                // 不再提前 return——原提前返回会把 ① 已取出的 startup 注入文本丢掉。
                const _cd = Number(cfg.priorCooldownSec || 0) * 1000
                let cdHit = false
                if (_cd > 0) {
                  const _last = priorCooldown.get(dig) || 0
                  if (Date.now() - _last < _cd) cdHit = true
                  else {
                    priorCooldown.set(dig, Date.now())
                    if (priorCooldown.size > 200) {
                      const _keep = [...priorCooldown.entries()].slice(-100)
                      priorCooldown = new Map(_keep)
                    }
                  }
                }
                if (!cdHit) {
                  seen.add(dig)
                  if (seen.size > 200) {   // 防长会话无限增长
                    const keep = [...seen].slice(-100)
                    priorDigests.set(agent, new Set(keep))
                  }
                  const block = brainPy
                    ? await runPrior(pythonExe, cfg.python, brainPy, userText,
                      cfg.priorBudget, cfg.priorTimeoutMs)
                    : null
                  if (block) { extra.push(block); priorBackoff.success() }
                  else if (brainPy) priorBackoff.fail()   // 跑了但没产出 = 视为一次失败信号
                }
              }
            }
        } catch (e) {
          priorBackoff.fail()   // 异常也算失败信号（含子进程超时）
          try { ctx.logger?.debug?.('[lingshu-startup] prior 失败计入退避', e) } catch {}
        }
      }
      // ③ v6.41.63（用户要求）：**本轮模式+档位判定**。
      // 不管 prior 是否命中都要做：模式/档位是每轮都要对的（auto 模式下
      // startup 拿不到任务文本，只能在这里判）。每条消息只判一次。
      // BUG-01/02 修复：独立分支 + 独立去重表（tpDigests），不绑 priorAuto/
      // 退避/冷却；判定失败留 debug 日志，不再空 catch 静默吞掉。
      if (userText && brainPy) {
        try {
          const tpKey = tpDedupeKey(agent)
          let tseen = tpDigests.get(tpKey)
          if (tseen === undefined) {
            tseen = new Set()
            tpDigests.set(tpKey, tseen)
          }
          const tpDig = tpDigestOf(userText)
          if (!tseen.has(tpDig)) {
            tseen.add(tpDig)
            if (tseen.size > 200) {   // 防长会话无限增长
              const keep = tpTrimSeen([...tseen])
              tpDigests.set(tpKey, new Set(keep))
            }
            const tp = await runTurnPlan(
              pythonExe, cfg.python, brainPy, userText,
              Math.max(4000, Number(cfg.timeoutMs) || 3000), tpKey)
            if (tp) extra.push(tp)
          }
        } catch (e) {
          // BUG-01 修复：判定失败必须留痕（debug），不能继续静默吞掉
          try { ctx.logger?.debug?.('[lingshu-startup] turn-plan 判定失败（本轮照常）', e) } catch {}
        }
      }
      if (!extra.length) return decision
      return {
        ...decision,
        messages: [
          ...decision.messages,
          ...extra.map((t) => ({
            id: randomUUID(),
            role: 'user',
            content: [{ type: 'text', text: t }],
            // v3.59：用自己的 source.name，别和 cron 的 'lingshu-cron' 撞。
            // 撞了会被 cron 的 pruneInjected 当成本插件自己的旧提醒删掉。
            source: { kind: 'skill-invocation', name: INJECT_SOURCE, form: 'instructions' },
          })),
        ],
      }
    } catch (e) {
      try { ctx.logger?.warn?.('lingshu-startup: pre-step 注入失败', e) } catch {}
      // next() 可能已经跑过，无法安全重放；异常只能吞掉，不能冒泡
    }
  })
}
