// 灵枢 · 例行维护调度插件（lingshu-cron）
//
// 设计思想：灵枢的例行维护（做梦、每日整理、备份、冲突检测、用量上报、技能自检）
// 原本压在"模型自觉"上——模型记不住就不做。本插件把调度搬进 APP：
// 模型只负责内容（记什么、想什么），维护归插件。
//
// 三条铁律（对齐 turn-stopping / pre-step 的真实语义）：
// 1. 绝不 await：agent/turn-stopping 是串行事件，await 长任务会拖住回合关闭。
//    所有任务 fire-and-forget，失败静默吞掉。
// 2. 防并发：running Set 挡住同一任务重入（用户连发消息时事件密集触发）。
// 3. 状态落盘：状态文件放 APP profile 目录（不碰 ~/.brain-memory），
//    否则每次重启 daily/backup 都会重跑。临时文件 + rename 原子写。
//
// 数据安全：本插件只调用灵枢 CLI 的只读/自维护命令，不改任何会话上下文；
// 注入类（review / check-context）默认也开启，但只在有内容时注入一次，
// 且可整体关闭（injectReview / waterGuard = false）——
// 保证不影响"人格/记忆/灵魂 + AI 自主自动化"的主功能。
//
// 水位自动执行（v3.44，影子模式 + 显式同意，隐私默认安全）：
// 75% 做梦 / 90% 封存过去靠"模型自觉"，现在可由 config.json 的 water 段自动执行，
// 但默认全关：autoDream/autoCapture 及其 consent 都缺省 false，shadow 缺省 true；
// shadow=true 只记"本来会做什么"，真执行必须 autoXxx && autoXxxConsent 同真且
// shadow=false。90% 的 capture 永不自动执行（插件拿不到会话原文，绝不自己拼），
// 只记一条待人工确认的逃生建议并在会话里提醒一次。详见下方 WATER 段注释。

import { spawn, spawnSync } from 'node:child_process'
import { appendFileSync, existsSync, mkdirSync, readFileSync, readdirSync, renameSync, statSync, writeFileSync, rmSync } from 'node:fs'
import { homedir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
// v6.29.2：面板服务托管——DSH 起来时后台拉面板，DSH 退时跟着退（桌面快捷方式老路不变）
// v6.29.3：+ 看门狗——托管面板中途死了自动重拉，DSH 运行期间面板永远可用
import { ensurePanelService, startPanelWatchdog, stopPanelService } from '../panel-host.js'

export const name = 'dsh-lingshu-cron'

// 本插件文件在 <包根>/cordis-plugin/lingshu-cron/plugin.js → 上两级是包根
const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))
const PACKAGE_ROOT = join(PLUGIN_DIR, '..', '..')

const DEFAULTS = {
  brainPy: '',            // brain.py 绝对路径；留空自动探测（与 lingshu-startup 同一套逻辑）
  python: '',             // python.exe 绝对路径；留空自动探测（spawn 不解析 PATHEXT）
  // LS3-260：面板端口兜底值。真正优先级见 panelPortResolved()：
  // config.json 的 panel_port（面板设置页写这里）> 本插件配置 > 8765。
  panelPort: 8765,
  timeoutMs: 120000,      // 后台任务子进程超时（做梦/备份可能慢，2 分钟兜底）
  dreamTurns: 8,          // 每 N 轮触发 dream --auto
  extractTurns: 4,        // 每 N 轮把攒下的对话文本静默 extract（即记即存）
  extractMinChars: 80,    // 攒的文本短于该值不触发（惊异门控在 brain.py extract 里有第二道）
  selfReviewDays: 3,      // 每 N 天触发 skill self-review
  // P11：备份改按小时（原来 days:1 只在当天第一次回合跑，之后十几小时裸奔）
  backupIntervalHours: 6,
  // LS3-260：变更量驱动备份的阈值（增量 ≥ 它就补一次）。面板写 config.json 的
  // backup_min_new_records 优先，这里只是插件配置兜底；0 = 只看时间间隔。
  backupMinNewRecords: 50,
  // P11：自动更新检查间隔（真正的开关在 ~/.brain-memory/config.json 的 auto_update）
  autoUpdateIntervalHours: 24,
  runUsage: true,         // 每轮 turn-stopping 静默跑 usage --reply
  injectReview: true,     // review 有 pending 时注入提醒（每会话一次，见 reviewNotice*）
  reviewNoticeMin: 5,     // v3.57：待审条数达到这个数才提醒（零星一两条不打扰）
  reviewNoticeOnce: true, // v3.57：每会话最多提醒一次（false = 每次都提，旧行为）
  waterGuard: true,       // 水位守卫：pre-step 估真实水位，首次跨 60/75/90 各注一条提醒（v3.01）
  charsPerToken: 2,       // 中文语境 token 估算：约 2 字符 ≈ 1 token（v3.23 从 3 下调，避免低估）
  systemOverheadTokens: 18000, // system prompt + 工具 schema 的固定开销（不进 messages，v3.23）
  contextLimit: 131072,   // 模型上下文窗口 token 数（估算分母；宿主给 usage 时用宿主值）
  waterCheckTurns: 10,    // 每 N 轮做一次「软自检」：估算没到阈值也提醒 AI 自查（v3.23）
  // ── v6.29.0（LS3-215）长上下文退化防线 ──────────────────────────────
  // 早期预警线（%）。为什么要在 45% 就说话：实测"后半段反复重复"并不是快到窗口上限
  // 才出现——长上下文本身就抬高了重复概率（上下文里的重复模式会把同 token 概率推高，
  // induction head 锁到短后缀后自激）。等到 90% 才喊停，模型已经在复读了。
  // 45% 起只追加**一行行为约束**（控长度/先结论/禁复读/拆段），不是命令式压缩。
  waterEarly: 45,
  // 回复预算（字符）：只在 pct ≥ waterEarly 时随提醒下发；低于该线完全不注入。
  replyBudgetChars: 600,
  // 退化自愈：检测上一条 assistant 回复是否已陷入重复，命中就注入纠正指令（默认开）。
  // 纯本地字符串统计，不发网络、不写库；每会话最多 3 次，防自己变成噪音源。
  loopGuard: true,
  reviewCacheMs: 30000,   // review --json 结果缓存时长（pre-step 每步都跑，别真跑）
  pruneInjected: false,   // v3.59：默认**不清理**已注入的旧消息。
                          // 为什么反过来了：提示词缓存从请求开头逐项匹配，删掉历史中段的
                          // 一条消息等于**改写前缀**——从该处往后全部无法复用缓存，新模型还会
                          // 丢弃变更点之后的推理项（OpenAI《保持前缀不变》）。所以"删旧消息省
                          // token"是净亏。只在压缩/上下文重建后由宿主清一次才划算。
                          // 想恢复旧行为：config 里设 pruneInjected: true。
                          // （原文已被 extract 封存海马体，清掉 = 归档后遗忘，不丢信息）
}

// 本插件注入消息的 source.name：**故意与 startup 的 'lingshu-startup' 区分开**。
// 原来两个子插件都用 'lingshu'，于是 cron 的 pruneInjected 会把 startup 注入的
// 人格/记忆块一起删掉（谁先跑谁赢）。lingshu-im 早就因为同一个坑改用了
// 'lingshu-im'（见其 plugin.js 注释），这里补齐。
const INJECT_SOURCE = 'lingshu-cron'

/** 灵枢家族所有注入消息的 source.name——水位估算要排除它们，只看真实对话。 */
const LINGSHU_SOURCES = new Set(['lingshu', 'lingshu-cron', 'lingshu-startup', 'lingshu-im'])

/** 合并用户配置与默认值 */
// v6.41.25（LS3-256 修「设置项半空转」）：**让面板的设置真正生效**。
// 问题：面板「自动备份间隔」「检查更新间隔」写的是 ~/.brain-memory/config.json
// 的 snake_case 键（backup_interval_hours / auto_update_interval_hours），
// 而本插件读的是**插件自己的配置**（cfg.backupIntervalHours，默认 6）。
// 两套存储 → 用户在面板改了什么都不生效（实测确认）。
// 现在：面板值优先，插件配置作兜底。读不到就按原行为（fail-open，绝不阻塞）。
/**
 * 会话 id → 压力样本文件名的那段。**必须与 context-pressure.js 的 pressureSid 逐位等价**。
 * v6.41.62：cron 原来用 `slice(-40)`，而采集器 v6.40.1 已改成「前16字符 + FNV-1a」，
 * 两者不一致 → 读不到本会话样本 → 退回「扫目录取最新」→ 拿到别人的水位（实测报 9%）。
 */
