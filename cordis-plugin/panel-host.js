// 灵枢 · 面板服务托管（Node 侧，供 cordis 插件调用）
//
// 用户需求（2026-12-09）：DSH 启动（灵枢插件挂载）→ 面板服务后台自动起来；
// DSH 退出 → 面板跟着退。桌面快捷方式的老路（panel_launcher 自己拉服务+开浏览器）不变。
//
// 设计：
//   · spawn 面板服务（python scripts/panel_server.py 直接跑，绕过 launcher 的浏览器弹窗），
//     detached=false → 挂在 DSH 进程下；显式监听宿主 exit/签名 时 kill。
//   · 单实例：起之前先 GET /api/ping，已经是灵枢就跳过（桌面快捷方式先起过也不冲突）。
//   · 环境变量 LINGSHU_PANEL_MANAGED=1 标记"宿主托管"，面板侧可据此区分来源
//     （桌面 launcher 起的不带这个标记，行为不变）。
//   · v6.29.3 看门狗：DSH 存续期间低频 ping——面板中途死掉（空闲自退/被误杀）自动重拉，
//     免重启 DSH；ping 本身就是面板心跳，panel_idle_minutes 自退不再误杀托管面板。
//     起不来（无 python）时按 10 分钟退避，不空转。借鉴 VS Code sidecar 的"宿主在、进程在"。
//   · 任何异常 fail-open：面板起不来绝不能拖垮插件/宿主——所有路径 try/catch。
//   · panel_idle_minutes 继续生效：宿主被强杀时 kill 不到的残留进程，靠这个自然退场。
//
// 零外部依赖：node:child_process + node:http。

