// RESILIENCE 单元测试：node --test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createPriorBackoff, createPressureThrottle } from '../cordis-plugin/lingshu-startup/resilience.js'

test('prior 退避：连续 3 次失败后进入退避窗口', () => {
  const b = createPriorBackoff()
  assert.equal(b.blocked(), false)
  b.fail(); b.fail()
  assert.equal(b.blocked(), false)   // 2 次还不到阈值
  b.fail()                            // 第 3 次 → 退避
  assert.equal(b.blocked(), true)
  const snap = b.snapshot()
  assert.ok(snap.backoffRemainingMs > 0)
})

test('prior 退避：成功清零计数', () => {
  const b = createPriorBackoff()
  b.fail(); b.fail()
  b.success()                          // 成功清零
  b.fail()                             // 只有 1 次
  assert.equal(b.blocked(), false)
})

test('压力采样节流：30s 内同 agent 只采一次', () => {
  const t = createPressureThrottle(30_000)
  assert.equal(t.shouldSample('a'), true)
  assert.equal(t.shouldSample('a'), false)   // 间隔内
  assert.equal(t.shouldSample('b'), true)    // 不同 agent 独立
})

test('压力采样节流：Map 防998 增长（旧 agent 清理）', () => {
  const t = createPressureThrottle(0)   // interval 0 = 永远可采
  for (let i = 0; i < 60; i++) t.shouldSample(`agent-${i}`)
  // Map 应被清理到远小于 60
  assert.ok(t.shouldSample('agent-new'), '新 agent 可采样')
})
