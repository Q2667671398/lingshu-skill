// 灵枢 · 上下文压力采集器
//
// 为什么需要它：DSH 宿主注入的"上下文估算约 X%（来源：chars）"是字符粗估，
// 实测偏低（用户看到 14%、真实 39%）。DSH 官方有准确的 token 计量服务：
//   ctx.tokenMeter.contextPressure(session) -> { pressureTokens, contextWindow }
// 但灵枢主体是 Python 进程（brain.py），拿不到 Cordis ctx。本模块在 DSH 插件层
// （JS，有 ctx）每步读一次准确压力，写到 HOME/.context-pressure.json，
// brain.py check-context / startup 注入再读这个文件——补上"没实时上下文可测"的缺口。
//
// 设计约束：
// - 只读 DSH 服务、只写 HOME 下一个小 JSON；绝不改 profile/注入文本；
// - 任何异常都吞掉（pre-step 是 wrapping 监听器，抛异常会破坏请求）；
// - ctx.tokenMeter 不存在（旧版 DSH/未挂载）时静默跳过，写 availability=false 让 Python 侧知道。

import { readFileSync, rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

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

/**
 * 采集一次上下文压力并落盘。由 startup 插件在 agent/pre-step 里调用。
 * @param ctx Cordis 上下文（需有 tokenMeter 服务）
 * @param agent 当前 agent（用于取 session）
 */
/**
 * 会话 id → 压力样本文件名里的那段。**读写两侧必须共用这一个函数**。
 * v6.41.59：原来读路径用 `slice(-40)`、写路径用「前16字符+FNV-1a」，
 * 两者对不上 → readPressureSample(sessionId) 永远读不到本会话样本，
 * 静默退回全局旧文件（多会话并行时就是串味）。
 */
export function pressureSid(sessionId) {
  const raw = String(sessionId ?? 'default').replace(/[^a-zA-Z0-9_-]/g, '_')
  if (raw.length <= 40) return raw
  let h = 0x811c9dc5
  for (let i = 0; i < raw.length; i++) {
    h ^= raw.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return `${raw.slice(0, 16)}_${h.toString(16)}`
}

export function sampleContextPressure(ctx, agent) {
  // LS2-144（v5.92）：500ms 短效磁盘缓存——一秒内同会话多次采集（多轮 pre-step）
  // 直接复用上次结果，降低重复读 tokenMeter + 写盘的开销。
  const out = {
    ts: Math.floor(Date.now() / 1000),
    available: false,
    source: 'token-meter',
    pressure_tokens: null,
    context_window: null,
    pct: null,
  }
  let file = ''
  try {
    const dir = memoryHome()
    const session = agent?.session ?? null
    // LS-096（v5.68）：按会话隔离 tokenMeter 压力快照！
    // 旧实现所有会话共用一个 .context-pressure.json，A 会话的水位会触发 B 会话自救。
    // v6.40.1 修：原来 `.slice(-40)` 从**尾部**截 40 位——会话 id 一旦超过 40 字符，
    // 前面的 "sess" 被砍掉，只剩 "ion-<uuid>"，于是文件名变成
    // `.context-pressure-ion-3953d6f7-….json`（实测记忆库里堆了 8 个这种残片，
    // 每个会话轮次还在新增，把备份永久文件数一路撑大）。
    // 改成：保留可读前缀 + 稳定短哈希（同一 id 恒定映射同一文件名，不产生新碎片）。
    const _sid = pressureSid(session?.id ?? session ?? 'default')
    file = join(dir, `.context-pressure-${_sid}.json`)
    // LS2-144：短效缓存命中检查（500ms 内的缓存读盘复用）
    try {
      const prev = JSON.parse(readFileSync(file, 'utf8'))
      if (prev && Date.now() / 1000 - Number(prev.ts) < 0.5) {
        prev._cached = true
        return prev
      }
    } catch { /* 无缓存或损坏：正常采集 */ }
    const meter = typeof ctx?.get === 'function' ? ctx.get('tokenMeter') : (ctx?.tokenMeter ?? null)
    if (!meter || typeof meter.contextPressure !== 'function' || !session) {
      out.reason = 'tokenMeter 服务或 session 不可用（旧版 DSH 或未挂载）'
      return write(file, out)
    }
    const snap = meter.contextPressure(session) || {}
    let p = Number(snap.pressureTokens)
    const w = Number(snap.contextWindow)

    // ★ 官方还有更强的一个接口：measure(session) 直接给出"下一次请求"的总 token
    //   （token-meter 的 totalTokens，含 surface 重算 + 工具 schema 估算）。
    //   为什么用它：pressureTokens 依赖 provider 上报，新路由/首轮常常缺省；
    //   totalTokens 只要 route 声明了窗口就能算，更早可用、也更贴近"马上要发的那份"。
    //   只在它大于已上报值时才采用（宁可保守，不要比真值更小）。
    try {
      if (typeof meter.measure === 'function') {
        const m = meter.measure(session)
        const total = Number(m?.totalTokens)
        if (Number.isFinite(total) && total > 0 && (!Number.isFinite(p) || total > p)) {
          p = total
          out.source = 'token-meter:measure'
        }
      }
    } catch { /* measure 失败不影响主路径 */ }

    out.available = Number.isFinite(p) && Number.isFinite(w) && w > 0
    if (out.available) {
      out.pressure_tokens = Math.max(0, Math.round(p))
      out.context_window = Math.round(w)
      out.pct = Math.min(100, Math.max(0, Math.round((p / w) * 1000) / 10))
    } else {
      out.reason = 'provider 还没上报 usage / route 未声明窗口（字段缺省）'
    }
  } catch (e) {
    out.reason = `采集失败：${e?.message || String(e)}`.slice(0, 200)
  }
  return write(file, out)
}

function write(file, out) {
  try {
    if (!file) return out
    const body = JSON.stringify(out, null, 2) + '\n'
    writeFileSync(file, body, 'utf8')
    // 同时回写"当前活跃会话"的全局文件：Python 侧（brain.py）只认这一份，
    // 不再需要扫目录/比 mtime 猜是哪个会话——猜错会读到别的会话的水位
    // （实测三个会话并行时，报 11% 而真实 69%）。
    try {
      writeFileSync(join(memoryHome(), '.context-pressure.json'), body, 'utf8')
    } catch { /* 全局文件写失败不影响 per-session 结果 */ }
  } catch { /* 写失败不影响请求 */ }
  return out
}

/**
 * 新会话启动时清掉上个会话留下的样本（P9 #57）。
 *
 * 为什么需要：`agent/created` 生成 startup 文本时，`.context-pressure.json`
 * 还是**上个会话** pre-step 写的（本会话 pre-step 尚未运行）。不清掉的话，
 * 全新会话会显示"水位 90%（本会话实测）"——误导 AI 在空会话里做梦/封存。
 * 清掉后首轮诚实显示"未知（本次尚未测量）"，pre-step 再写本会话真实值。
 */
export function clearContextPressure() {
  // LS-096（v5.68）：同时清理所有 per-session 压力文件
  try {
    rmSync(join(memoryHome(), '.context-pressure.json'), { force: true })
    const dir = memoryHome()
    const fs = require('fs')
    for (const f of fs.readdirSync(dir)) {
      if (f.startsWith('.context-pressure-') && f.endsWith('.json')) {
        rmSync(join(dir, f), { force: true })
      }
    }
  } catch { /* 清不掉也不影响：首轮只是显示旧值 */ }
}

/**
 * 读当前水位样本（不采集，只读盘）。
 *
 * 为什么需要：agent/created 里"先采样、采到就不清"的逻辑要判断样本是否可用，
 * 采样函数本身会写盘——这里提供一个纯读的出口，避免为判断而多写一次盘。
 * 返回 null = 文件不存在/读不了；否则返回解析后的 JSON（可能 available=false）。
 */
export function readPressureSample(sessionId) {
  try {
    // LS-096: 优先读 per-session 文件，无 sessionId 时读全局旧格式
    if (sessionId) {
      const _sid = pressureSid(sessionId)
      const p = join(memoryHome(), `.context-pressure-${_sid}.json`)
      if (p && existsSync(p)) {
        return JSON.parse(readFileSync(p, 'utf8'))
      }
    }
    const raw = readFileSync(join(memoryHome(), '.context-pressure.json'), 'utf8')
    return JSON.parse(raw)
  } catch {
    return null
  }
}