import { spawn, spawnSync } from 'node:child_process'
import http from 'node:http'
import net from 'node:net'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { existsSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'

const here = dirname(fileURLToPath(import.meta.url))
const PANEL_PORT_DEFAULT = 8765
const PING_TIMEOUT_MS = 1500

let managedChild = null
let watchdogTimer = null
let lastUnavailableAt = 0   // 起不来（无 python 等）时的退避：10 分钟内不再空转重试

/**
 * v6.31.1：托管失败留痕——写 ~/.dsh/lingshu-diag.json。
 * 侧栏离线页读同一份文件，把"为什么起不来"变成可操作提示
 * （最常见：没装 Python / 端口被占 / 数据目录不可写）。
 * 写失败静默：诊断本身绝不能成为新的失败源。
 */
function diag(kind, detail) {
  try {
    const base = process.env.APP_DSH || join(homedir(), '.dsh')
    writeFileSync(join(base, 'lingshu-panel-diag.json'), JSON.stringify({
      ts: new Date().toISOString(),
      kind,
      detail: detail && typeof detail === 'object' ? detail : { message: String(detail ?? '') },
    }, null, 2), 'utf8')
  } catch { /* 诊断写不进去也不影响主流程 */ }
}

/** 探测面板是否已在跑（/api/ping 免鉴权，只回 app/port/pid）。 */
export function pingPanel(port = PANEL_PORT_DEFAULT, timeoutMs = PING_TIMEOUT_MS) {
  return new Promise((resolve) => {
    let settled = false
    const done = (ok) => { if (!settled) { settled = true; try { req.destroy() } catch {} ; resolve(ok) } }
    const req = http.get({ host: '127.0.0.1', port, path: '/api/ping', timeout: timeoutMs }, (res) => {
      let body = ''
      res.on('data', (c) => { body += c; if (body.length > 512) req.destroy() })
      res.on('end', () => {
        try { done(Boolean(JSON.parse(body).app)) } catch { done(false) }
      })
      res.on('error', () => done(false))
    })
    req.on('timeout', () => done(false))
    req.on('error', () => done(false))
  })
}

/** 从 skill 目录里找 python 可执行文件（与插件既有 findPythonExe 同策略，独立实现防循环依赖）。
 * v6.30.3 修复：本文件是 ESM，顶层 require 不存在——原 findPython 里 require('node:child_process')
 * 必抛 ReferenceError 被吞，所有候选全灭 → 恒 'unavailable'。这是 DSH 宿主（纯 ESM）里
 * 托管从未生效的第二处真凶（手动 node -e 是 CJS 环境测不出来）。spawnSync 改为顶部 ESM 导入。 */
function findPython(cfgPython) {
  if (cfgPython && existsSync(cfgPython)) return cfgPython
  for (const cand of ['python.exe', 'python3.exe', 'python']) {
    try {
      // spawnSync 只为探测存在性：PATH 上第一个能跑的就是它
      const r = spawnSync(cand, ['--version'], { timeout: 3000, stdio: 'ignore' })
      if (r.status === 0) return cand
    } catch { /* 下一个候选 */ }
  }
  return null
}

/**
 * 宿主启动时调：面板已在跑 → 不动；没在跑 → 后台拉起并记句柄。
 * 返回 'attached'（已在跑）/ 'started'（拉起）/ 'unavailable'（没 python）。
 * 绝不抛异常。
 */
export async function ensurePanelService(cfg = {}) {
  try {
    const port = Number(cfg.panelPort) || PANEL_PORT_DEFAULT
    if (await pingPanel(port)) {
      await startPanelBeacon(port)   // 面板在跑：把真实端口告诉浏览器（LS3-263）
      return 'attached'
    }
    const python = findPython(cfg.python)
    if (!python) {
      // v6.31.1：托不起面板时写诊断，侧栏据此给出可操作的排查提示，
      // 而不是甩一句"没响应"——别人装包后最常见的失败就是没装 Python。
      diag('panel-no-python', {
        hint: '未在 PATH 上找到 python.exe。灵枢面板需要 Python 3。',
        tried: ['python.exe', 'python3.exe', 'python'],
        configured: cfg.python || null,
      })
      return 'unavailable'
    }
    // v6.30.2 修复：panel-host.js 在 cordis-plugin/ 下（<包根>/cordis-plugin/panel-host.js），
    // 上**一级**是包根——原写 '..','..' 两级越过了 lingshu-skill 目录，
    // 解析成 <node_modules>/scripts/panel_server.py（不存在）→ 恒 'unavailable'，
    // 面板托管从上线起就从未真正拉起过（DSH 挂载路径与脚本同驻包根下才侥幸可用）。
    const server = join(here, '..', 'scripts', 'panel_server.py')
    if (!existsSync(server)) {
      diag('panel-no-script', { hint: '包内缺少 scripts/panel_server.py，安装可能不完整。', server })
      return 'unavailable'
    }
    managedChild = spawn(python, [server, '--no-browser'], {
      cwd: join(here, '..'),
      env: { ...process.env, LINGSHU_PANEL_MANAGED: '1' },
      stdio: 'ignore',
      windowsHide: true,
    })
    managedChild.on('error', () => { managedChild = null }) // 起失败不拖宿主
    // 就绪探测：最多等 6s（冷启动 import 链约 1-2s）
    for (let i = 0; i < 12; i += 1) {
      await new Promise((r) => setTimeout(r, 500))
      if (await pingPanel(port)) {
        await startPanelBeacon(port)   // 刚拉起来：同步挂信标（LS3-263）
        return 'started'
      }
      if (!managedChild || managedChild.exitCode !== null) {
        diag('panel-start-failed', {
          hint: 'python 已找到但面板服务未能常驻——常见原因：8765 端口被占、数据目录不可写、Python 版本过低。',
          python, exitCode: managedChild ? managedChild.exitCode : null,
        })
        return 'unavailable'
      }
    }
    return 'started' // 起了但慢：交给看门狗/侧栏探活兜底
  } catch { return 'unavailable' }
}

/**
 * 启动看门狗（v6.29.3，幂等）：intervalMs<=0 关闭。unref 不阻止宿主退出；
 * stopPanelService 里一并清掉。任何异常 fail-open。
 */
export function startPanelWatchdog(cfg = {}) {
  try {
    if (watchdogTimer) return
    const intervalMs = Number(cfg.panelWatchdogMs === undefined ? 30000 : cfg.panelWatchdogMs)
    if (!Number.isFinite(intervalMs) || intervalMs <= 0) return
    watchdogTimer = setInterval(async () => {
      try {
        if (lastUnavailableAt && Date.now() - lastUnavailableAt < 600000) return // 退避中
        const port = Number(cfg.panelPort) || PANEL_PORT_DEFAULT
        if (!(await pingPanel(port))) {
          stopPanelBeacon()   // 面板没了：别再让信标把人导向死端口（LS3-263）
          const r = await ensurePanelService(cfg)
          if (r === 'unavailable') lastUnavailableAt = Date.now()
          else lastUnavailableAt = 0
        } else {
          await startPanelBeacon(port)   // 每轮重解析：用户在面板改了 panel_port 也能跟上
        }
      } catch { /* 看门狗一轮失败不影响下一轮 */ }
    }, intervalMs)
    if (watchdogTimer.unref) watchdogTimer.unref()
  } catch { /* fail-open */ }
}

/** 宿主退出时调：只杀自己拉起的那个子进程（桌面 launcher 起的不归我们管），并停看门狗。 */
export function stopPanelService() {
  try {
    if (watchdogTimer) { clearInterval(watchdogTimer); watchdogTimer = null }
  } catch { /* 退出路径不抛 */ }
  try {
    stopPanelBeacon()
  } catch { /* 退出路径不抛 */ }
  try {
    if (managedChild && managedChild.exitCode === null) {
      managedChild.kill()
    }
  } catch { /* 退出路径不抛 */ }
  managedChild = null
}

// ───────────────────────────────────────────────────────────── 端口信标
// LS3-263（v6.41.29）：为什么需要这个信标
//
// DSH 侧栏的面板 iframe 由 **client.js（浏览器侧）** 渲染。浏览器侧读不到
// ~/.brain-memory/config.json —— 没有 fs，且客户端插件拿不到宿主插件配置
// （dsh-client-modules 明确 "The package accepts no plugin config of its own"）。
// 于是用户在面板设置页把 panel_port 从 8765 改成别的值后，侧栏 iframe 永远
// 指 8765 → 面板打不开（本轮修的就是这个）。
//
// 这里（Node 宿主侧，能读 config.json、也知道自己用哪个端口起的面板）在
// **8765 这个稳定地址**上挂一个极小的信标：
//   · GET /api/ping → 直接回报**真实端口**（带 CORS，浏览器 fetch 能读）；
//   · 其它路径      → 302 跳到真实端口的同一路径（这样即使页面 CSP 挡掉
//                     connect-src 让 fetch 读不到 JSON，img 探针与 iframe
//                     也能靠重定向正常打开面板）。
// 约束：只在面板真在跑、且 8765 空着的时候才挂；8765 被别的程序占用就静默
// 放弃（绝不抢端口，也绝不影响面板本身）。任何异常 fail-open。
const BEACON_PORT = PANEL_PORT_DEFAULT
let beaconServer = null
let beaconTargetPort = 0
let beaconPending = false

/**
 * 8765 是否已有人在听。
 *
 * 为什么**必须**先探测再 listen：Windows 上 Node 的 listen 会带 SO_REUSEADDR，
 * 已占用端口上的二次 bind **不会报 EADDRINUSE**，而是"成功"并把流量抢过来。
 * 实测踩到过：真实面板正跑在 8765（/api/ping 回 pid 26552），信标照样 bind
 * 成功 → 面板自己的 ping 会被信标顶掉。所以这里先 TCP connect 探一下，
 * 有人就放弃（宁可不挂信标，也绝不碰用户正在跑的面板）。
 * 探不动（防火墙丢 SYN 一直挂着）按"占用"处理——同样宁可不挂。
 */
function _portInUse(port, timeoutMs = 500) {
  return new Promise((resolve) => {
    let done = false
    const finish = (v) => { if (!done) { done = true; resolve(v) } }
    let sock = null
    const timer = setTimeout(() => { try { sock && sock.destroy() } catch {} ; finish(true) }, timeoutMs)
    try {
      sock = net.connect({ port, host: '127.0.0.1' })
    } catch {
      clearTimeout(timer)
      finish(true)
      return
    }
    sock.once('connect', () => { clearTimeout(timer); try { sock.destroy() } catch {} ; finish(true) })
    sock.once('error', () => { clearTimeout(timer); finish(false) })
  })
}

function _beaconHandler(req, res) {
  try {
    const target = Number(beaconTargetPort) || PANEL_PORT_DEFAULT
    const rawUrl = req.url || '/'
    const pathOnly = rawUrl.split('?')[0]
    if (pathOnly === '/api/ping') {
      // 只回显本机来源的 CORS（与 panel_server._cors_origin 同口径）：
      // 恶意域名拿不到响应体，也就问不出端口。
      const body = JSON.stringify({
        ok: true, app: 'lingshu-panel', port: target, pid: process.pid, beacon: true,
      })
      const headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'Cache-Control': 'no-store',
        'Content-Length': Buffer.byteLength(body),
      }
      try {
        const o = new URL(String(req.headers.origin || ''))
        if (['127.0.0.1', 'localhost', '::1', '[::1]'].includes(o.hostname)) {
          headers['Access-Control-Allow-Origin'] = String(req.headers.origin)
          headers['Vary'] = 'Origin'
        }
      } catch { /* 没有 Origin / 非法 Origin：不给 CORS 头 */ }
      res.writeHead(200, headers)
      res.end(body)
      return
    }
    res.writeHead(302, {
      Location: `http://127.0.0.1:${target}${rawUrl.startsWith('/') ? rawUrl : '/' + rawUrl}`,
      'Cache-Control': 'no-store',
    })
    res.end()
  } catch {
    try { res.destroy() } catch { /* 信标自身出错不抛 */ }
  }
}

