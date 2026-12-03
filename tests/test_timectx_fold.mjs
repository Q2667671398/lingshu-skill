// TIME-CTX 单元测试：node --test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { foldTimeContext } from '../cordis-plugin/lingshu-startup/time-context-fold.js'

function tcMsg(turn, ts, id) {
  return {
    id,
    role: 'user',
    content: [{ type: 'text', text: `Time sampled while preparing turn ${turn}, step 1: ${ts}[Asia/Shanghai]` }],
    source: { kind: 'time-context' },
    data: { turn },
  }
}

test('历史轮的 time-context 被归并，最近 2 轮保留', () => {
  const msgs = [
    tcMsg(1, '2026-12-03T10:00:00+08:00', 't1'),
    { id: 'u1', role: 'user', content: [{ type: 'text', text: '你好' }] },
    tcMsg(2, '2026-12-03T11:00:00+08:00', 't2'),
    tcMsg(3, '2026-12-03T12:00:00+08:00', 't3'),
    { id: 'u2', role: 'user', content: [{ type: 'text', text: '继续' }] },
    tcMsg(4, '2026-12-03T13:00:00+08:00', 't4'),   // 最近轮（currentTurn=4，keep 2 轮）
    tcMsg(5, '2026-12-03T14:00:00+08:00', 't5'),   // 最近轮
  ]
  const decision = { messages: msgs }
  const r = foldTimeContext(decision, 5)
  assert.equal(r.ok, true)
  assert.equal(r.changed, true)
  assert.equal(r.folded, 3)          // turn 1/2/3 的三条被归并
  const out = decision.messages
  // 占位 1 条 + u1 + u2 + 保留的 t4/t5 = 5 条
  assert.equal(out.length, 5)
  const ph = out.find((m) => m.id === 'lingshu-timectx-fold')
  assert.ok(ph, '占位存在')
  assert.match(ph.content[0].text, /10:00:00/)
  assert.match(ph.content[0].text, /12:00:00/)   // 首末时间
  // 最近轮原样保留
  assert.ok(out.some((m) => m.id === 't4'))
  assert.ok(out.some((m) => m.id === 't5'))
})

test('无 time-context 时零改动', () => {
  const msgs = [{ id: 'a', role: 'user', content: [{ type: 'text', text: 'hi' }] }]
  const decision = { messages: msgs }
  const r = foldTimeContext(decision, 1)
  assert.equal(r.changed, false)
  assert.equal(decision.messages.length, 1)
})

test('currentTurn 未知时不误删最近消息（全部归并为保守策略之外）——无 turn 信息则不折叠', () => {
  const msgs = [tcMsg(1, '2026-12-03T10:00:00+08:00', 't1')]
  // currentTurn 未传：无法判断远近 → 不折叠（保守）
  const decision = { messages: msgs }
  const r = foldTimeContext(decision, undefined)
  assert.equal(r.changed, false)
})
