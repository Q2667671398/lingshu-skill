/**
 * TIME-CTX（v5.47）：time-context 时间戳消息的折叠与去重。
 *
 * 背景（2026-12-03 调研）：
 * DSH 宿主每轮在 user 消息前注入一条 `source.kind === 'time-context'` 的时间戳
 * 样本（"Time sampled while preparing turn N..."，~200-400 字符/条）。长会话里
 * 这类消息越积越多（实测 128 条 ≈ 3-5 万字符），但信息量极低——历史轮次的精确
 * 采样时间几乎从不被引用。两个代价：
 *   1. token 浪费：每条 50-100 token，100+ 条就是 5000-10000 token 的死重；
 *   2. 缓存失效：每条的时间戳都不同 → KV 前缀缓存从第一条 time-context 起失效，
 *      每轮请求的实际计费输入变长。
 *
 * 业界对标（prompt caching 最佳实践，Anthropic/OpenAI 通用原则）：
 *   - 动态数据（时间戳）应集中放在上下文末尾或完全省略，不要散布在历史中间；
 *   - 历史消息应保持字节级稳定以命中前缀缓存；
 *   - 模型真正需要的"现在几点"只在最新一条里，历史时间戳无引用价值。
 *
 * 实现（本模块，pre-step 阶段应用，与 applyFolds 同级）：
 *   把「非最近 N 轮」的 time-context 消息替换成一条合并占位（只保留首末时间），
 *   工具结果等安全检查与 applyFolds 相同——time-context 是纯文本 user 消息，
 *   不含 tool-call，无悬挂引用风险。默认开启（cfg.timeCtxFold !== false）。
 */

const TIMECTX_SOURCE = 'time-context'
const KEEP_RECENT_TURNS = 2   // 最近 2 轮的 time-context 保留原样（最新时间可能被引用）

function isTimeContext(m) {
  const src = m?.source?.kind ?? m?.data?.source?.kind ?? m?.message?.source?.kind
  return src === TIMECTX_SOURCE
}

/** 从 time-context 消息文本里抽时间戳（"Time sampled ...: 2026-12-03T19:53:36+08:00"）。 */
function timeOf(m) {
  const c = m?.content
  const text = typeof c === 'string' ? c
    : Array.isArray(c) ? (c.find((p) => p?.type === 'text')?.text || '') : ''
  const match = /(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})/.exec(String(text))
  return match ? match[1] : ''
}

/**
 * 把历史轮次的 time-context 消息合并成一条占位。
 * @returns {ok, changed, folded, reason?}
 */
export function foldTimeContext(decision, currentTurn) {
  const msgs = Array.isArray(decision?.messages) ? decision.messages : null
  if (!msgs || !msgs.length) return { ok: true, changed: false, folded: 0 }

  // 按 turn 分组收集 time-context；currentTurn 之后的（最近轮）保留。
  // currentTurn 未知时不折叠（保守）：无法判断远近，宁可留着也不误删最近时间。
  if (typeof currentTurn !== 'number') {
    return { ok: true, changed: false, folded: 0, reason: 'currentTurn 未知，保守跳过' }
  }
  const victims = []           // 待折叠的消息引用
  let firstTs = '', lastTs = ''
  for (const m of msgs) {
    if (!isTimeContext(m)) continue
    const t = m?.data?.turn ?? m?.turn
    if (typeof t !== 'number') continue   // 归属不明的消息不折叠
    if (t > currentTurn - KEEP_RECENT_TURNS) {
      continue   // 最近轮保留
    }
    victims.push(m)
    const ts = timeOf(m)
    if (!firstTs && ts) firstTs = ts
    if (ts) lastTs = ts
  }
  if (!victims.length) return { ok: true, changed: false, folded: 0 }

  const savedChars = victims.reduce((acc, m) => {
    const c = m?.content
    return acc + (typeof c === 'string' ? c.length
      : Array.isArray(c) ? c.reduce((a, p) => a + (p?.text ? String(p.text).length : 0), 0) : 0)
  }, 0)

  const placeholder = {
    id: 'lingshu-timectx-fold',
    role: 'user',
    content: [{
      type: 'text',
      text: `【历史时间戳已归并】本会话更早 ${victims.length} 轮的采样时间：${firstTs || '（早前）'} → ${lastTs || '（同前）'}。各轮具体时间戳不再逐条保留——需要某轮的精确时间请看该轮消息的上下文。`,
    }],
    source: { kind: 'skill-invocation', name: 'lingshu-timectx-fold', form: 'instructions' },
  }

  // 替换：第一条 victim 换成占位，其余直接删除
  const out = []
  let placed = false
  for (const m of msgs) {
    if (victims.includes(m)) {
      if (!placed) { out.push(placeholder); placed = true }
      continue
    }
    out.push(m)
  }
  decision.messages = out
  return { ok: true, changed: true, folded: victims.length, savedChars }
}