function pressureSid(sessionId) {
  const raw = String(sessionId ?? 'default').replace(/[^a-zA-Z0-9_-]/g, '_')
  if (raw.length <= 40) return raw
  let h = 0x811c9dc5
  for (let i = 0; i < raw.length; i++) {
    h ^= raw.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return `${raw.slice(0, 16)}_${h.toString(16)}`
}

function readBrainConfigJson(brainPy) {
  try {
    // brain.py 在 <包根>/scripts/brain.py → 数据目录在 ~/.brain-memory
    // 但 --home / BRAIN_MEMORY_HOME 可能改过，所以优先用环境变量
    const envHome = process.env.BRAIN_MEMORY_HOME
    const homeDir = envHome || join(process.env.USERPROFILE || process.env.HOME || '', '.brain-memory')
    const cfgPath = join(homeDir, 'config.json')
    if (!existsSync(cfgPath)) return {}
    return JSON.parse(readFileSync(cfgPath, 'utf-8'))
  } catch {
    return {}
  }
}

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

/**
 * 面板的**真实端口**（LS3-260）。
 *
 * 问题：看门狗/托管原来只用 `cfg.panelPort || 8765`（插件配置），而面板
 * 真实端口来自 `~/.brain-memory/config.json` 的 `panel_port`（设置页就写这里，
 * panel_server.py 也按它 bind）。两套来源 → 用户把端口从 8765 改成别的值后，
 * 面板在新端口起来了，看门狗却永远探 8765：探不到 → 反复重拉子进程。
 *
 * 现在：config.json 的 panel_port 优先（面板改了就生效），插件配置次之，最后 8765。
 * 任何一步读失败都 fail-open 到下一个候选，绝不抛异常。
 */
export function panelPortResolved(pluginPort) {
  try {
    const cfg = readBrainConfigJson()
    const v = Number(cfg.panel_port)
    if (Number.isFinite(v) && v >= 1 && v <= 65535) return v
  } catch {}
  const p = Number(pluginPort)
  if (Number.isFinite(p) && p >= 1 && p <= 65535) return p
  return 8765
}

// ── backup_min_new_records 的记录数统计 + 纯判定（LS3-260）──────────────────
// 记录数口径**与 _backup_manifest.json 的 counts 完全一致**：7 个主 jsonl +
// 归档分片（self_model_archive_*.jsonl / audit_archive_*.jsonl）的非空行。
// 为什么必须带上分片：归档会把行从主文件"搬"进分片，只数主文件的话，
// "写了 100 条又归档了 100 条旧记录"的增量会算成 0，阈值永远触发不了。
export const REC_FILES = ['hippocampus.jsonl', 'cortex.jsonl', 'dust.jsonl',
  'archive.jsonl', 'knowledge.jsonl', 'notes.jsonl', 'emotions.jsonl']
export const REC_COUNT_TTL_MS = 10 * 60 * 1000      // 统计有 IO 成本：10 分钟内复用，别每回合全库扫
export const REC_MIN_NEW_RETRY_MS = 30 * 60 * 1000 // 增量触发也限流，防备份持续失败时每回合拉子进程
let _recCountCache = { at: 0, count: 0 }

function _countJsonlLines(p) {
  try {
    let k = 0
    for (const ln of readFileSync(p, 'utf8').split('\n')) if (ln.trim()) k += 1
    return k
  } catch { return 0 }
}

/** 当前库的记录总数（带 10 分钟缓存；force=true 强制重算，备份成功后用）。 */
export function currentRecordCount(force = false, homeOverride) {
  const now = Date.now()
  if (!force && _recCountCache.at && now - _recCountCache.at < REC_COUNT_TTL_MS) {
    return _recCountCache.count
  }
  let total = 0
  try {
    const home = homeOverride || memoryHome()
    for (const name of REC_FILES) {
      const p = join(home, name)
      if (existsSync(p)) total += _countJsonlLines(p)
    }
    try {
      for (const f of readdirSync(home)) {
        if (!f.endsWith('.jsonl')) continue
        if (!f.startsWith('self_model_archive_') && !f.startsWith('audit_archive_')) continue
        total += _countJsonlLines(join(home, f))
      }
    } catch {}
  } catch {}
  _recCountCache = { at: now, count: total }
  return total
}

/**
 * 纯函数（便于单测）：增量备份的三态判定，无 IO 无副作用。
 *   'init' 基线未知（首次启用/老版本升级）→ 调用方记基线、不备份
 *   'fire' 自基线以来增量 ≥ 阈值，且不在限流期 → 补一次备份
 *   'wait' 还没到（未达阈值 / 阈值<=0 / 处于 30 分钟限流期）
 */
export function backupDecision({ cur, base, threshold, lastTryAt = 0, now = Date.now() } = {}) {
  if (typeof base !== 'number' || !Number.isFinite(base)) return 'init'
  if (!(Number(threshold) > 0)) return 'wait'
  if (typeof cur !== 'number' || !Number.isFinite(cur)) return 'wait'
  if (lastTryAt && now - Number(lastTryAt) < REC_MIN_NEW_RETRY_MS) return 'wait'
  return (cur - base) >= Number(threshold) ? 'fire' : 'wait'
}

/**
 * 增量阈值的来源优先级（与 backup_interval_hours 同套路，LS3-260）：
 * config.json 的 backup_min_new_records（面板设置页写这里）> 插件配置 > 50。
 * 0 是合法值（=只看时间间隔），所以判 `>= 0` 而不是 `> 0`。
 */
export function resolveBackupMinNew(pluginValue) {
  try {
    const cfg = readBrainConfigJson()
    const v = Number(cfg.backup_min_new_records)
    if (Number.isFinite(v) && v >= 0) return v
  } catch {}
  const p = Number(pluginValue)
  return (Number.isFinite(p) && p >= 0) ? p : 50
}

// ---------------------------------------------------------------- 探测（照抄 lingshu-startup 已验证方案）

async function findBrainPy(configured, ctx) {
  if (configured) return existsSync(configured) ? configured : null
  // ① 本包自带优先：../../scripts/brain.py 与插件同包发布，不依赖宿主状态
  //    （v3.53 之前缺这一条 → 注册 runtime 技能时没给 resourceBase/path，
  //     注册表查不到路径，即记即存与天级任务就静默停摆、days 永远不推进）
  for (const p of brainPyCandidates()) {
    if (existsSync(p)) return p
  }
  // ② 技能注册表（装了全局技能副本时更准；字段名跨版本不同，逐个试）
  try {
    const registry = ctx?.get?.('skills') ?? ctx?.skills
    let items = registry?.list?.()
    if (items?.then) items = await items
    const hit = Array.isArray(items) ? items.find((s) => s?.name === 'lingshu') : null
    if (hit) {
      const bases = [
        [hit.path, true], [hit.location, true],
        [hit?.resourceBase?.path, false],
        [hit.dir, false], [hit.baseDir, false], [hit.directory, false],
      ]
      for (const [raw, isFile] of bases) {
        if (typeof raw !== 'string' || !raw) continue
        const root = isFile ? dirname(raw) : raw
        const p = join(root, 'scripts', 'brain.py')
        if (existsSync(p)) return p
      }
    }
  } catch {}
  return null
}

/** 有可能藏着 brain.py 的绝对路径清单（纯函数，测试与排障共用） */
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

/** 有可能可用的 python 可执行文件清单（纯函数，测试与排障共用） */
export function pythonCandidates() {
  const home = homedir()
  const out = []
  for (const app of [process.env.APP_DSH, join(home, '.dsh')].filter(Boolean)) {
    out.push(join(app, 'app-runtimes', 'app-primary-runtime', 'dependencies', 'python', 'python.exe'))
    out.push(join(app, 'runtimes', 'app-primary-runtime', 'dependencies', 'python', 'python.exe'))
  }
  // PATH 上的 python.exe / python3.exe（ServBay、Store、conda 等都能命中）。
  // 不选 .cmd shim：spawn 走 CreateProcess，不解析 PATHEXT。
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

/** 静默失败留痕：写 ~/.dsh/lingshu-diag.json（doctor / 排障读它） */
export function writeDiag(kind, detail) {
  try {
    const base = process.env.APP_DSH || join(homedir(), '.dsh')
    const payload = {
      ts: new Date().toISOString(),
      plugin: 'lingshu-cron',
      kind,
      detail: detail && typeof detail === 'object' ? detail : { message: String(detail ?? '') },
    }
    writeFileSync(join(base, 'lingshu-diag.json'), JSON.stringify(payload, null, 2), 'utf8')
  } catch {}
}

/**
 * 天级任务失败留痕（P6 #49）：写数据目录 lingshu.log，格式与 Python 的
 * core.log_event 一致（JSONL: {ts秒, kind, level, msg, ...}）。
 * 原来 fire() 失败只记 state.retries、不写日志——doctor 报"补跑失败：backup"
 * 时日志里 grep 不到任何线索，用户无法排查。失败必须可追溯。
 */
function logTaskFailure(taskId, detail) {
  try {
    const dir = memoryHome()
    mkdirSync(dir, { recursive: true })
    const row = {
      ts: Math.floor(Date.now() / 1000),
      kind: 'cron-task',
      level: 'error',
      msg: `天级任务 ${taskId} 执行失败：${String(detail || '未知原因').slice(0, 400)}`,
    }
    appendFileSync(join(dir, 'lingshu.log'), JSON.stringify(row) + '\n', 'utf8')
  } catch {}
}

// ---- B5：宿主心跳 ----
// 为什么需要：灵枢的所有定时任务都跑在宿主进程里，**宿主挂掉时它们一起死**，
// 于是"插件装着但不动"没有任何声音（v3.53 事故：全停 6 小时 doctor 仍全绿）。
// 这里每个回合落一次心跳；宿主外部的 `python scripts/brain.py watchdog --check`
// （可挂 Windows 任务计划）读它判断存活，只告警、不尝试自启。
function beatHost() {
  try {
    const dir = memoryHome()
    mkdirSync(dir, { recursive: true })
    writeFileSync(
      join(dir, '.host-heartbeat.json'),
      JSON.stringify({ ts: Math.floor(Date.now() / 1000), pid: process.pid,
                       iso: new Date().toISOString() }) + '\n',
      'utf8',
    )
  } catch { /* 心跳失败绝不影响回合 */ }
}

function findPythonExe(configured) {
  if (configured) return existsSync(configured) ? configured : null
  for (const p of pythonCandidates()) {
    if (existsSync(p)) return p
  }
  return null
}

// ---------------------------------------------------------------- 状态落盘（APP profile 目录，不碰 ~/.brain-memory）

function statePath() {
  const base = process.env.APP_DSH || join(homedir(), '.dsh')
  return join(base, 'lingshu-cron-state.json')
}

function loadState(path) {
  try {
    const raw = readFileSync(path, 'utf8')
    const obj = JSON.parse(raw)
    return obj && typeof obj === 'object' ? obj : {}
  } catch {
    return {}
  }
}

function saveState(path, state) {
  // LS-111（v5.69）：cron 状态真正原子保存——不得先删除旧状态！
  // 旧实现在 rename 前先 rmSync(path)：若 rename 失败或进程崩溃，
  // 旧状态已被删除 → 下次启动 turns/days 全丢，daily/backup 全部重跑。
  // 同目录 rename 本身就是原子的（Windows/POSIX 语义），无需先删旧文件。
  try {
    mkdirSync(dirname(path), { recursive: true })
    const tmp = `${path}.${randomUUID()}.tmp`
    writeFileSync(tmp, JSON.stringify(state, null, 2), 'utf8')
    renameSync(tmp, path) // 同目录 rename 原子替换；失败时旧状态原样保留
  } catch {}
}

// ⚠ 必须用**本地**日期，不能用 toISOString()（那是 UTC）。
// Python 侧 daily / fmt_date / doctor 的 date.today() 全是本地日期；
// 东八区 00:00-08:00 之间两者差一天 → days 型任务（daily/conflicts/drift/
// autoarchive）早上会多跑一遍，doctor 的"最落后 N 天"也算错（审计 plugin.js:229）。
const todayStr = () => {
  const d = new Date()
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

/** agent 的稳定标识（用于状态落盘）：拿不到稳定 id 就返回 null（仅内存计数）。 */
function agentKey(agent) {
  const k = agent?.id ?? agent?.agentId ?? agent?.sessionId ?? agent?.session?.id
  return typeof k === 'string' && k ? k : null
}

function dueByDays(task, state) {
  const last = state?.days?.[task.id]
  // LS-103（v5.69）：让 `selfReviewDays` 真正控制间隔！
  // 旧实现只比较"上次执行日 != 今天"——days:N 配 3 天时仍然每天执行。
  // 现在按 task.days 计算真实到期时间：last 日期 + N 天后才算 due。
  const n = Number(task.days) || 1
  if (!last) return true
  if (last === todayStr()) return false
  // 解析本地日期（YYYY-MM-DD），加 N 天与今天比较
  const parts = String(last).split('-').map(Number)
  if (parts.length !== 3 || parts.some(Number.isNaN)) return true
  const lastMs = new Date(parts[0], parts[1] - 1, parts[2]).getTime()
  const due = lastMs + n * 86400 * 1000
  return Date.now() >= due
}

// 按小时间隔判定（P11 #72）。备份原来用 days:1 —— 只在"当天第一次回合"跑一次，
// 之后十几小时的写入完全裸奔（实测缺 17%）。改小时驱动后可按 config 调。
function dueByHours(task, state, hours) {
  const h = Number(hours) || 0
  if (h <= 0) return false
  const last = Number(state?.hours?.[task.id] || 0)
  if (!last) return true
  return Date.now() - last >= h * 3600 * 1000
}

// ---------------------------------------------------------------- 水位自动执行（影子模式 + 显式同意）
//
// 配置在 ~/.brain-memory/config.json 的 water 段（不是本插件的 config——改完
// 下一个水位档位即刻生效，不用重启宿主）：
//   "water": {"autoDream": false, "autoDreamConsent": false,
//             "autoCapture": false, "autoCaptureConsent": false, "shadow": true}
// 语义（缺省全关，隐私默认安全）：
//   * autoXxx 与 autoXxxConsent 都缺省 false；shadow 缺省 true；
//   * shadow=true 时只记"本来会做什么"，绝不真执行；
//   * 真执行必须 autoXxx && autoXxxConsent 同时为真，且 shadow=false；
//   * 配置缺 water 段/字段类型不对（非布尔）一律回退上面这套默认值——
//     宁可不生效，也不从脏配置里"猜"一个 true 出来。
// 动作：
//   * 首次跨 75%：满足执行条件就后台跑 dream --auto（沿用 runBrain 的 fire-and-forget，
//     绝不 await）；否则只写一行影子台账（autoDream 全关时连台账都不写）；
//   * 首次跨 90%：capture 永不自动执行——capture 要的是会话原文，插件在 pre-step
//     只拿得到消息与水位、拿不到"原文"，绝不自己拼凑；改为记一条"待人工确认的
//     逃生建议"并注入提醒一次，只有用户在会话里明确要求才真 capture。
// 台账：~/.brain-memory/water-auto.jsonl，每行 {ts, level, action, executed, reason}；
// 超 512KB 轮转为 water-auto.jsonl.1（只留一份旧档，思路同 failures.py）。

const WATER_AUTO_LOG = 'water-auto.jsonl'
const WATER_AUTO_MAX_BYTES = 512 * 1024

const DEFAULT_WATER = {
  autoDream: false,
  autoDreamConsent: false,
  autoCapture: false,
  autoCaptureConsent: false,
  shadow: true,
}

/** 记忆目录：BRAIN_MEMORY_HOME > ~/.brain-memory/.home 指针 > ~/.brain-memory（与 guard 同口径）。 */
function memoryHome() {
  const env = (process.env.BRAIN_MEMORY_HOME || '').trim()
  if (env) return env
  const base = join(homedir(), '.brain-memory')
  try {
    const ptr = readFileSync(join(base, '.home'), 'utf8').trim()
    if (ptr) return ptr
  } catch {} // 没有指针文件就用默认目录
  return base
}

/** 只认真正的布尔值：字符串 "true" / 数字 1 这类手写脏值一律回退默认（隐私开关宁可不生效）。 */
function boolOr(value, dflt) {
  return typeof value === 'boolean' ? value : dflt
}

/** 合并默认值与 config.json 的 water 段；water 缺失/非对象/字段非法都回退默认。 */
function resolveWaterConfig(raw) {
  const w = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw.water : null
  const water = w && typeof w === 'object' && !Array.isArray(w) ? w : {}
  const out = { ...DEFAULT_WATER }
  for (const key of Object.keys(DEFAULT_WATER)) out[key] = boolOr(water[key], DEFAULT_WATER[key])
  return out
}

// config.json 很小，但 pre-step 每步都会问一次：按 mtime 缓存，文件没变不重读。
// 用户改完配置、mtime 变化后下一次判定即生效（冻结配置会让撤回同意变难）。
let waterConfigCache = { path: '', mtime: -1, value: DEFAULT_WATER }

function loadWaterAutoConfig() {
  try {
    const file = join(memoryHome(), 'config.json')
    let mtime = -1
    try { mtime = statSync(file).mtimeMs } catch { mtime = -1 }
    if (waterConfigCache.path === file && waterConfigCache.mtime === mtime) return waterConfigCache.value
    let raw = null
    if (mtime >= 0) {
      try { raw = JSON.parse(readFileSync(file, 'utf8')) } catch { raw = null } // 坏 JSON 视作没配
    }
    const value = resolveWaterConfig(raw)
    waterConfigCache = { path: file, mtime, value }
    return value
  } catch {
    return { ...DEFAULT_WATER }
  }
}

/** 追加一行自动执行台账；超 512KB 先轮转成 water-auto.jsonl.1。台账 IO 失败绝不抛。 */
function recordWaterAuto(level, action, executed, reason) {
  try {
    const file = join(memoryHome(), WATER_AUTO_LOG)
    mkdirSync(dirname(file), { recursive: true })
    try {
      if (existsSync(file) && statSync(file).size > WATER_AUTO_MAX_BYTES) {
        const old = `${file}.1`
        try { rmSync(old, { force: true }) } catch {}
        renameSync(file, old) // 只留一份旧档：失败可见化（failures.py）同款轮转
      }
    } catch {} // 轮转失败不拦记账：顶多当前文件继续长大
    appendFileSync(file, JSON.stringify({
      ts: new Date().toISOString(),
      level,                       // 75 | 90
      action,                      // 'dream --auto' | 'capture'
      executed: executed === true, // true = 已投递后台执行（fire-and-forget 不回传成败）
      reason: String(reason || ''), // executed / busy / shadow / no-consent / no-verbatim
    }) + '\n', 'utf8')
  } catch {} // 台账本身不能成为故障源
}

// ---------------------------------------------------------------- 上下文压力（v3.57）

/** 压力阈值：与 scripts/core.py 的 PRESSURE_DEFAULTS **保持一致**；config 的
 *  pressure 段可覆盖。两边各写一份是因为插件不 import Python，注释互指即可。 */
const PRESSURE_DEFAULTS = { lazy_at: 70, minimal_at: 85, hard_at: 95, force_at: 98 }

/** 读 pressure 阈值（写坏/缺项一律回退默认，宁可不生效也不猜）。 */
export function pressureThresholds() {
  let seg = {}
  try {
    const cfg = JSON.parse(readFileSync(join(memoryHome(), 'config.json'), 'utf8'))
    const raw = cfg?.pressure
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) seg = raw
  } catch {}
  const out = { ...PRESSURE_DEFAULTS }
  for (const key of Object.keys(PRESSURE_DEFAULTS)) {
    const v = seg[key]
    if (typeof v === 'boolean') continue
    if (typeof v === 'number' && Number.isFinite(v) && v >= 1 && v <= 100) out[key] = v
  }
  out.minimal_at = Math.max(out.minimal_at, out.lazy_at)
  out.hard_at = Math.max(out.hard_at, out.minimal_at)
  out.force_at = Math.max(out.force_at, out.hard_at)
  return out
}

/** 上次写 Pressure 的百分比（按 agent 记，避免每步都写盘）。 */
const pressureWritten = new Map()

/**
 * 把水位写进 `HOME/_pressure.json`（注入侧读它降档）。
 * 只在"跨 5 个百分点"或"跨档"时真写，减少磁盘写；失败静默返回 false。
 */
export function writePressure(pct, source, prevMax, extra = null, agentId = '') {
    // LS-100（v5.68）：按会话隔离 _pressure.json！
    // A/B 会话的水位和注入档位互不影响
  try {
    if (pct == null || !Number.isFinite(Number(pct))) return false
    const p = Math.round(Number(pct))
    const th = pressureThresholds()
    const tier = p >= th.minimal_at ? 'minimal' : p >= th.lazy_at ? 'lazy' : 'full'
    const key = `${tier}`
    const last = pressureWritten.get('last')
    if (last && last.tier === key && Math.abs(p - last.pct) < 5) return false
    pressureWritten.set('last', { pct: p, tier: key })
    const _aid = pressureSid(agentId || 'default')
    const file = join(memoryHome(), agentId ? `_pressure-${_aid}.json` : '_pressure.json')
    const tmp = `${file}.${randomUUID()}.tmp`
    // extra 落盘估算依据（chars / tokens / limit）：水位报错时能直接看出是"数漏了"
    // 还是"系数不对"，不用再猜。注入侧只读 pct，多出的字段不影响它。
    const payload = { pct: p, at: Math.floor(Date.now() / 1000), source: String(source || '') }
    if (extra && typeof extra === 'object') {
      for (const k of ['chars', 'tokens', 'limit']) {
        if (Number.isFinite(Number(extra[k]))) payload[k] = Number(extra[k])
      }
    }
    writeFileSync(tmp, JSON.stringify(payload), 'utf8')
    try { rmSync(file, { force: true }) } catch {}
    renameSync(tmp, file)
    return true
  } catch { return false }
}

/**
 * 98% 强制自救：只跑**没有破坏性**的两条——
 *   `auto-archive`：把审核通过的 pending 记忆按类型转正（原记忆只加 archived_at，不删）
 *   `memory diagnose`：只报告问题，不修复
 * capture 永不自动（插件拿不到会话原文），purge 永不自动（物理删除）。
 */
export function forceActions() {
  return [
    { id: 'autoarchive', argv: ['auto-archive'] },
    { id: 'diagnose', argv: ['memory', 'diagnose'] },
  ]
}

/**
 * 90% 的"待人工确认的逃生建议"：说明为什么不由插件 capture，并给出人工确认后的命令。
 */function escapeSuggestion(pct, source) {
  const from = source === 'usage' ? '宿主 usage' : '消息字符估算'
  return `【灵枢·水位 90% 逃生建议】上下文估算约 ${pct}%（来源：${from}）。`
    + '封存 capture 需要会话原文，插件拿不到正文、也绝不替你拼凑，所以这里只提醒、不自动执行。'
    + '请先问用户是否现在封存；用户明确要求后，由你把原文原样贴进命令再跑：'
    + ' python scripts/brain.py capture "<把原文粘进来>" --tag 逃生 --kind episode'
    + '（每次会话只提醒这一次；autoCapture 开关只代表"允许考虑自动封存"，但 capture 永不自动调用。）'
}

// ---------------------------------------------------------------- 子进程（照抄 lingshu-startup 的 spawn 方案）

function runBrain(pythonExe, pythonCmdFallback, brainPy, argv, timeoutMs) {
  return new Promise((resolve) => {
    let settled = false
    const done = (v) => { if (!settled) { settled = true; resolve(v) } }
    const args = [brainPy, ...argv]
    let child
    try {
      if (pythonExe) {
        child = spawn(pythonExe, args, {
          windowsHide: true,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
          // 显式把工作目录挪到用户主目录：绝不继承宿主 cwd。宿主 cwd 若在插件
          // 目录内，Windows 会因"目录被进程占用"拒绝 pnpm 的目录 rename，
          // 导致市场更新（remove+add）报"文件被占用、请退出 DSH"。
          cwd: homedir(),
        })
      } else {
        // LS-089（v5.57）：原先无 pythonExe 时手工拼 cmd 命令行
        //   `[`"${pythonCmd}"`, ...args.map(a => `"${a}"`)].join(' ')`
        // 再交给 cmd.exe /c 执行。cron 的 argv 里含**用户可控的提醒正文**，
        // 攻击者只要在回复里塞 `& calc.exe &` 之类元字符，双引号内的 `&` 会
        // 被 cmd.exe 当命令分隔符 → 命令注入（severity: critical）。
        // 修法：**彻底消除 cmd.exe 这一跳**。pythonExe 缺失时解析出绝对路径
        // 直接 spawn（不经过 shell，argv 数组逐参传递，元字符不再是分隔符）。
        const pythonCmd = pythonCmdFallback || 'python'
        let resolvedExe = pythonCmd
        try {
          const wh = spawnSync('where', [pythonCmd], { windowsHide: true, encoding: 'utf8', timeout: 3000 })
          const firstLine = String(wh.stdout || '').split(/\r?\n/).find((s) => s.trim())
          if (wh.status === 0 && firstLine) resolvedExe = firstLine.trim()
        } catch { /* 解析失败则用原名，仍走无 shell spawn */ }
        child = spawn(resolvedExe, args, {
          windowsHide: true,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
          cwd: homedir(),
        })
      }
    } catch (e) {
      return done({ ok: false, out: '', err: `spawn 失败：${e?.message || e}` })
    }
    let out = ''
    // ★ stderr 必须收下来：brain.py 的所有错误（`[错误] 备份失败：…`）都走 stderr。
    //   原实现只收 stdout、把 stderr 直接 resume() 丢掉 → cron 只能记「可能超时或
    //   非零退出」，真实原因永远查不到（实测 `backup --yes` 就是 stderr 报 PermissionError）。
    //   这里仍会 drain（避免 64KB 管道塞满阻塞），只是把尾部留 2000 字符用于定位。
    let err = ''
    child.stdout?.on('data', (d) => { out += d.toString('utf8') })
    child.stderr?.on('data', (d) => { err = (err + d.toString('utf8')).slice(-2000) })
    child.on('error', (e) => done({ ok: false, out, err: err || `spawn 异常：${e?.message || e}` }))
    // 手动超时兜底：taskkill /T /F 杀整棵进程树（cmd 兜底分支里的 python 孙进程也要杀）
    const killer = setTimeout(() => {
      try {
        if (child.pid) {
          const tk = spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
          tk.on('error', () => {})
        }
      } catch {}
      try { child.kill() } catch {}
      done({ ok: false, out, err: (err + `\n[超时 ${timeoutMs}ms 被杀]`).trim() })
    }, timeoutMs)
    killer.unref?.()
    child.on('close', (code) => {
      clearTimeout(killer)
      const ok = code === 0 || code === 10
      done({ ok, out, err })
    })
  })
}

// ---------------------------------------------------------------- 注入消息构造（与 lingshu-startup 同格式）

function notice(text) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: { kind: 'skill-invocation', name: INJECT_SOURCE, form: 'instructions' },
  }
}

