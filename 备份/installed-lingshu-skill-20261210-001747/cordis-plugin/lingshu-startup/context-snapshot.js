// 灵枢 · APP 上下文快照采集器（v5.34 新增）
//
// 为什么需要它：灵枢原先只能读到 `.context-pressure.json` 里的两个数字
// （pressureTokens / contextWindow）。它知道"水位多高"，但完全不知道
// "上下文里有什么"——几条消息、谁说的、多大、哪些是灵枢自己注入的、
// 哪些段落可以折叠压缩。于是压缩只能靠宿主自带的粗暴截断，或者靠用户手工开新会话。
//
// 本模块把 agent/pre-step 里拿得到的 `decision.messages`（构建完、请求前）
// 摘成一份**只读描述快照**写到 HOME/.app-context.json，给 brain.py 的
// `context` 命令和面板读。它不改 messages、不阻塞请求、不抛异常。
//
// 与 billion-context 的关系：不依赖它、不做兼容层。这里只是把同一类事实
// （上下文构成）变成灵枢自己能查、后面能据以决策的本地数据。
//
// 设计约束：
// - 只读 decision，绝不改写（改写留给后续的折叠模块单独负责）；
// - 每个 step 都算，但按"消息数变化 / 超过 20 秒"节流落盘，避免高频 IO；
// - 任何异常吞掉；写盘失败只影响这份快照，绝不影响请求。

import { readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const MAX_LISTED = 600        // 快照里最多列多少条消息（够定位，不至于文件过大）
const MIN_INTERVAL_MS = 20000 // 最短落盘间隔

const asText = (v) => String(v ?? '').trim()

/** 记忆目录：BRAIN_MEMORY_HOME > ~/.brain-memory/.home 指针 > ~/.brain-memory。 */
function memoryHome() {
  const env = asText(process.env.BRAIN_MEMORY_HOME)
  if (env) return env
  const base = join(homedir(), '.brain-memory')
  try {
    const ptr = asText(readFileSync(join(base, '.home'), 'utf8'))
    if (ptr) return ptr
  } catch { /* 没有指针文件就用默认目录 */ }
  return base
}

function asArray(v) { return Array.isArray(v) ? v : [] }

/** 一条消息的文本总长度（只数真正的 text 段，别把 base64 图片算成文本）。 */
function textChars(msg) {
  let n = 0
  for (const c of asArray(msg?.content)) {
    if (c && c.type === 'text' && typeof c.text === 'string') n += c.text.length
  }
  if (!n && typeof msg?.content === 'string') n = msg.content.length
  return n
}

/** 这条消息里是否带工具调用 / 是否是工具结果（这两类不能随便折叠，否则 400）。 */
function isToolish(msg) {
  if (msg?.role === 'tool') return true
  for (const c of asArray(msg?.content)) {
    const t = asText(c?.type).toLowerCase()
    if (t.includes('tool')) return true
  }
  return false
}

/** 灵枢自己注入的（startup / cron / im / guard）——折叠前要先认出来。 */
function isLingshuInjected(msg) {
  const name = asText(msg?.source?.name)
  return name.startsWith('lingshu')
}

/**
 * 采集一次 APP 上下文快照。由 startup 插件在 agent/pre-step 里调用。
 * @param {object} decision pre-step 的决策对象（含 messages）
 * @param {object} agent    当前 agent（用于取 session 标识）
 */
export function sampleAppContext(decision, agent) {
  try {
    const msgs = asArray(decision?.messages)
    if (!msgs.length) return null

    const byRole = {}
    const bySource = {}
    let chars = 0
    let toolCalls = 0
    let toolResults = 0
    let folded = 0

    const listed = []
    const start = Math.max(0, msgs.length - MAX_LISTED)
    for (let i = 0; i < msgs.length; i++) {
      const m = msgs[i]
      const role = asText(m?.role) || 'unknown'
      byRole[role] = (byRole[role] || 0) + 1
      const src = asText(m?.source?.name) || 'host'
      bySource[src] = (bySource[src] || 0) + 1
      const n = textChars(m)
      chars += n
      if (isToolish(m)) {
        if (role === 'tool') toolResults += 1
        else toolCalls += 1
      }
      // 折叠候选：人/助理的纯文本、不是灵枢注入、不是工具相关
      const foldable = (role === 'user' || role === 'assistant')
        && !isLingshuInjected(m) && !isToolish(m) && n > 0
      if (i >= start) {
        listed.push({
          i,
          id: asText(m?.id).slice(0, 24),
          role,
          chars: n,
          src,
          foldable,
        })
      }
    }

    // 连续可折叠段：>=4 条才算一段（零散折叠没价值，还会碎掉缓存前缀）
    let runs = 0
    let runMsgs = 0
    let cur = 0
    let curChars = 0
    let bestMsgs = 0
    let bestChars = 0
    const flush = () => {
      if (cur >= 4) { runs += 1; runMsgs += cur }
      if (cur > bestMsgs) { bestMsgs = cur; bestChars = curChars }
      cur = 0
      curChars = 0
    }
    for (const it of listed) {
      if (it.foldable) { cur += 1; curChars += it.chars } else flush()
    }
    flush()

    const session = asText(agent?.session?.id || agent?.session?.sessionId || '').slice(0, 32)

    const snap = {
      ts: Math.floor(Date.now() / 1000),
      available: true,
      source: 'app-pre-step',
      session,
      totals: {
        messages: msgs.length,
        characters: chars,
        by_role: byRole,
        tool_calls: toolCalls,
        tool_results: toolResults,
      },
      sources: bySource,
      foldable: {
        runs,
        messages: runMsgs,
        characters: bestChars,
        longest_run: bestMsgs,
      },
      listed_from: start,
      truncated: start > 0,
      messages: listed,
    }
    return throttledWrite(snap)
  } catch {
    return null
  }
}

// 节流：消息数没变且距上次落盘不足 20 秒，就不写。
let _last = { ts: 0, count: -1 }

function throttledWrite(snap) {
  const now = Date.now()
  if (snap.totals.messages === _last.count && now - _last.ts < MIN_INTERVAL_MS) return snap
  _last = { ts: now, count: snap.totals.messages }
  try {
    const file = join(memoryHome(), '.app-context.json')
    writeFileSync(file, JSON.stringify(snap) + '\n', 'utf8')
  } catch { /* 写失败只影响快照，不影响请求 */ }
  return snap
}
