/**
 * PRIOR-BACKOFF + PRESSURE-THROTTLE（v5.48）：lingshu-startup 插件的两项健壮性改进。
 *
 * 1. prior 连续失败退避（借鉴 SPEED-3 dense 自适应降级 + mem0 服务健康探针模式）：
 *    prior 每轮首个 pre-step 都会 spawn brain.py 子进程查"开工前查"。宿主高负载/
 *    Python 环境异常时子进程会连续超时——每次都白付 6s 等待还拖慢请求。
 *    连续 N 次失败后自动退避 M 分钟，期间 priorAuto 静默跳过。
 *
 * 2. context-pressure 采样节流（借鉴 zep 会话事实增量更新）：
 *    sampleContextPressure 每步都跑 tokenMeter 读取+写盘（.context-pressure.json）。
 *    对话密集时 1s 数次写盘纯属浪费——节流到 30s 一次，压力读数足够新鲜。
 */

const PRIOR_FAIL_STREAK_MAX = 3      // 连续失败 3 次
const PRIOR_BACKOFF_MS = 10 * 60 * 1000   // 退避 10 分钟
const PRESSURE_MIN_INTERVAL_MS = 30 * 1000   // 压力采样最小间隔 30s

/** prior 子进程失败退避器（进程内状态，重启重置） */
export function createPriorBackoff() {
  let streak = 0
  let until = 0
  return {
    /** 是否处于退避窗口（true = 跳过本轮 prior） */
    blocked() {
      return Date.now() < until
    },
    /** 记录一次成功：清零计数 */
    success() {
      streak = 0
    },
    /** 记录一次失败：达到阈值即进入退避窗口 */
    fail() {
      streak += 1
      if (streak >= PRIOR_FAIL_STREAK_MAX) {
        until = Date.now() + PRIOR_BACKOFF_MS
        streak = 0
      }
    },
    /** 调试用：当前状态快照 */
    snapshot() {
      return { streak, backoffRemainingMs: Math.max(0, until - Date.now()) }
    },
  }
}

/** context-pressure 采样节流器（每 agent 独立，30s 内只采一次） */
export function createPressureThrottle(intervalMs = PRESSURE_MIN_INTERVAL_MS) {
  const last = new Map()   // agentKey -> ts
  return {
    shouldSample(agentKey) {
      const now = Date.now()
      const prev = last.get(agentKey) || 0
      if (now - prev < intervalMs) return false
      last.set(agentKey, now)
      // 防长会话 Map 无限增长
      if (last.size > 50) {
        for (const [k, ts] of last) {
          if (now - ts > intervalMs * 10) last.delete(k)
        }
      }
      return true
    },
  }
}
