// 灵枢 · 上下文折叠应用器（v5.34）
//
// 分工：Python 侧（app_context.py）负责**生成摘要并记账**——把某一整轮
// 压成五段式摘要，写进 HOME/context-folds.json；本模块只负责在
// agent/pre-step 把账本里「生效中」的那些轮从 decision.messages 里替换掉。
//
// 为什么按「整轮」而不是任意消息区间：
//   · 折叠会改写提示词缓存前缀，删中段等于让后续全部失效（cron 的
//     pruneInjected 注释里记过这个坑）；
//   · 更危险的是把 assistant 的工具调用和它的 tool 结果拆开——上游会 400。
//     整轮替换天然不会产生悬挂的 toolCallId。
//
// 安全约束：
//   · 只按消息 id 匹配（UUID 天然按会话隔离，不会串会话）；
//   · 每次 pre-step 都重放同一份账本 → 结果确定（宿主每步重发历史也不漂）；
//   · 若某个保留消息引用了被折叠轮里的工具调用 → 整条折叠跳过（宁可不压）；
//   · 任何异常吞掉，绝不让 pre-step 冒泡；默认关闭，需 cfg.contextFold=true。

import { readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const FOLD_SOURCE = 'lingshu-fold'
const asText = (v) => String(v ?? '').trim()

// 宿主 checkpoint 只提示一次（每进程），避免每步刷日志。
let hostCheckpointNoted = false
function noteHostCheckpointOnce() {
  if (hostCheckpointNoted) return
  hostCheckpointNoted = true
  try {
    console.log('[lingshu] 检测到宿主 compaction checkpoint：本次不折叠（让位给宿主压缩）')
  } catch { /* 忽略 */ }
}

function memoryHome() {
  const env = asText(process.env.BRAIN_MEMORY_HOME)
  if (env) return env
  const base = join(homedir(), '.brain-memory')
  try {
    const ptr = asText(readFileSync(join(base, '.home'), 'utf8'))
    if (ptr) return ptr
  } catch { /* 没有指针就用默认目录 */ }
  return base
}

function loadFolds() {
  try {
    const raw = readFileSync(join(memoryHome(), 'context-folds.json'), 'utf8')
    const doc = JSON.parse(raw)
    return doc && Array.isArray(doc.folds) ? doc : { version: 1, folds: [] }
  } catch {
    return { version: 1, folds: [] }
  }
}

function saveFolds(doc) {
  try {
    writeFileSync(join(memoryHome(), 'context-folds.json'),
      JSON.stringify(doc, null, 2), 'utf8')
  } catch { /* 写失败不影响本步 */ }
}

/** 一条消息里声明的 tool-call id 们（assistant 侧）。 */
function toolCallIdsOf(msg) {
  const out = []
  const c = msg?.content
  if (Array.isArray(c)) {
    for (const p of c) {
      if (p && typeof p === 'object' && p.type === 'tool-call' && p.id) out.push(String(p.id))
    }
  }
  return out
}

/**
 * 把账本里生效中的折叠应用到 decision.messages。
 * @returns {ok:boolean, changed:boolean, folded:number, reason?:string}
 */
export function applyFolds(decision, maxChars = 1600) {
  const msgs = Array.isArray(decision?.messages) ? decision.messages : null
  if (!msgs || !msgs.length) return { ok: true, changed: false, folded: 0 }

  // §54 与宿主 compaction 协同：宿主有自己的压缩（dsh-compaction），它把一段 surface 换成
  // 一条带 `source.kind === 'compact-checkpoint'` 的用户消息。若宿主已经压过，我们再压就是
  // **重复压缩**——不但省不了多少，还可能把宿主的摘要再摘要一次，越压越糊。
  // 所以：只要本次请求里出现 hub 的 checkpoint，就让位给宿主（只记一次日志，不打扰）。
  try {
    const hasHostCheckpoint = msgs.some((m) => {
      // LS-114（v5.69）：识别顶层 checkpoint 来源！
      // 旧代码只检查 m.data.source / m.data.message.source——宿主在某些路径下
      // 把 source 挂在**消息顶层**（m.source），这类 checkpoint 会被漏检，
      // 导致宿主已压缩我们又重复折叠。现在三个位置都查。
      const d = m?.data
      const src = d?.source ?? d?.message?.source ?? m?.source
      return src && src.kind === 'compact-checkpoint'
    })
    if (hasHostCheckpoint) {
      noteHostCheckpointOnce()
      return { ok: true, changed: false, folded: 0, reason: 'host-compacted' }
    }
  } catch { /* 检测失败就当没有，继续按老逻辑 */ }

  const doc = loadFolds()
  const active = doc.folds.filter(
    (f) => f && !f.restored && asText(f.summary) && Array.isArray(f.message_ids) && f.message_ids.length,
  )
  if (!active.length) return { ok: true, changed: false, folded: 0 }

  // 消息 id → 归属的折叠
  const byId = new Map()
  for (const f of active) {
    for (const id of f.message_ids) byId.set(String(id), f)
  }

  // 安全检查：被折叠消息里声明的 tool-call id，若仍被「保留」的消息引用，
  // 说明这次折叠会留下悬挂的工具结果（上游 400）→ 该折叠整条跳过。
  const droppedCalls = new Map()   // callId -> foldId
  for (const m of msgs) {
    if (!byId.has(String(m?.id))) continue
    const f = byId.get(String(m?.id))
    for (const cid of toolCallIdsOf(m)) droppedCalls.set(cid, f.id)
  }
  const broken = new Set()
  for (const m of msgs) {
    if (byId.has(String(m?.id))) continue
    const cid = m?.toolCallId ? String(m.toolCallId) : ''
    if (cid && droppedCalls.has(cid)) broken.add(droppedCalls.get(cid))
  }

  const usable = new Map()
  for (const f of active) {
    if (!broken.has(f.id)) usable.set(f.id, f)
  }
  if (!usable.size) return { ok: true, changed: false, folded: 0, reason: '工具配对保护，全部跳过' }

  const emitted = new Set()
  const out = []
  let folded = 0
  let changed = false
  for (const m of msgs) {
    const f = usable.get(byId.get(String(m?.id))?.id)
    if (!f) { out.push(m); continue }
    if (!emitted.has(f.id)) {
      emitted.add(f.id)
      const sum = asText(f.summary).slice(0, Math.max(120, maxChars))
      const digest = asText(f.tool_digest)
      const body = digest ? `${sum}\n工具：${digest}` : sum
      out.push({
        id: `fold-${f.id}`,
        role: 'user',
        content: [{
          type: 'text',
          text: `【已压缩的历史 · 第${f.turn ?? '?'}轮】\n${body}\n`
            + `（这段原文已折叠；需要细节时用 \`context search\` / \`context unfold ${f.id}\` / `
            + `\`brain.py recall-raw <记忆id>\` 取回）`,
        }],
        source: { kind: 'skill-invocation', name: FOLD_SOURCE, form: 'instructions' },
      })
      folded += 1
    }
    changed = true
  }
  if (!changed) return { ok: true, changed: false, folded: 0 }

  // 首次真正应用后回写 applied（只写一次，避免每步 IO）
  let dirty = false
  for (const f of usable.values()) {
    if (!f.applied) { f.applied = true; dirty = true }
  }
  if (dirty) saveFolds(doc)

  decision.messages = out
  return { ok: true, changed: true, folded }
}