/**
 * 起（或复用）信标，把浏览器指到 `port` 这个真实端口。
 * 面板自己就在 8765 时不需要信标（等价于旧行为）；8765 被别人占着也不挂。
 * @param {number} port 面板真实端口
 * @param {number} [beaconPort] 信标监听端口（默认 8765；仅测试/特殊部署需要改）
 * @returns {Promise<boolean>} 是否挂上（或已在跑）
 */
export async function startPanelBeacon(port, beaconPort = BEACON_PORT) {
  try {
    const target = Number(port) || PANEL_PORT_DEFAULT
    const listenPort = Number(beaconPort) || BEACON_PORT
    if (!Number.isFinite(target) || target < 1 || target > 65535) return false
    if (target === listenPort) { stopPanelBeacon(); return false }   // 不需要转发
    if (beaconServer) { beaconTargetPort = target; return true }      // 已在跑：只改目标
    if (beaconPending) return false                                   // 上一次还在探测
    beaconPending = true
    try {
      if (await _portInUse(listenPort)) return false   // 有人占着：绝不抢（见 _portInUse 注释）
      return await new Promise((resolve) => {
        const srv = http.createServer(_beaconHandler)
        let settled = false
        const finish = (v) => { if (!settled) { settled = true; resolve(v) } }
        srv.once('error', () => { try { srv.close() } catch {} ; finish(false) })
        srv.once('listening', () => {
          beaconServer = srv
          beaconTargetPort = target
          if (srv.unref) srv.unref()   // 不阻止宿主退出
          finish(true)
        })
        try {
          srv.listen(listenPort, '127.0.0.1')
        } catch {
          try { srv.close() } catch {}
          finish(false)
        }
      })
    } finally {
      beaconPending = false
    }
  } catch { return false }
}

/** 关掉信标（宿主退出/面板已回到 8765 时）。 */
export function stopPanelBeacon() {
  try {
    if (beaconServer) { beaconServer.close() }
  } catch { /* 退出路径不抛 */ }
  beaconServer = null
  beaconTargetPort = 0
}