// ---------------------------------------------------------------- 插件主体

export function apply(ctx, config) {
  // 挂载探针（#55）：重启后心跳不更新时，靠这行判断 cron 子插件到底有没有被加载。
  // 只打一行，不影响任何调度逻辑。
  try { ctx.logger?.info?.('[lingshu-cron] mounted') } catch {}
  // v3.23：重复挂载守卫。profile 里同时启用独立包 dsh-lingshu-startup 与 lingshu-skill
  // （根包 index.js 内部也挂 startup/cron）时，同一进程会出现两份 cron：
  // 定时任务重复跑、水位提醒重复注入。进程级只允许一份。
  if (globalThis.__lingshuCronApplied) {
    try { ctx.logger?.warn?.('lingshu-cron: 已有一份灵枢 cron 在运行，跳过重复挂载') } catch {}
    return
  }
  globalThis.__lingshuCronApplied = true
  const cfg = mergeConfig(config)

  // v6.29.2（用户需求）：DSH 启动 → 面板服务后台自动拉起（不弹浏览器）；
  // DSH 退出 → 跟着退。桌面快捷方式路径不变（launcher 自己探测+开浏览器）。
  // fire-and-forget + 全路径 fail-open：面板起不来绝不影响灵枢本体与宿主。
  // LS3-260：端口用 getter 而不是一次性取值——看门狗每 30s 读一次 `cfg.panelPort`，
  // 于是用户在面板改了 panel_port（config.json）并重启面板后，看门狗下一轮就探新端口。
  const panelHostCfg = {
    python: cfg.python || '',
    get panelPort() { return panelPortResolved(cfg.panelPort) },
  }
  try {
    ensurePanelService(panelHostCfg)
      .then((r) => { try { ctx.logger?.info?.(`[lingshu-cron] 面板托管: ${r}`) } catch {} })
      .catch(() => {})
    // v6.29.3：DSH 存续期间每 30s 探活，面板死了自动重拉（免重启 DSH）；
    // 附带效果：ping 本身就是面板心跳，panel_idle_minutes 自退不会再误杀托管面板
    startPanelWatchdog(panelHostCfg)
  } catch {}
  try { process.once('exit', stopPanelService) } catch {}
  try {
    for (const sig of ['SIGINT', 'SIGTERM']) {
      process.once(sig, () => { try { stopPanelService() } catch {} })
    }
  } catch {}

  const turns = new Map()   // agent -> 本会话轮次
  const running = new Set() // 防并发：同名任务进行中就不重入
  // LS-104（v5.68）：运行键改为 `${agentId}:${taskId}`，不同 Agent 的任务互不互斥。
  // 旧实现全局 Set 按任务名去重：Agent A 在跑 extract 时 Agent B 的 extract/usage/speakup 都被丢弃。
  const runningByAgent = new Map() // `${agentId}:${taskId}` -> true
  const convo = new Map()   // agent -> { text, seen }（即记即存缓冲 + 已处理消息游标，extract 成功后清空）
  const lastReply = new Map() // agent -> 最后一条 assistant 文本（给 usage --reply 用）
  const lastUser = new Map()  // agent -> 最后一条用户文本（给 speak-up 判"是不是在提问"）
  // 主动搭话待注入队列：turn-stopping 里决定要说的话，留到下一轮 pre-step 注入
  // （turn-stopping 阶段已经改不了本轮上下文了）。
  const pendingNotice = new Map()
  let _waterDebugAt = 0   // 水位诊断转储的节流时间戳（v5.32）
const waterState = new Map() // agent -> { max } 水位守卫已提醒的最高档（60/75/90 各提醒一次）
  // v3.57：review 提醒已发过的 agent（每会话一次，不再每轮催）
  const reviewNoticeAt = new Map()
  const waterAutoState = new Map() // agent -> { max } 水位自动执行已处理到的最高档（75/90 各动作一次）
  let state = loadState(statePath())

  // 启动时清理崩溃残留的 extract 明文临时文件（超过 1 天的直接删）
  try {
    const base = process.env.APP_DSH || join(homedir(), '.dsh')
    const cutoff = Date.now() - 24 * 3600 * 1000
    for (const f of readdirSync(base)) {
      if (!f.startsWith('lingshu-extract-') || !f.endsWith('.txt')) continue
      const p = join(base, f)
      try {
        if (statSync(p).mtimeMs < cutoff) rmSync(p, { force: true })
      } catch {}
    }
  } catch {}
  let brainPyCache = null
  let warnedOnce = false
  let warnedNoBrain = false

  // 状态节流落盘器（#69）：变更只置脏，30 秒合并刷盘，避免每轮 turn-stopping 都写磁盘
  const stateSaver = (() => {
    let dirty = false
    let timer = null
    // LS3-260：flushNow 是**显式**落盘（备份成功后推进基线、天/小时任务打标记），
    // 必须无条件写。原来它和 30s 节流计时器共用同一个 flush，`!dirty` 时直接 return：
    // "本轮已经 flush 过一次 → dirty=false → 后面再 flushNow 静默不写"，
    // 于是备份成功后的 state.backupRecords / state.hours 只留在内存里没落盘
    // （实测复现：zip 已生成、基线仍停在旧值，重启后增量判定又从头算）。
    // 现在节流计时器仍按 dirty 合并，显式 flushNow 一律 force。
    const flush = (force) => {
      timer = null
      if (!dirty && !force) return
      dirty = false
      saveState(statePath(), state)
    }
    return {
      markDirty() {
        dirty = true
        if (!timer) {
          timer = setTimeout(flush, 30_000)
          if (timer?.unref) timer.unref()
        }
      },
      flushNow() { flush(true) },
    }
  })()
  const markStateDirty = () => stateSaver.markDirty()

  // ── backup_min_new_records：变更量驱动的补备份（LS3-260）──────────────────
  // 判定逻辑放在模块级 backupDecision() / currentRecordCount()（纯函数/无副作用，
  // 便于单测）；这里只把 cron 的 state 接进去：
  //   'init' → 基线未知，记基线、不补备份；'fire' → 该补一次；'wait' → 还没到。
  function backupMinNewDue(threshold) {
    const cur = currentRecordCount()
    const verdict = backupDecision({
      cur,
      base: state.backupRecords,
      threshold,
      lastTryAt: state.backupMinNewLastTry,
    })
    if (verdict === 'init') {
      state.backupRecords = cur
      try { stateSaver.flushNow() } catch {}
      return false
    }
    return verdict === 'fire'
  }

  // review --json 缓存（pre-step 每步都问，30s 内复用）
  let reviewCacheAt = 0
  let reviewCacheVal = null

  // 重启恢复（#77）：state.turns 本身就是事实源，turn-stopping 直接读它续算，无需 seed 拷贝

  const warn = (msg) => { if (!warnedOnce) { warnedOnce = true; try { ctx.logger?.warn?.(msg) } catch {} } }

  async function ensureBrainPy() {
    if (brainPyCache) return brainPyCache
    const found = await findBrainPy(cfg.brainPy, ctx)
    if (!found) {
      // 静默失败必须留痕：这是 2026-11-20「记忆突然不录入了」的直接证据来源
      if (!warnedNoBrain) {
        warnedNoBrain = true
        writeDiag('brainPy-not-found', {
          tried: brainPyCandidates(),
          packageRoot: PACKAGE_ROOT,
          configured: cfg.brainPy || null,
        })
        warn('lingshu-cron: 未找到 brain.py（未安装灵枢？），调度跳过')
      }
      return null
    }
    brainPyCache = found
    return found
  }

  /** fire-and-forget：绝不 await、失败允许下轮补跑一次（当日仅一次，再败等明天）。
   *  返回 false 表示同名任务正在进行、本次没有投递（供水位自动执行如实记账）。 */
  function _runKey(agentId, taskId) {
    return (agentId || 'default') + ':' + (taskId || '')
  }

  function fire(task, agentId) {
    const rk = _runKey(agentId, task.id)
    if (runningByAgent.has(rk)) return false
    runningByAgent.set(rk, true)
    ;(async () => {
      const _rk = rk
      try {
        const brainPy = await ensureBrainPy()
        if (!brainPy) {
          // P6 #49：失败必须留痕（原来直接 return，静默）
          logTaskFailure(task.id, '找不到 brain.py（未安装或路径配置错误）')
          return
        }
        const pythonExe = findPythonExe(cfg.python)
        const res = await runBrain(pythonExe, cfg.python, brainPy, task.argv, cfg.timeoutMs)
        const okRun = res.ok
        const errTail = res.err ? String(res.err).trim() : ''
        // 退出码 0/10 才算跑成；失败不标记完成，下轮补跑一次，再失败就等明天
        // （state.retries 记当日已补跑次数，防持续失败造成备份/做梦风暴）。
        if (task.days) {
          state.days = state.days || {}
          if (okRun) {
            state.days[task.id] = todayStr()
            if (state.retries) delete state.retries[task.id]
          } else {
            state.retries = state.retries || {}
            const r = state.retries[task.id] || { date: todayStr(), count: 0 }
            if (r.date !== todayStr()) { r.date = todayStr(); r.count = 0 }
            r.count += 1
            state.retries[task.id] = r
            // P6 #49：写 lingshu.log——doctor 报"补跑失败"时用户能查到原因
            logTaskFailure(task.id, `brain.py 退出码非 0/10（argv: ${JSON.stringify(task.argv || []).slice(0, 160)}；补跑第 ${r.count} 次）`
              + (errTail ? `；stderr: ${errTail}` : ''))
            if (r.count >= 1) state.days[task.id] = todayStr() // 已补跑过一次，今天不再纠缠
          }
          stateSaver.flushNow() // 天级任务低频，立即落盘保证不丢标记
        }
        // 小时级任务（备份/自动更新）单独记时间戳：与 days 互不干扰
        if (task.hours) {
          state.hours = state.hours || {}
          if (okRun) {
            state.hours[task.id] = Date.now()
            if (state.retries) delete state.retries[task.id]
            // LS3-260：备份成功才推进增量基线——下次的"新增记录数"从这份备份
            // 里的记录数算起。失败不推进，下个周期仍会看到增量并重试。
            if (task.id === 'backup') {
              try { state.backupRecords = currentRecordCount(true) } catch {}
              state.backupMinNewLastTry = 0
            }
          } else {
            state.retries = state.retries || {}
            const r = state.retries[task.id] || { date: todayStr(), count: 0 }
            if (r.date !== todayStr()) { r.date = todayStr(); r.count = 0 }
            r.count += 1
            state.retries[task.id] = r
            logTaskFailure(task.id,
              `小时级任务失败（补跑第 ${r.count} 次）；`
              + `命令: brain.py ${(task.argv || []).join(' ')}；`
              + '可能是超时(timeoutMs)或非零退出，先手动跑一次确认'
              + (errTail ? `；stderr: ${errTail}` : ''))
            // ⚠ 必须与天级分支同样封顶（审计 plugin.js:628）：
            // 原来失败时不写 state.hours，dueByHours 因 last=0 恒为真 →
            // 备份持续失败时**每个回合**都新拉一个子进程（最坏 120s）并刷一条
            // 错误日志，注释承诺的"防备份风暴"根本没实现。
            // 补跑满 1 次就先记一次时间戳，让下一个小时周期再试，别每回合重来。
            if (r.count >= 1) state.hours[task.id] = Date.now()
          }
          stateSaver.flushNow()
        }
      } catch (err) {
        // P6 #49：顶层异常也不能静默——写日志后照旧吞掉（守卫语义：异常不冒泡）
        logTaskFailure(task.id, `执行异常：${err?.message || String(err)}`)
      }
      finally {
        runningByAgent.delete(_rk || task.id)
      }
    })()
    return true
  }

  /**
   * v3.57（保护 B 的执行端）：98% 强制自救——**同步 await**（与 fire 的 fire-and-forget
   * 不同：这里必须等结果，才能把"做了什么"如实告诉模型）。只跑无破坏性动作。
   * 返回一行摘要（失败也返回，说明失败了几个），绝不抛异常。
   */
  async function runForceActions(pythonExe, brainPy) {
    const done = []
    const failed = []
    for (const task of forceActions()) {
      try {
        const r = await runBrain(pythonExe, cfg.python, brainPy, task.argv, cfg.timeoutMs)
        if (!r.ok) failed.push(task.id)
        else {
          // 取首行当摘要，避免把整段输出灌进上下文
          const line = String(r.out).trim().split(/\r?\n/).find((x) => x.trim()) || task.id
          done.push(line.trim().slice(0, 60))
        }
      } catch { failed.push(task.id) }
    }
    const parts = []
    if (done.length) parts.push(done.join('；'))
    if (failed.length) parts.push(`失败：${failed.join('、')}（可手工重试）`)
    return parts.join('。')
  }

  /**
   * 水位自动执行判定（首次跨档才做一次）。纯同步返回要注入的提醒文本（null = 不注入）；
   * 真执行一律走 fire() 的后台通道，绝不 await。
   *   - 75%：autoDream && autoDreamConsent && shadow=false → fire `dream --auto`；
   *          否则若 autoDream 开着，只记影子台账（executed=false，reason=shadow/no-consent）；
   *          autoDream 关着就什么都不记（缺省全关 = 零副作用）。
   *   - 90%：capture 永不自动执行——插件拿不到会话原文，绝不自己拼；
   *          只记 executed=false（reason=no-verbatim）并返回一次"待人工确认的逃生建议"。
   * 两个 auto 开关都关时整段不判定、不写盘。
   */
  function runWaterAuto(agent, pct, source, wcfg) {
    if (!agent || pct == null) return null
    const armed = wcfg.autoDream === true || wcfg.autoCapture === true
    if (!armed) return null // 默认全关：不判定、不写盘
    const level = pct >= 90 ? 90 : pct >= 75 ? 75 : 0
    if (!level) return null
    const st = waterAutoState.get(agent) || { max: 0 }
    const prev = Number(st.max) || 0
    if (level <= prev) return null // 档位只推进一次（首次跨 75/90 各做一次）
    let noticeText = null
    let delivered = true   // LS-110: 本档动作是否成功投递（busy 等临时状态不算消费）
    // 75%：该做梦了。直接从低位跳到 90% 时也补做这一档（prev < 75）。
    // 复用 turn-stopping 那条任务名 'dream'：全局同一时刻只许一份 dream 在跑
    // （与轮次驱动的 dream 撞车时返回 busy，如实记 executed=false）。
    if (level >= 75 && prev < 75 && wcfg.autoDream === true) {
      const consent = wcfg.autoDreamConsent === true
      if (consent && wcfg.shadow === false) {
        const fired = fire({ id: 'dream', argv: ['dream', '--auto'] })
        recordWaterAuto(75, 'dream --auto', fired, fired ? 'executed' : 'busy')
        // LS-110（v5.71）：水位动作失败时允许后续重试！
        // busy（dream 已在跑）只是暂时的——若此刻消费掉档位，这 75% 的
        // dream 就永远不会再补做。只有成功投递才推进档位。
        delivered = fired
      } else {
        // 影子模式或没给同意：只记"本来会做什么"，不动手
        recordWaterAuto(75, 'dream --auto', false, consent ? 'shadow' : 'no-consent')
      }
    }
    // 90%：该封存了，但 capture 需要原文 —— 插件永不自动拼，交人工确认。
    if (level >= 90 && wcfg.autoCapture === true) {
      recordWaterAuto(90, 'capture', false, 'no-verbatim')
      noticeText = escapeSuggestion(pct, source)
    }
    // LS-110: 仅成功投递后消费档位；busy 等临时状态解除后下一轮可重试
    if (delivered) {
      waterAutoState.set(agent, { max: level })
    }
    return noticeText
  }

  /**
   * 即记即存：把攒的对话文本写到临时文件，静默跑 brain.py extract
   * （惊异门控 + capture 逐段去重都在 Python 侧）。成功后清空缓冲，
   * 失败保留缓冲下轮重试。fire-and-forget 三铁律同样适用。
   */
  function fireExtract(agent) {
    const rk = _runKey(agent?.id || agent, 'extract')
    if (runningByAgent.has(rk)) return
    const buf = convo.get(agent)
    const text = (buf?.text || '').trim()
    if (!text || text.length < cfg.extractMinChars) return // 没攒够有信息量的内容，不跑
    runningByAgent.set(rk, true)
    ;(async () => {
      let ok = false
      try {
        const brainPy = await ensureBrainPy()
        if (!brainPy) return
        // 临时文件放 APP profile 目录（与状态文件同层），用完由 brain.py 删除
        const base = process.env.APP_DSH || join(homedir(), '.dsh')
        mkdirSync(base, { recursive: true })
        // LS2-143（v5.90）：临时文件名附当前进程 PID——多实例部署时不互撞
        const tmp = join(base, `lingshu-extract-${process.pid}-${randomUUID()}.txt`)
        try {
          writeFileSync(tmp, text, 'utf8')
          const pythonExe = findPythonExe(cfg.python)
          const r = await runBrain(pythonExe, cfg.python, brainPy,
            ['extract', '--file', tmp, '--cleanup', '--min-chars', String(cfg.extractMinChars)],
            cfg.timeoutMs)
          // 只有退出码 0/10（写入成功/惊异未过门）才算跑成；失败保留缓冲，
          // 下个 extractTurns 周期重试——原逻辑把错误退出也当成功清缓冲，会丢对话。
          ok = r.ok
        } finally {
          try { rmSync(tmp, { force: true }) } catch {}
        }
      } catch {} // 顶层兜底
      finally {
        // LS-097（v5.71）：extract 成功只清理**已提交前缀**！
        // 旧实现把整个缓冲清空——子进程运行期间（可达数秒）新攒进来的对话
        // 会被一并清掉（数据丢失）。现在按快照长度截掉已提交部分，
        // 保留 extract 运行期间新增的文本和游标。
        if (ok) {
          const cur = convo.get(agent) || { text: '', seen: [] }
          const committed = (buf?.text || '')
          const curText = cur.text || ''
          // 快照仍是当前缓冲的前缀 → 截掉前缀；否则（已被截断兜底改写）保守清空
          const rest = curText.startsWith(committed) ? curText.slice(committed.length) : ''
          convo.set(agent, { text: rest, seen: buf?.seen })
        } else if (text.length > 200_000) {
          // 兜底防爆内存：截断保留头部 100k 而非全丢，并至少告警一次（#64）
          // ★ 必须用 ctx.logger（审计 plugin.js:766）：模块作用域里没有裸 `logger`
          // （只有 ctx.logger 和本地 warn()，而后者是 once-only——这里丢的是数据，
          // 每次都要报，不能被 once 吞掉）。原来写裸 logger 必抛 ReferenceError，
          // 又被同一个 catch {} 吞掉 →「截断丢了多少字符」这条唯一告警永远不出现。
          try { ctx.logger?.warn?.(`[lingshu-cron] extract 失败且缓冲超 200k，截断保留前 100k 字符（已丢失 ${(text.length - 100_000)} 字符）`) } catch {}
          convo.set(agent, { text: text.slice(0, 100_000), seen: buf?.seen })
        }
        runningByAgent.delete(rk)
      }
    })()
  }

  // 主动搭话（P1-3）：调 brain.py speak-up --json，命中就把那句话注入下一轮上下文。
  // 四道闸全在 Python 侧（概率/冷却/理智/是否提问），插件不做判断、不重复实现，
  // 避免两边规则漂移。失败一律静默——它是锦上添花，绝不能拖住回合。
  function fireSpeakUp(agent) {
    const rk_sp = _runKey(agent?.id || agent, 'speakup')
    if (runningByAgent.has(rk_sp)) return
    const stmt = (lastUser.get(agent) || '').trim()
    runningByAgent.set(rk_sp, true)
    ;(async () => {
      try {
        const brainPy = await ensureBrainPy()
        if (!brainPy) return
        const pythonExe = findPythonExe(cfg.python)
        // 任务文本走**临时文件**而不是命令行（防命令注入），与 prior 同一套做法
        const base = process.env.APP_APP || join(homedir(), '.app')
        mkdirSync(base, { recursive: true })
        const tmp = join(base, `lingshu-speak-${randomUUID()}.txt`)
        try {
          writeFileSync(tmp, stmt, 'utf8')
          const r = await runBrain(pythonExe, cfg.python, brainPy,
            ['speak-up', '--statement-file', tmp, '--cleanup', '--json'], cfg.timeoutMs)
          if (!r.ok || !r.out) return
          let r2 = null
          try { r2 = JSON.parse(String(r.out).trim().split('\n').pop()) } catch { return }
          if (!r2 || !r2.triggered || !r2.text) return
          // 注入给下一轮：明确标成"灵枢自己想说的"，别让宿主误以为是用户说的
          const text = `[灵枢主动开口] ${r2.text}`
          pendingNotice.set(agent, text)
        } finally {
          try { rmSync(tmp, { force: true }) } catch {}
        }
      } catch {} finally { runningByAgent.delete(rk_sp) }
    })()
  }

  // 每轮结束：轮次驱动的静默任务（dream / usage）+ 天驱动任务（daily/backup/conflicts/selfreview）
  ctx.on('agent/turn-stopping', (payload) => {
    try {
      beatHost()   // B5：每回合一次心跳，给外部 watchdog 判断宿主存活
      const agent = payload?.agent
      if (!agent) return
      const ak = agentKey(agent)
      // 轮数唯一事实源是状态文件 state.turns[ak]（#77）：重启续算不再依赖内存 map，
      // 内存 turns 只在拿不到稳定 ak 时兜底，避免双轨计数互相回退。
      let prev
      if (ak && Number.isFinite(Number(state.turns?.[ak]))) prev = Number(state.turns[ak])
      else prev = turns.get(agent) ?? 0
      const n = prev + 1
      turns.set(agent, n)
      // 轮数落盘：节流写（30s 合并刷盘，#69），重启后按状态文件续算
      if (ak) {
        state.turns = state.turns || {}
        if (state.turns[ak] !== n) {
          state.turns[ak] = n
          markStateDirty()
        }
      }

      const silentTasks = [
        { id: 'dream', turns: cfg.dreamTurns, argv: ['dream', '--auto'] },
        { id: 'daily', days: 1, argv: ['daily'] },
        // 备份：按小时（config.backup_interval_hours，默认 6），不再是"每天一次"
        // ⚠ 必须带 --yes：非交互环境下 `backup` 会打印"已取消"并 exit 0，
        // 什么都不建却算成功 —— 按小时备份会永远空转（实测踩过）。
        // v6.41.25：面板设置的数据优先（读 config.json）。读不到就用插件配置兜底。
        { id: 'backup', hours: (() => {
            const _bc = readBrainConfigJson(cfg.brainPy)
            const _v = Number(_bc.backup_interval_hours)
            return (Number.isFinite(_v) && _v > 0) ? _v : (cfg.backupIntervalHours ?? 6)
          })(),
          // LS3-260：增量阈值同样面板优先（config.json 的 backup_min_new_records）
          minNew: resolveBackupMinNew(cfg.backupMinNewRecords),
          argv: ['backup', '--yes'] },
        // APP 上下文的自动压缩（v5.34）：水位过阈值时把可折叠的整轮压成摘要并记账。
        // 只写账本；真正替换 decision.messages 由 startup 插件的 contextFold 开关控制。
        { id: 'autofold', hours: 1, argv: ['context', 'autofold', '--min-pct', '60'] },
        // 自动更新：默认关（config.auto_update=false 时 auto-update 自己会跳过）
        // v6.41.25：面板值优先（config.json），插件配置兜底
        { id: 'autoupdate', hours: (() => {
            const _ac = readBrainConfigJson(cfg.brainPy)
            const _v = Number(_ac.auto_update_interval_hours)
            return (Number.isFinite(_v) && _v > 0) ? _v : (cfg.autoUpdateIntervalHours ?? 24)
          })(), argv: ['auto-update'] },
        { id: 'conflicts', days: 1, argv: ['detect-conflicts'] },
        { id: 'selfreview', days: cfg.selfReviewDays, argv: ['skill', 'self-review'] },
        // ENV-02：每 5 分钟探一次面板端口（127.0.0.1:8765 /api/ping）。
        // 连续 3 次无响应才记一条告警（用户主动关面板是常态，单次失败不报）。
        { id: 'panelprobe', hours: 5 / 60, argv: ['watchdog', '--panel'] },
        // 第④步：每日静默 persona drift —— 扫描近 1 天记忆的情感倾向，
        // 微调 state.mood_score（0=阴郁 100=明快），真实变化才落盘并记账
        { id: 'drift', days: 1, argv: ['drift', '--days', '1'] },
        // 第⑤步：每日自动归档 —— 把审核通过的 pending 记忆按"事实型→知识库 /
        // 事件型→日记"分类转正（原记忆只加 archived_at 标记，绝不删）
        { id: 'autoarchive', days: 1, argv: ['auto-archive'] },
        // 淡忘区超量自动归档（v5.34）：只挪"超出 keep 的最旧那部分"，
        // 封存原文/受保护项不动；原文保真，archive restore 可回热。
        { id: 'dustarchive', days: 1, argv: ['archive', 'dust'] },
      ]
      for (const t of silentTasks) {
        if (t.turns && n % t.turns === 0) fire(t)
        if (t.days && dueByDays(t, state)) fire(t)
        if (t.hours) {
          if (dueByHours(t, state, t.hours)) {
            fire(t)
          } else if (Number(t.minNew) > 0 && backupMinNewDue(Number(t.minNew))) {
            // LS3-260：增量达标 → 提前补一次。先记尝试时间再 fire，
            // 万一备份失败也不会下一回合立刻重拉（30 分钟内只尝试一次）。
            state.backupMinNewLastTry = Date.now()
            try { stateSaver.flushNow() } catch {}
            fire(t)
          }
        }
      }
      if (cfg.runUsage) {
        // usage --reply 用"最后一条 assistant 回复"的真实文本统计记忆是否被用上；
        // 传空串会导致关键词重叠恒 0、每条记忆都记成"没被用上"，污染使用率统计。
        // 没有真实回复文本时宁可跳过本轮，也不给假数据。
        const reply = (lastReply.get(agent) || '').trim()
        if (reply) fire({ id: 'usage', argv: ['usage', '--reply', reply.slice(0, 4000)] })
      }
      // 即记即存：每 N 轮把攒的对话文本静默封存进海马体
      if (cfg.extractTurns > 0 && n % cfg.extractTurns === 0) fireExtract(agent)
      // 主动搭话（P1-3）：掷骰子在 brain.py 里做（概率/冷却/理智/是否提问四道闸），
      // 这里只负责"问一句要不要说"并在命中时把话注入。**不 await**，失败静默。
      fireSpeakUp(agent)
    } catch {} // turn-stopping 是串行事件，任何异常都不能拖住回合关闭
  })

  // ── 盈不足标定（v5.2）──────────────────────────────────────────────
  // 估算模型是 tokens = chars / ratio + overhead，有两个未知数。宿主偶尔会给出
  // **真实 token 数**，那就是"盈不足"里的两次假设：拿 ≥2 组 (chars, tokens) 做
  // 最小二乘，同时反推 ratio 与 overhead，比把 overhead 写死 18000 准得多。
  // 只写 token-calib.jsonl / token-calib.json 两个新文件，绝不碰记忆数据。
  const CALIB_SAMPLES = 500        // 最多留多少组样本
  const CALIB_MIN_SPAN = 2000      // 两组样本字符差至少要这么大才有解
  const _calibState = { lastAt: 0, lastChars: 0, cache: null }

  function _calibPaths() {
    try {
      // LS-113（v5.69）：修复 token 标定的 HOME 获取函数！
      // 旧代码调用了不存在的 readBrainHome() → ReferenceError → 样本永远写不进、
      // 已有拟合也读不到。本文件已有的 memoryHome() 就是权威实现（BRAIN_MEMORY_HOME
      // > .home 指针 > ~/.brain-memory），直接复用。
      const home = memoryHome()
      if (!home) return null
      return { samples: join(home, 'token-calib.jsonl'), fit: join(home, 'token-calib.json') }
    } catch { return null }
  }

  function _fitFrom(samples) {
    // 最小二乘拟合 y = a + b·x（等价于以字符数为自变量预测 token）
    const n = samples.length
    if (n < 2) return null
    const xs = samples.map((s) => s.chars), ys = samples.map((s) => s.tokens)
    const minX = Math.min(...xs), maxX = Math.max(...xs)
    if (maxX - minX < CALIB_MIN_SPAN) return null      // 跨度太小，解不稳定
    const mx = xs.reduce((a, b) => a + b, 0) / n
    const my = ys.reduce((a, b) => a + b, 0) / n
    let sxx = 0, sxy = 0
    for (let i = 0; i < n; i++) {
      sxx += (xs[i] - mx) ** 2
      sxy += (xs[i] - mx) * (ys[i] - my)
    }
    if (!(sxx > 0)) return null
    const b = sxy / sxx                 // tokens per char
    const a = my - b * mx               // overhead
    if (!(b > 0)) return null
    const ratio = 1 / b
    // 合理性闸：中文语境 1 字符大致 0.4~1 token；overhead 上万但不该离谱
    if (!(ratio >= 0.5 && ratio <= 5)) return null
    if (!(a >= 0 && a <= 200000)) return null
    return { charsPerToken: Number(ratio.toFixed(3)),
             systemOverheadTokens: Math.round(a), samples: n,
             at: Math.floor(Date.now() / 1000) }
  }

  function _readCalibFit() {
    if (_calibState.cache) return _calibState.cache
    try {
      const paths = _calibPaths()
      if (!paths) return null
      const raw = readFileSync(paths.fit, 'utf8')
      const j = JSON.parse(raw)
      if (!(j && j.charsPerToken > 0 && j.systemOverheadTokens >= 0)) return null
      _calibState.cache = j
      return j
    } catch { return null }
  }

  function _recordCalib(chars, tokens) {
    try {
      if (!(chars > 0) || !(tokens > 0)) return
      const now = Date.now()
      // 限流：60 秒内且字符差不足 2000 就不记（热路径，别每轮都写盘）
      if (now - _calibState.lastAt < 60000
          && Math.abs(chars - _calibState.lastChars) < CALIB_MIN_SPAN) return
      _calibState.lastAt = now
      _calibState.lastChars = chars
      const paths = _calibPaths()
      if (!paths) return
      appendFileSync(paths.samples,
        JSON.stringify({ chars, tokens, at: Math.floor(now / 1000) }) + '\n')
      // 读回来拟合（顺带裁到最近 CALIB_SAMPLES 条，防无限膨胀）
      let lines = []
      try {
        lines = readFileSync(paths.samples, 'utf8').split('\n').filter((x) => x.trim())
      } catch { return }
      const tail = lines.slice(-CALIB_SAMPLES)
      if (lines.length > CALIB_SAMPLES * 2) {
        try { writeFileSync(paths.samples, tail.join('\n') + '\n') } catch {}
      }
      const samples = []
      for (const line of tail) {
        try {
          const o = JSON.parse(line)
          if (o && o.chars > 0 && o.tokens > 0) samples.push(o)
        } catch {}
      }
      const fit = _fitFrom(samples)
      if (fit) {
        try { writeFileSync(paths.fit, JSON.stringify(fit, null, 2)) } catch {}
        _calibState.cache = fit
      }
    } catch {}
  }

  // 水位估算：宿主给了 usage 就用真值（prompt 侧 = 未缓存 + 缓存读 + 缓存写）；
  // 否则按「消息正文字符数 + system/工具固定开销」折算。
  // v3.23 修：旧版只数 messages 的 text 字符，system prompt 与工具 schema 完全不计，
  // 而本 profile 光这两项就上万 token —— 真实 65% 时估算只有 20%，阈值永远不触发。
  // 返回 {pct, source}；拿不到任何依据返回 null。
  /**
   * 水位诊断转储（v5.32）：把"插件实际看到的 messages 形态"写盘，30 秒最多一次。
   * 起因：递归收集修好后 chars 仍只有 915，而真实会话约需 10 万字符——
   * 必须确认是"拿不到历史"还是"字段名不对"，不能再靠猜。
   */
  function _dumpWaterDebug(msgs, acc) {
    try {
      const now = Date.now()
      if (now - _waterDebugAt < 30000) return
      _waterDebugAt = now
      const kinds = {}
      let withUsage = 0
      let sample = null
      for (const m of msgs) {
        const c = m?.content
        const kind = Array.isArray(c) ? 'array' : (c === undefined ? 'undefined' : typeof c)
        kinds[kind] = (kinds[kind] || 0) + 1
        const u = m?.metadata?.usage || m?.usage || m?.modelUsage
        if (u && typeof u === 'object') withUsage += 1
        if (!sample && m) {
          sample = {
            role: m.role ?? null,
            srcName: m?.source?.name ?? null,
            contentKind: kind,
            contentLen: Array.isArray(c) ? c.length
              : (typeof c === 'string' ? c.length : null),
            blockTypes: Array.isArray(c)
              ? c.slice(0, 6).map((b) => b?.type ?? typeof b) : null,
            topKeys: Object.keys(m || {}).slice(0, 14),
          }
        }
      }
      writeFileSync(join(memoryHome(), '_pressure_debug.json'), JSON.stringify({
        at: Math.floor(now / 1000),
        msgCount: msgs.length,
        contentKinds: kinds,
        msgsWithUsage: withUsage,
        countedCjk: acc.cjk,
        countedOther: acc.other,
        sampleFirstMsg: sample,
      }, null, 2), 'utf8')
    } catch {
      /* 诊断失败绝不影响主流程 */
    }
  }

  /**
   * 读 APP tokenMeter 的准确上下文压力快照（v3.86 起由 startup 插件写）。
   * 这是**唯一能拿到真实上下文用量**的来源：pre-step 的 messages 只有本轮几条，
   * 靠它算字符永远是猜。返回 {pct, tokens, window} 或 null（不可用/过期）。
   */
  /**
   * 读准确水位。优先当前会话，其次最新的未过期样本。
   *
   * 为什么不能只看 `.context-pressure.json`：v5.68 起 startup 采集器改成
   * **按会话隔离**写入 `.context-pressure-<sid>.json`，那个全局文件从此不再更新。
   * 只读它必然永远过期 → ttl 判无效 → 退回 chars 估算（实测报 14% 而真实 67.7%，
   * 低估近 5 倍，会害 AI 在该做梦时以为还有余量）。这里扫目录取最新的，兼容两种。
   */
  function _readTokenMeter(ttlSec = 300, sessionId = '') {
    const dir = memoryHome()
    const nowSec = Date.now() / 1000
    const parse = (file) => {
      try {
        const raw = JSON.parse(readFileSync(file, 'utf8'))
        if (!raw || raw.available !== true) return null
        const pct = Number(raw.pct)
        if (!Number.isFinite(pct) || pct < 0 || pct > 100) return null
        const ts = Number(raw.ts)
        if (Number.isFinite(ts) && nowSec - ts > ttlSec) return null
        return {
          pct: Math.min(100, Math.round(pct)),
          tokens: Number(raw.pressure_tokens) || null,
          window: Number(raw.context_window) || null,
          ts: Number.isFinite(ts) ? ts : 0,
        }
      } catch {
        return null
      }
    }

    // 1) 当前会话专属样本（sid 与采集器同一套归一化：非字母数字下划线转 _，取末 40 位）
    if (sessionId) {
      const sid = pressureSid(sessionId)
      const hit = parse(join(dir, `.context-pressure-${sid}.json`))
      if (hit) return hit
    }

    // 2) 扫所有样本，取最新且未过期的那份（多会话并行时也能用上真值）
    let best = null
    try {
      for (const f of readdirSync(dir)) {
        if (!f.startsWith('.context-pressure') || !f.endsWith('.json')) continue
        const hit = parse(join(dir, f))
        if (hit && (!best || hit.ts > best.ts)) best = hit
      }
    } catch { /* 目录读不了就用兜底 */ }

    // 3) 最后才是旧全局文件（兼容老版本采集器）
    if (!best) best = parse(join(dir, '.context-pressure.json'))
    return best
  }

  function estimateWater(agent, decision) {
    try {
      // ★ 真值优先：APP tokenMeter 给的 pct 是它自己按真实 token 计量的，
      //   比"数本轮消息字符"准得多（实测 65.7% vs 估算 14%）。
      //   拿到就直接用，估算只做兜底（审计：水位长期被判低 4 倍以上）。
      const _tm = _readTokenMeter(300, agent?.session?.id ?? agent?.session ?? '')
      if (_tm) {
        return { pct: _tm.pct, source: 'token-meter',
                 chars: null, tokens: _tm.tokens,
                 limit: _tm.window || cfg.contextLimit }
      }
      const msgs = Array.isArray(decision?.messages) ? decision.messages : []
      const num = (x) => (Number.isFinite(x) ? x : 0)
      // 先把"真实对话字符数"算出来：既给下面的 chars 分支用，也给盈不足标定
      // 提供自变量（宿主给真值 token 时才成对记录）。
      // 按语言分开统计字符：中文与英文的 token 换算率差一倍（见下方官方口径）
      let dialogCjk = 0, dialogOther = 0      // 纯对话
      let lingshuCjk = 0, lingshuOther = 0    // 灵枢注入（不算"对话"，但真的占上下文）
      // ★ 递归收集一条消息占用的全部文本，并**按语言分开计数**（v5.32）。
      //   为什么必须递归：APP 的 content 块里，工具结果的正文**不在 c.text**，
      //   而在 c.content（可能是字符串、数组、或再嵌套一层 {type:'text',text}）。
      //   原来只看顶层 c.text → 工具结果整块漏计。而实测这类块占上下文绝大部分
      //   （读文件、跑命令、grep 结果），漏掉会把水位低估数倍——本会话就是
      //   报 14% 而实际 50%。
      //   为什么分语言：DeepSeek 官方口径是「1 中文字符 ≈ 0.6 token，
      //   1 英文字符 ≈ 0.3 token」。原来一律按「2 字符 = 1 token」折算，
      //   等于中文按 0.5 算（低估 17%）、英文按 0.5 算（高估 67%）。
      //   tool_use 的 input（JSON 参数）同样占位，一并计入（按英算）。
      const CJK = /[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]/
      const collectChars = (node, acc) => {
        if (node == null) return acc
        if (typeof node === 'string') {
          for (const ch of node) {
            if (CJK.test(ch)) acc.cjk += 1
            else acc.other += 1
          }
          return acc
        }
        if (Array.isArray(node)) { for (const x of node) collectChars(x, acc); return acc }
        if (typeof node !== 'object') return acc
        if (typeof node.text === 'string') collectChars(node.text, acc)
        if (typeof node.content === 'string') collectChars(node.content, acc)
        else if (node.content !== undefined) collectChars(node.content, acc)
        for (const k of ('parts', 'data')) {
          if (node[k] !== undefined) collectChars(node[k], acc)
        }
        if (node.input !== undefined) {
          try { collectChars(JSON.stringify(node.input), acc) } catch { /* 循环引用等，跳过 */ }
        }
        return acc
      }
      for (const m of msgs) {
        const isLingshu = LINGSHU_SOURCES.has(m?.source?.name)
        const acc = { cjk: 0, other: 0 }
        collectChars(m?.content, acc)
        const n = acc.cjk + acc.other
        if (n <= 0) continue
        if (isLingshu) { lingshuCjk += acc.cjk; lingshuOther += acc.other }
        else { dialogCjk += acc.cjk; dialogOther += acc.other }
      }
      for (let i = msgs.length - 1; i >= 0; i--) {
        const u = msgs[i]?.metadata?.usage || msgs[i]?.usage || msgs[i]?.modelUsage
          || msgs[i]?.metadata?.modelUsage
        if (!u || typeof u !== 'object') continue
        const prompt = num(u.inputTokens ?? u.promptTokens) + num(u.cacheReadTokens)
          + num(u.cacheWriteTokens)
        const total = num(u.totalTokens)
        const used = total > 0 ? total : prompt
        if (used > 0) {
          // 盈不足：拿到真值时顺手记一组 (字符数, 真实 token)，交给 _recordCalib 拟合。
          // 用纯对话字符而不是含注入的总量：灵枢注入的体积每次都变，掺进拟合会把斜率带偏。
          _recordCalib(dialogCjk + dialogOther, used)
          return { pct: Math.min(100, Math.round(used / cfg.contextLimit * 100)),
                   source: 'usage', chars: dialogCjk + dialogOther,
                   tokens: used, limit: cfg.contextLimit }
        }
      }
      _dumpWaterDebug(msgs, { cjk: dialogCjk + lingshuCjk,
                             other: dialogOther + lingshuOther })
      // 含注入的**总**字符/词元：水位分母要用它（注入真的占上下文空间）
      const chars = dialogCjk + dialogOther + lingshuCjk + lingshuOther
      if (!chars) {
        // v3.57（保护 C）：原来这里直接 return null，守卫就此静默跳过——「以为没到水位，
        // 其实已经快满」正是要防的情况。现在至少按 system/工具固定开销给一个下限
        // （拿不到正文时它也是真实存在的成本），并标明来源，让提醒口径说实话。
        const floor = Number(cfg.systemOverheadTokens) || 0
        if (!floor) return null
        return { pct: Math.min(100, Math.round(floor / cfg.contextLimit * 100)),
                 source: 'floor', chars: 0, tokens: floor, limit: cfg.contextLimit }
      }
      // 词元折算：**官方口径优先**——中文 0.6 token/字、其他 0.3 token/字。
      // （DeepSeek 文档：1 Chinese character ≈ 0.6 token，1 English character ≈ 0.3 token）
      // 拟合值（盈不足标定过）仍可用，但只作为"整体偏差修正系数"乘在官方口径上，
      // 不再用那个一刀切的 charsPerToken=2——它对中文低估、对英文高估。
      const _fit = _readCalibFit()
      const _over = _fit ? _fit.systemOverheadTokens : (cfg.systemOverheadTokens || 0)
      const cjkTokens = (dialogCjk + lingshuCjk) * 0.6
      const otherTokens = (dialogOther + lingshuOther) * 0.3
      let body = cjkTokens + otherTokens
      if (_fit && _fit.charsPerToken > 0) {
        // 标定得到的是"每 token 多少字符"，换算成对官方口径的缩放比
        const officialRatio = chars / Math.max(1, body)
        body *= Math.max(0.5, Math.min(2.0, officialRatio / _fit.charsPerToken)) || 1
      }
      const tokens = body + _over
      return { pct: Math.min(100, Math.round(tokens / cfg.contextLimit * 100)),
               source: _fit ? 'chars+calib' : 'chars',
               chars, tokens: Math.round(tokens), limit: cfg.contextLimit }
    } catch { return null }
  }

  // ── v6.29.0（LS3-215）长上下文退化守卫（纯 JS、零依赖、不落库） ────────
  //
  // 为什么放在 JS 侧：Python 侧读会话要 zstandard（第三方），而灵枢是纯标准库定位，
  // 这个环境里 zstandard 并不存在；而 pre-step 的 decision.messages 里**本来就有**
  // 完整的对话（含上一条 assistant 回复），进程内算一遍是最便宜、最可靠的口径。
  //
  // 判据与 Python 侧 memory.max_repetition_ratio / _is_degenerate_loop 保持一致：
  //   ① 抽象重复：n∈{2,4,6,8} 里最高频 n-gram 占比（分母含全部 gram；正常中文 <0.02，
  //      退化 >0.10）——与 Python 同口径，阈值 0.10；
  //   ② 显式循环：同一 1~40 字单元连续重复 ≥20 次（如 `<当代码>`×200）；
  //   ③ 整行复读：同一行占比 ≥50%（模型卡在同一句时最典型）。
  // 短文本（<60 字符）一律不判——与 Python 侧 _is_degenerate_loop 同线。
  const LOOP_MIN_CHARS = 60

  /** 合法重复（数字/版本号/纯标点/结构符号）不进重复统计，防版本号列表误报。 */
  function isLegitGram(g) {
    const s = String(g || '')
    if (!s.trim()) return true
    if (/^[0-9.\-]+$/.test(s)) return true                    // 版本号/小数/日期
    if (/^[\s\p{P}\p{S}]+$/u.test(s)) return true             // 纯标点/符号/空白
    if (/^[ \t\n\-/\\|*#`_~>]+$/.test(s)) return true         // markdown/路径结构噪声
    return false
  }

  /** 多信号退化签名；返回 {isLoop, ratio, unit, lineRep, reason}。 */
  function loopSignature(text) {
    const s = String(text || '').trim()
    const out = { isLoop: false, ratio: 0, unit: '', lineRep: 0, reason: '' }
    if (s.length < LOOP_MIN_CHARS) return out
    let ratio = 0
    let unit = ''
    for (const n of [2, 4, 6, 8]) {
      if (s.length < n * 4) continue
      const counts = new Map()
      let total = 0
      for (let i = 0; i + n <= s.length; i += 1) {
        const g = s.slice(i, i + n)
        counts.set(g, (counts.get(g) || 0) + 1)
        total += 1
      }
      if (!total) continue
      let top = 0
      let topG = ''
      for (const [g, c] of counts) {
        if (c > top && !isLegitGram(g)) { top = c; topG = g }
      }
      const r = top / total
      if (r > ratio) { ratio = r; unit = topG }
    }
    // 显式循环：同一单元连续重复 ≥20 次（从短到长试探，同 Python 判据 2）
    let consecutive = 0
    const probeMax = Math.min(40, Math.floor(s.length / 20) + 1)
    for (let u = 1; u <= probeMax; u += 1) {
      const unitTry = s.slice(0, u)
      if (!unitTry.trim()) continue
      let times = 0
      let pos = 0
      while (pos + u <= s.length && s.slice(pos, pos + u) === unitTry) {
        times += 1
        pos += u
      }
      if (times >= 20) { consecutive = times; break }
    }
    let lineRep = 0
    const lines = s.split('\n').map((x) => x.trim()).filter(Boolean)
    if (lines.length >= 5) {
      const lc = new Map()
      for (const l of lines) lc.set(l, (lc.get(l) || 0) + 1)
      let top = 0
      for (const c of lc.values()) if (c > top) top = c
      lineRep = top / lines.length
    }
    const strong = []
    if (ratio > 0.10) strong.push(`n-gram 重复 ${(ratio * 100).toFixed(0)}%（「${unit.slice(0, 12)}」）`)
    if (consecutive >= 20) strong.push(`同一单元连续重复 ${consecutive} 次`)
    if (lineRep >= 0.5) strong.push(`同一行重复 ${(lineRep * 100).toFixed(0)}%`)
    out.ratio = Math.round(ratio * 1000) / 1000
    out.unit = unit
    out.lineRep = Math.round(lineRep * 1000) / 1000
    if (strong.length) {
      out.isLoop = true
      out.reason = strong.join('；')
    }
    return out
  }

  /** 一条消息里的纯文本（只认 text part，工具调用/结果不算）。 */
  function textOfMessage(m) {
    const parts = Array.isArray(m?.content) ? m.content : []
    let text = ''
    for (const c of parts) {
      if (c?.type === 'text' && typeof c.text === 'string' && c.text.trim()) {
        text += (text ? '\n' : '') + c.text
      }
    }
    return text
  }

  /** 取最后一条真实 assistant 文本（跳过灵枢自己注入的消息）。 */
  function lastAssistantText(msgs) {
    if (!Array.isArray(msgs)) return ''
    for (let i = msgs.length - 1; i >= 0; i -= 1) {
      const m = msgs[i]
      if (m?.role !== 'assistant') continue
      if (m?.source?.name && LINGSHU_SOURCES.has(m.source.name)) continue
      const t = textOfMessage(m)
      if (t.trim()) return t
    }
    return ''
  }

  // 注入类：只在 enter 分支追加消息，有内容才注，缓存 review 查询
  ctx.on('agent/pre-step', async (payload, next) => {
    let decision
    try {
      decision = await next()
      if (!decision || decision.kind !== 'enter') return decision
      const { agent } = payload || {}
      if (!agent) return decision

      // 上下文清理（v3.59 起默认关闭）：只清**本插件自己**注入过的旧提醒。
      // 两个要点：
      //   1. 只认 `INJECT_SOURCE`（'lingshu-cron'），绝不碰 startup 的
      //      'lingshu-startup' 记忆块，也不碰 im 的 'lingshu-im'；
      //   2. 默认不执行——删历史中段的消息会改写提示词缓存前缀，后续全部无法
      //      复用（见 DEFAULTS 里 pruneInjected 的说明）。用户显式开启才清。
      try {
        if (cfg.pruneInjected) {
          const msgs = Array.isArray(decision.messages) ? decision.messages : []
          const kept = msgs.filter((m) => m?.source?.name !== INJECT_SOURCE)
          if (kept.length !== msgs.length) {
            decision = { ...decision, messages: kept }
          }
        }
      } catch {}
      // 即记即存缓冲：只攒"本步新增"的文本——按消息 id 记游标，重复推送的旧消息
      // 不重复入缓冲（否则缓冲膨胀、extract 内容重复）。同时记录最后一条
      // assistant 文本给 usage --reply 用（usage 需要真实回复，不能传空串）。
      try {
        const msgs = Array.isArray(decision.messages) ? decision.messages : []
        if (msgs.length) {
          const buf = convo.get(agent) || { text: '', seen: [] }
          const seenIds = new Set(Array.isArray(buf.seen) ? buf.seen : [])
          let text = buf.text
          let lastAsst = lastReply.get(agent) || ''
          let batchIds = []
          for (const m of msgs) {
            // LS-109（v5.69）：extract 只收集允许的真实对话来源！
            // 工具输出、系统消息及灵枢各插件注入的内容不进对话缓冲——
            // 敏感工具输出和已有记忆块不能被再次摄入（自我吞噬）。
            if (m?.role !== 'user' && m?.role !== 'assistant') continue
            if (m?.source?.name && LINGSHU_SOURCES.has(m.source.name)) continue
            const mid = m?.id
            if (mid != null) {
              // LS-102（v5.69）：修复消息 ID 去重键——统一用 `${role}:${mid}` 规范，
              // 同一数字 id 在 user/assistant 两个角色下不再互相误判为重复。
              const normMid = `${m.role}:${mid}`
              if (seenIds.has(normMid)) continue // 上一步已攒过这条，跳过（只加增量）
              batchIds.push(normMid)
            }
            for (const c of (Array.isArray(m?.content) ? m.content : [])) {
              if (c?.type === 'text' && typeof c.text === 'string' && c.text.trim()) {
                const t = c.text.trim()
                if (m.role === 'assistant') lastAsst = t.slice(0, 4000)
                else if (m.role === 'user' && !LINGSHU_SOURCES.has(m?.source?.name)) {
                  lastUser.set(agent, t.slice(0, 400))
                }
                text += (text ? '\n' : '') + m.role + '：' + t.slice(0, 4000) + '\n'
              }
            }
          }
          // 游标：只保留最近几批的 id（防无限增长），本批新 id 全部记入
          if (batchIds.length) {
            seenIds.add(`\0batch:${JSON.stringify(batchIds)}`)
          }
          convo.set(agent, {
            text,
            seen: [...seenIds].slice(-16), // 最近 16 个批次标记足够覆盖重推场景
          })
          if (lastAsst) lastReply.set(agent, lastAsst)
        }
      } catch {}

      // 主动搭话（P1-3）：上一轮 turn-stopping 决定要说的那句，这里注入。
      // 只注入一次（取走即删）；明确标成"灵枢主动开口"，别让模型以为是用户在说话。
      if (pendingNotice.has(agent)) {
        const _say = pendingNotice.get(agent)
        pendingNotice.delete(agent)
        if (_say) {
          decision = {
            ...decision,
            messages: [...(decision.messages || []), notice(
              `${_say}\n（这句是你自己想说的，不是用户说的。自然地接着说即可；` +
              `若与本轮用户输入无关，可以简短带过，不必硬拗。）`)],
          }
        }
      }

      const n = (turns.get(agent) ?? 1)
      const brainPy = await ensureBrainPy()
      if (!brainPy) return decision
      const pythonExe = findPythonExe(cfg.python)

      // 0) 水位估算：注入与自动执行共用同一口径（宿主 usage 优先，否则
      //    「消息字符 + system/工具固定开销」）。只在需要时才算：waterGuard 关闭
      //    且 water 自动执行全关时，默认零开销。
      const waterAutoCfg = loadWaterAutoConfig()
      const waterArmed = waterAutoCfg.autoDream === true || waterAutoCfg.autoCapture === true
      const est = (cfg.waterGuard || waterArmed) ? estimateWater(agent, decision) : null
      const pct = est && Number.isFinite(est.pct) ? est.pct : null

      // ── v6.29.0（LS3-215）① 退化自愈 ② 早期省上下文 ──────────────────
      // 两件事都只追加**一条短提醒**，不落库、不改历史（避免自己成为新的重复源）。
      try {
        const _msgs = Array.isArray(decision.messages) ? decision.messages : []
        const st0 = waterState.get(agent) || { max: 0, softAt: -1, lastPct: null }
        // ① 退化自愈：上一条 assistant 回复已经在复读 → 纠正本轮写法。
        //    只在**新出现**一段退化文本时提醒（同文本不重复提），每会话封顶 3 次。
        if (cfg.loopGuard) {
          const lastText = lastAssistantText(_msgs)
          if (lastText) {
            const sig = loopSignature(lastText)
            const key = sig.isLoop ? `${lastText.length}:${lastText.slice(0, 40)}` : ''
            if (sig.isLoop && key !== st0.loopKey && (st0.loopCount || 0) < 3) {
              st0.loopKey = key
              st0.loopCount = (st0.loopCount || 0) + 1
              waterState.set(agent, st0)
              try {
                appendFileSync(join(memoryHome(), '_loop-guard.jsonl'),
                  JSON.stringify({ ts: Math.floor(Date.now() / 1000), ratio: sig.ratio,
                    line_rep: sig.lineRep, len: lastText.length, reason: sig.reason }) + '\n',
                  'utf8')
              } catch { /* 记账失败不影响纠正 */ }
              return {
                ...decision,
                messages: [..._msgs, notice(
                  `【灵枢·自愈】上一条回复已陷入重复退化（${sig.reason}）——重复会自我强化，越写越偏。\n`
                  + '本轮不要续写那一段：先用一句话说清它想表达什么，再换个结构（短要点/表格）重给要点，≤300 字。\n'
                  + '需要留住的结论先 `remember` 记一条，别靠上下文硬记。')],
              }
            }
            if (!sig.isLoop && st0.loopKey) {
              st0.loopKey = ''
              waterState.set(agent, st0)
            }
          }
        }
        // ② 早期省上下文：跨过 waterEarly 只提醒一次（60% 以上交给既有的水位守卫）。
        if (cfg.waterGuard && pct != null) {
          const early = Math.max(0, Number(cfg.waterEarly) || 0)
          if (early > 0 && pct >= early && pct < 60 && st0.earlyAt !== true) {
            st0.earlyAt = true
            waterState.set(agent, st0)
            const budget = Math.max(120, Number(cfg.replyBudgetChars) || 600)
            decision = {
              ...decision,
              messages: [..._msgs, notice(
                `【灵枢·省上下文】上下文已约 ${pct}%（早期线 ${early}%）。从本轮起换"省上下文"写法：\n`
                + `① 先结论，再补必要细节，默认 ≤${budget} 字；\n`
                + '② 要写长就拆成几步，说"继续"再写下一段——别一次倾泻（长输出最容易复读）；\n'
                + '③ 禁止重复同一句式/同一小节标题；发现自己开始复读就立刻停，改成短要点；\n'
                + '④ 里程碑/约定用 `remember` 落盘，别靠上下文硬记（滚出去就没了）。')],
            }
          }
        }
      } catch { /* 守卫异常绝不能拖住 pre-step */ }

      // 1) 水位自动执行（v3.44，默认全关）：放在 review 之前判定——review 有待确认时
      //    会提前 return，不能让它挡掉「75% 该做梦 / 90% 该逃生」的自动动作。
      //    真执行走 fire() 的后台通道，绝不 await。
      try {
        const autoNotice = runWaterAuto(agent, pct, est?.source || '', waterAutoCfg)
        if (autoNotice) {
          decision = { ...decision, messages: [...decision.messages, notice(autoNotice)] }
        }
      } catch {} // 自动执行判定异常不能拖住 pre-step

      // 2) review 提醒（v3.57 降级）：原来是"每轮 + 命令式"——「先运行 lingshu review
      //    确认或丢弃，再继续当前任务」，逼模型每次都先跑一轮工具才回答（实测多一轮
      //    工具往返 ≈ TTFT +2~4s，且用户会感觉"开局慢"）。现在：
      //      · 文案改成非命令式（"有空再看"），不再抢占回答；
      //      · 每会话最多提醒一次（reviewNoticeOnce 默认 true）；
      //      · 待审条数达到 reviewNoticeMin（默认 5）才提，零星一两条留给用户自己看。
      if (cfg.injectReview) {
        if (Date.now() - reviewCacheAt > cfg.reviewCacheMs) {
          const _rv = await runBrain(pythonExe, cfg.python, brainPy, ['review', '--json'], 15000)
          try {
            const parsed = _rv.ok && _rv.out ? JSON.parse(_rv.out) : null
            reviewCacheVal = parsed
            reviewCacheAt = Date.now()
          } catch {
            reviewCacheVal = null // JSON 损坏视作无 pending，下个缓存周期再试
            reviewCacheAt = Date.now()
          }
        }
        const memCount = (reviewCacheVal?.memories?.length ?? 0)
          + (reviewCacheVal?.knowledge?.length ?? 0)
          + (reviewCacheVal?.persona?.length ?? 0)
        // 已达下限、且没在本会话提醒过（reviewNoticeOnce=false 时每次都提）
        const alreadyNoticed = reviewNoticeAt.get(agent) === true
        const gated = cfg.reviewNoticeOnce && alreadyNoticed
        if (memCount >= Math.max(1, Number(cfg.reviewNoticeMin) || 1) && !gated) {
          reviewNoticeAt.set(agent, true)
          return {
            ...decision,
            messages: [...decision.messages, notice(
              `【灵枢审核】有 ${memCount} 条 AI 整理的记忆待确认（不急，有空 \`lingshu review\` 看一眼即可，不影响当前任务）。`,
            )],
          }
        }
      }

      // 3) 水位守卫（v3.01 设计 / v3.23 修估算口径）：用上面算好的 est/pct，
      //    首次跨过 60/75/90 各注入一条带真实数字的提醒。
      //    另加软自检：每 waterCheckTurns 轮若还没跨阈值，也戳一下，防止估算偏低时永远不响。
      if (cfg.waterGuard) {
        const st = waterState.get(agent) || { max: 0, softAt: -1, lastPct: null }
        if (pct != null) {
          // v3.57（保护 A 的写入端）：把真实水位落成 HOME/_pressure.json，注入侧
          // （memory.build_injection 读 core.read_pressure）据此整体降档。
          // 每跨 5 个百分点或跨档时写一次，避免每步都写盘；失败静默（不能拖住 pre-step）。
          writePressure(pct, est?.source || 'unknown', st.max || 0, est, agent?.id || agent?.name || '')

          // v3.57（保护 B）：95 / 98 两个硬档。90 仍是"建议"（用户可能还想继续干活），
          // 95 改命令式，98 起自动做**无破坏性**自救（auto-archive 只打归档标记、
          // diagnose 只报告），绝不自动 capture（拿不到原文）也绝不 purge（物理删除）。
          const th = pressureThresholds()
          if (pct >= th.force_at) {
            // LS-098（v5.71）：高水位自救每个档位只执行一次！
            // 旧实现先 await runForceActions 再检查 forceAt 消费状态——
            // 连续 99% 时每个 pre-step 都会重复启动子进程（auto-archive 风暴）。
            // 现在先检查档位消费状态，已执行过就只提示不再跑。
            if (st.forceAt === true) {
              return decision
            }
            const did = await runForceActions(pythonExe, brainPy)
            st.forceAt = true
            waterState.set(agent, st)
            return {
              ...decision,
              messages: [...decision.messages, notice(
                `【灵枢·水位 ${pct}%】已到强制自救线（${th.force_at}%），已自动执行无破坏性压缩：${did || '无可用动作'}。`
                + `现在只做三件事之一：① 让用户确认封存 capture；② 结束本轮话题；③ 继续也得先说明风险。不要再开新话题。`,
              )],
            }
          }
          if (pct >= th.hard_at && st.hardAt !== true) {
            st.hardAt = true
            waterState.set(agent, st)
            return {
              ...decision,
              messages: [...decision.messages, notice(
                `【灵枢·水位 ${pct}%】已过硬线（${th.hard_at}%）：立刻先跑 \`python scripts/brain.py dream --auto\``
                + `（或 \`auto-archive\`），压缩完再继续。不做压缩就继续对话，后面的内容很可能被宿主截断。`,
              )],
            }
          }

          const step = pct >= 90 ? 90 : pct >= 75 ? 75 : pct >= 60 ? 60 : 0
          if (step > (st.max || 0)) {
            st.max = step
            waterState.set(agent, st)
            const _cc = await runBrain(pythonExe, cfg.python, brainPy, ['check-context', '--used', String(pct)], 15000)
            const text = _cc.ok && _cc.out ? _cc.out.trim() : ''
            if (text) {
              return { ...decision, messages: [...decision.messages, notice(text)] }
            }
          }
          // 软自检（v3.59 重写）：原来"每 waterCheckTurns 轮无条件注入一条"，实测
          // 水位才 14% 也照发，用户会看到"没压缩却还在注入上下文"。现在只在
          // **确有变化**时提醒，其余情况只记账不占上下文：
          //   ① 从没测过水位（本会话首次拿到估算）；
          //   ② 估算比上次提醒时涨了 ≥10 个百分点（真的在变满）；
          //   ③ 距上次提醒已过 waterCheckTurns 轮，**且**确实在涨（≥2 个百分点）。
          // 另：文案里不再叫模型去跑 check-context——那会多一次工具往返，而这条
          // 提醒本身通常没到需要动作的程度。
          const every = Math.max(0, Number(cfg.waterCheckTurns) || 0)
          const lastPct = Number.isFinite(st.lastPct) ? st.lastPct : null
          const grew = lastPct === null ? Infinity : pct - lastPct
          const turnsSince = Number.isFinite(st.softAt) && st.softAt > 0 ? n - st.softAt : Infinity
          const worthNoticing = lastPct === null
            || grew >= 10
            || (every > 0 && turnsSince >= every && grew >= 2)
          if (worthNoticing && step === 0 && n > 0 && st.softAt !== n) {
            st.softAt = n
            st.lastPct = pct
            waterState.set(agent, st)
            return {
              ...decision,
              messages: [...decision.messages, notice(
                // v6.32.5（LS3-218）：≥60% 改"模型自主驱动"口径——
                // 不再只说"正常继续"，而是给出**判断依据**让 AI 自己决定何时做梦；
                // 75% 的硬兜底与 90% 逃生保持不变（见下方 waterAuto 段）。
                pct >= 60
                  ? `【灵枢·水位】上下文估算约 ${pct}%（来源：${est.source}）。`
                    + '已过清点线：如果本轮该记的东西都落盘了、也确认没有未收尾的线索，'
                    + '可以自主跑 `python scripts/brain.py dream --auto` 压缩（省 token 且不丢要点）；'
                    + '如果还有事没做完，先做完再说——75% 会自动兜底，不必现在打断。'
                  : `【灵枢·水位】上下文估算约 ${pct}%（来源：${est.source}）。还没到清点线，正常继续即可。`
              )],
            }
          }
          // 不提醒也要更新"上次见过的水位"，下次才有得比
          if (lastPct !== pct) {
            st.lastPct = pct
            waterState.set(agent, st)
          }
        } else {
          waterState.set(agent, st)
        }
      }

      return decision
    } catch {
      // next() 可能已跑过，异常只能吞掉，返回已得的 decision（可能为 undefined）
      return decision
    }
  })

  // 插件卸载/进程退出前把脏状态刷盘，避免节流窗口内的轮数/任务标记丢失
  const flushOnExit = () => { try { stateSaver.flushNow() } catch {} }
  // ★ #25：agent 结束时除了刷盘，还要**清掉该 agent 的运行时表**。
  //   原来只 flushNow() 不清表 → 8 个以 agent 为键的 Map
  //   （turns/convo/lastReply/lastUser/pendingNotice/waterState/
  //     reviewNoticeAt/waterAutoState）只增不删，长驻进程里会话越开越多，
  //   内存只涨不落；其中 convo 单条最多留 200KB 文本（审计 plugin.js:511）。
  //   注意：清表不影响已落盘的 state，只丢弃"这个 agent 的进程内缓存"。
  ctx.on('agent/dispose', (payload) => {
    flushOnExit()
    const a = payload?.agent
    if (!a) return
    for (const m of [turns, convo, lastReply, lastUser, pendingNotice,
                     waterState, reviewNoticeAt, waterAutoState]) {
      try { m.delete(a) } catch {}
    }
  })
  try { process.on('exit', flushOnExit) } catch {}
}
