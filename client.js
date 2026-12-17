// 灵枢 · DSH 桌面端侧栏面板（client.js）
//
// 借鉴：dsh-fish-soul（settings.section + main + sidebar.panellist 注册独立页）、
//       @mebular/dsh-plugin（侧栏图标 + main 面板 + daemon 健康检查 + fail-open 通信层）。
// 宿主契约（0.2.x 实测，app.asar 反编译确认）：
//   · window.__ModuleLoader__.load({ id, factory })，factory 返回 { inject, apply }
//   · ctx.slots.inject(slotName, () => ctx.slots.register(options, Component))
//   · 左侧栏入口 = sidebar.panellist 注册 { id, order, label }；
//     图标 = sidebar.panel.icon 注册同 id；面板内容 = main 注册同 key。
//   · 宿主 syncPanels 用 options.id / options.order / options.label。
//     图标槽收 { id, size, active } props。
//
// 面板内容 v1：嵌入本机灵枢面板服务（Mebular 同款 iframe 模式）。
// 健康检查走 /api/ping（面板服务唯一免鉴权路由，只回 app/port/pid）。
// 面板没在跑时显示离线态 + 一键拉起指引，绝不白屏。
//
// LS3-263（v6.41.29）端口不再写死 8765：
//   浏览器侧**读不到** ~/.brain-memory/config.json（客户端插件没有 fs，也拿不到
//   宿主插件配置——dsh-client-modules 明确 "The package accepts no plugin config
//   of its own"；cordis.patch.yml 的配置只进 Host 侧 apply）。所以用户把面板
//   设置页里的 panel_port 从 8765 改成别的值后，侧栏 iframe 永远指 8765 → 打不开。
//   现在改成**先问本机真实端口**：
//     ① 问上次记住的端口（localStorage）；
//     ② 问 8765 上的 /api/ping —— 宿主 cordis-plugin/panel-host.js 会在 8765 上
//        挂一个信标，把**当前真实端口**回报给浏览器（面板自己就在 8765 时不需要信标）；
//     ③ 都问不到才按 8765 兜底（信标那条 302 转发仍能让 img/iframe 打开面板）。
//   任何一步失败都 fail-open，绝不抛到宿主。
//
// 安全约束：
//   · 只读本机回环地址；任何异常 fail-open（绝不抛到宿主，槽崩了会白屏）；
//   · 不写 DOM（React 渲染）；不用宿主 primitives（旧宿主缺模块时 try/catch 降级）；
//   · 组件卸载时清掉轮询定时器（ctx.effect 内注册，随槽生命周期回收）。

// ── 面板端口解析（纯函数，放在 factory 外：可单测、无副作用）──────────────
const LINGSHU_PANEL_PORT_DEFAULT = 8765
const LINGSHU_PANEL_PORT_CACHE_KEY = 'lingshu.panel.port.v1'

/** 端口合法性：1-65535 的整数，否则 null。 */
function lingshuValidPort(value) {
  const n = Number(value)
  return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : null
}

/** 由端口拼出面板基地址（唯一拼法，避免各处再手写 8765）。 */
function lingshuPanelBaseUrl(port) {
  return 'http://127.0.0.1:' + (lingshuValidPort(port) || LINGSHU_PANEL_PORT_DEFAULT)
}

/** 从 storage 读上次用过的端口（读不到/坏值都返回 null）。 */
function lingshuReadCachedPort(storage) {
  try {
    return lingshuValidPort(JSON.parse(storage.getItem(LINGSHU_PANEL_PORT_CACHE_KEY)))
  } catch {
    return null
  }
}

function lingshuWriteCachedPort(storage, port) {
  try {
    const p = lingshuValidPort(port)
    if (p) storage.setItem(LINGSHU_PANEL_PORT_CACHE_KEY, JSON.stringify(p))
  } catch { /* 隐私模式等：记住与否不影响功能 */ }
}

/** 解析 /api/ping 的响应：只有 app 是灵枢面板才认，端口取响应里的权威值。 */
function lingshuParsePing(json, fallbackPort) {
  if (!json || typeof json !== 'object' || json.app !== 'lingshu-panel') return null
  return lingshuValidPort(json.port) || lingshuValidPort(fallbackPort)
}

/**
 * 解析面板真实端口。返回 { port, baseUrl, via }，via ∈ 'ping' | 'default'。
 * opts: { ping, storage, defaultPort, timeoutMs }
 *   ping(port) → Promise<{app,port}|null>（宿主/浏览器差异由调用方注入）
 */
async function lingshuResolvePanelPort(opts) {
  const o = opts || {}
  const storage = o.storage
  const defaultPort = lingshuValidPort(o.defaultPort) || LINGSHU_PANEL_PORT_DEFAULT
  const timeoutMs = Number(o.timeoutMs) > 0 ? Number(o.timeoutMs) : 2500
  const ping = typeof o.ping === 'function' ? o.ping : async () => null

  const cached = storage ? lingshuReadCachedPort(storage) : null
  const candidates = []
  if (cached) candidates.push(cached)
  if (!candidates.includes(defaultPort)) candidates.push(defaultPort)

  // 顺序问：上次记住的（可能已改回默认）→ 8765（宿主信标在这里报真实端口）
  const raced = candidates.map((p) => Promise.resolve()
    .then(() => ping(p))
    .then((info) => lingshuParsePing(info, p))
    .catch(() => null))
  const settled = await Promise.race([
    Promise.all(raced),
    new Promise((resolve) => setTimeout(() => resolve([]), timeoutMs + 500)),
  ])
  const found = (Array.isArray(settled) ? settled : []).find((p) => lingshuValidPort(p))
  if (found) {
    if (storage) lingshuWriteCachedPort(storage, found)
    return { port: found, baseUrl: lingshuPanelBaseUrl(found), via: 'ping' }
  }
  const port = cached || defaultPort
  return { port, baseUrl: lingshuPanelBaseUrl(port), via: 'default' }
}

window.__ModuleLoader__.load({
  id: 'lingshu-skill',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    const PANEL_ID = 'lingshu-panel'
    const PING_TIMEOUT_MS = 2500
    const OFFLINE_POLL_MS = 15000   // 离线态轮询间隔（面板被拉起后自动进入 iframe）
    const ONLINE_POLL_MS = 30000    // 在线态低频探活（掉线自动切回离线态）

    /**
     * 问一个端口的 /api/ping：返回 {app,port} 或 null。
     * 面板对 127.0.0.1 来源回显 CORS 头，正常情况下 fetch 能直接读 JSON；
     * 个别宿主 CSP 会挡掉跨源 fetch（实测过）→ 这里返回 null 交给 8765 兜底，
     * 那时 iframe/img 走宿主信标的 302 转发，仍然打不开才算失败。
     */
    function pingPanel(port, timeoutMs = PING_TIMEOUT_MS) {
      return new Promise((resolve) => {
        if (typeof fetch !== 'function') { resolve(null); return }
        let done = false
        const finish = (v) => { if (!done) { done = true; resolve(v) } }
        const timer = setTimeout(() => finish(null), timeoutMs)
        try {
          fetch(lingshuPanelBaseUrl(port) + '/api/ping?t=' + Date.now(),
                { cache: 'no-store', mode: 'cors' })
            .then((r) => (r && r.ok ? r.json() : null))
            .then((j) => { clearTimeout(timer); finish(j) })
            .catch(() => { clearTimeout(timer); finish(null) })
        } catch {
          clearTimeout(timer)
          finish(null)
        }
      })
    }

    /** 面板端口解析（异步，只跑一次）：解析出来之前面板地址是 null。 */
    function usePanelEndpoint() {
      const [endpoint, setEndpoint] = React.useState({ port: null, url: null, via: null })
      React.useEffect(() => {
        let alive = true
        lingshuResolvePanelPort({
          ping: (p) => pingPanel(p),
          storage: (() => { try { return window.localStorage } catch { return null } })(),
          defaultPort: LINGSHU_PANEL_PORT_DEFAULT,
          timeoutMs: PING_TIMEOUT_MS,
        })
          .then((r) => { if (alive) setEndpoint({ port: r.port, url: r.baseUrl, via: r.via }) })
          .catch(() => {
            if (alive) {
              const p = LINGSHU_PANEL_PORT_DEFAULT
              setEndpoint({ port: p, url: lingshuPanelBaseUrl(p), via: 'default' })
            }
          })
        return () => { alive = false }
      }, [])
      return endpoint
    }

    // ── 图标：灵枢 · 脑回（简洁线条，随 currentColor） ────────────────
    const BrainIcon = ({ size = 16, active = false }) => h('svg', {
      width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
      stroke: 'currentColor', strokeWidth: 1.6, strokeLinecap: 'round',
      strokeLinejoin: 'round', 'aria-hidden': true,
      style: { opacity: active ? 1 : 0.85 },
    }, [
      // 左右脑回 + 中缝
      h('path', { d: 'M9.5 3.5a3 3 0 0 0-3 3 3.2 3.2 0 0 0-2 3 3.4 3.4 0 0 0 .8 2.2A3.2 3.2 0 0 0 6 17.2a3 3 0 0 0 3 3.3c1 0 1.8-.4 2.5-1V4.6a3 3 0 0 0-2-1.1Z' }),
      h('path', { d: 'M14.5 3.5a3 3 0 0 1 3 3 3.2 3.2 0 0 1 2 3 3.4 3.4 0 0 1-.8 2.2 3.2 3.2 0 0 1 .8 3.5 3 3 0 0 1-2.5 2 3 3 0 0 1-3 3.3c-1 0-1.8-.4-2.5-1V4.6a3 3 0 0 1 3-1.1Z' }),
      h('path', { d: 'M12 4v16' }),
    ])

    // ── 状态点 ──────────────────────────────────────────────────────
    const StateDot = ({ ok }) => h('span', {
      style: {
        display: 'inline-block', width: 8, height: 8, borderRadius: '50%',
        flex: 'none',
        background: ok ? 'var(--dsw-alias-state-success-primary, #22a06b)'
          : 'var(--dsw-alias-label-tertiary, #888)',
      },
    })

    function usePanelHealth(panelUrl, port) {
      // v6.30.7：探测改用 **img 探针**——跨源图片加载不受 CORS 约束、不触发
      // connect-src 预检（GUI 页面对跨源 fetch 有多层限制，实测 fetch 路线
      // 在 DSH 桌面端永远失败；图标能渲染说明只有网络层被卡）。
      // icon.png 是面板服务的静态路由，加载成功=服务在线。
      // LS3-263：探到的端口取**解析出来的真实端口**，不再写死 8765 骗自己。
      const [state, setState] = React.useState({ checking: true, ok: false, port: null })
      const aliveRef = React.useRef(true)
      React.useEffect(() => {
        aliveRef.current = true
        let timer = null
        if (!panelUrl) return () => { aliveRef.current = false; if (timer) clearTimeout(timer) }
        const check = () => {
          if (!aliveRef.current) return
          let settled = false
          const img = new Image()
          const finish = (ok) => {
            if (settled || !aliveRef.current) return
            settled = true
            img.onload = img.onerror = null
            setState({ checking: false, ok, port: ok ? (lingshuValidPort(port) || null) : null })
            timer = setTimeout(check, ok ? ONLINE_POLL_MS : OFFLINE_POLL_MS)
          }
          img.onload = () => finish(true)
          img.onerror = () => finish(false)
          setTimeout(() => finish(false), PING_TIMEOUT_MS)
          img.src = panelUrl + '/icon.png?t=' + Date.now()
        }
        check()
        return () => { aliveRef.current = false; if (timer) clearTimeout(timer) }
      }, [panelUrl, port])
      return state
    }

    function PanelFrame({ panelUrl }) {
      const [loaded, setLoaded] = React.useState(false)
      return h('div', {
        style: { display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, position: 'relative' },
      },
        !loaded && h('div', {
          style: {
            position: 'absolute', inset: 0, display: 'flex', alignItems: 'center',
            justifyContent: 'center', color: 'var(--dsw-alias-label-tertiary, #888)',
            fontSize: 13,
          },
        }, '正在加载灵枢面板…'),
        h('iframe', {
          src: panelUrl + '/',
          title: '灵枢面板',
          onLoad: () => setLoaded(true),
          style: {
            flex: 1, width: '100%', border: 'none', minHeight: 0,
            background: 'var(--dsw-alias-bg-layer-1, #0a0a12)',
            opacity: loaded ? 1 : 0,
            transition: 'opacity .2s ease-in-out',
          },
        }),
      )
    }

    function OfflinePane({ panelUrl, health, onRetry }) {
      // v6.31.1：离线页不再只是"跑个命令"——别人装包后最常见的三类失败
      //（没装 Python / 端口被占 / 进程没起）都长得一样，所以给三条可操作出口：
      //  ①直接在新窗口打开面板：能打开=服务正常、只是嵌入问题；打不开=服务真没起
      //  ②复制命令：一键拿到准确命令（技能目录因安装方式而异，写死路径会误导）
      //  ③查看诊断：面板在跑时 /api/diag 会回 Python 版本、数据目录可写性
      const [copied, setCopied] = React.useState(false)
      const startCmd = 'python scripts/brain.py serve'
      const copy = () => {
        try {
          navigator.clipboard.writeText(startCmd)
          setCopied(true)
          setTimeout(() => setCopied(false), 1600)
        } catch { /* 剪贴板不可用：忽略 */ }
      }
      const btn = {
        padding: '6px 14px', borderRadius: 6, cursor: 'pointer', fontSize: 12.5,
        border: '1px solid var(--dsw-alias-border-l2, rgba(128,128,128,.3))',
        background: 'transparent', color: 'inherit', font: 'inherit',
      }
      return h('div', {
        style: {
          display: 'flex', flexDirection: 'column', alignItems: 'center',
          justifyContent: 'center', flex: 1, gap: 14, padding: 24, textAlign: 'center',
        },
      },
        h(BrainIcon, { size: 40 }),
        h('div', { style: { fontSize: 15, fontWeight: 600 } }, '灵枢面板未在运行'),
        h('div', {
          style: { fontSize: 12.5, color: 'var(--dsw-alias-label-secondary, #aaa)', maxWidth: 460, lineHeight: 1.8 },
        },
          '侧栏入口已就绪，但本机面板服务（', panelUrl, '）没有响应。',
          '面板需要 Python 3；DSH 启动时会尝试自动拉起，起不来通常是因为没装 Python 或端口被占用。'),
        h('div', { style: { display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'center' } },
          h('button', {
            type: 'button',
            onClick: () => { try { window.open(panelUrl + '/', '_blank', 'noopener') } catch {} },
            style: { ...btn, borderColor: 'var(--dsw-alias-state-success-primary, #22a06b)',
              color: 'var(--dsw-alias-state-success-primary, #22a06b)' },
          }, '在新窗口打开面板'),
          h('button', { type: 'button', onClick: copy, style: btn }, copied ? '已复制 ✓' : '复制启动命令'),
          h('button', { type: 'button', onClick: onRetry, style: btn }, '重新检测'),
        ),
        h('div', {
          style: { fontSize: 11.5, color: 'var(--dsw-alias-label-tertiary, #888)',
            maxWidth: 460, lineHeight: 1.9, textAlign: 'left' },
        },
          h('div', {}, '排查顺序：'),
          h('div', {}, '1. 点上面「在新窗口打开面板」——能打开说明服务正常，是嵌入问题；'),
          h('div', {}, '2. 打不开就复制命令，在灵枢技能目录执行；'),
          h('div', {}, '3. 还不行看 ', h('code', { style: { fontFamily: 'monospace' } }, '~/.dsh/lingshu-panel-diag.json'), '（托管失败原因）。'),
          h('div', { style: { marginTop: 4 } },
            `（每 ${Math.round(OFFLINE_POLL_MS / 1000)} 秒自动重试一次）`),
        ),
      )
    }

    function LingshuPanel() {
      // main 槽是 keyed（宿主 renderSlot('main', {}, {entryKey: panelId}) 渲染），
      // 组件不收 props，也**拿不到宿主配置**（dsh-client-modules：客户端包不收
      // 插件配置）。所以面板地址靠 usePanelEndpoint() 现场问：真实端口由
      // /api/ping 回答（宿主信标在 8765 上转发），问不到才 8765 兜底。
      // 注意两个 hook 都必须无条件调用——解析期间 panelUrl 是 null。
      const endpoint = usePanelEndpoint()
      const panelUrl = endpoint.url
      const health = usePanelHealth(panelUrl, endpoint.port)
      if (!panelUrl || health.checking) {
        return h('div', {
          style: {
            display: 'flex', alignItems: 'center', justifyContent: 'center', flex: 1,
            color: 'var(--dsw-alias-label-tertiary, #888)', fontSize: 13,
          },
        }, '正在连接灵枢面板…')
      }
      if (!health.ok) return h(OfflinePane, { panelUrl, health, onRetry: () => {} })
      return h('div', {
        style: {
          display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0,
          background: 'var(--dsw-alias-bg-layer-1, #0a0a12)',
          color: 'var(--dsw-alias-label-primary, inherit)',
        },
      },
        h('div', {
          style: {
            display: 'flex', alignItems: 'center', gap: 8, flex: 'none',
            minHeight: 44, paddingLeft: 16, paddingRight: 16,
            borderBottom: '1px solid var(--dsw-alias-border-l2, rgba(128,128,128,.25))',
          },
        },
          h(BrainIcon, { size: 15 }),
          h('span', { style: { fontSize: 13, fontWeight: 600 } }, '灵枢'),
          h(StateDot, { ok: true }),
          h('span', {
            style: { fontSize: 11, color: 'var(--dsw-alias-label-tertiary, #888)' },
            // 只有真问到端口（via='ping'）才报端口号；兜底 8765 时不报，
            // 免得显示一个"其实不是它"的端口（面板可能在 18991，靠信标转发）。
          }, `面板已连接${health.port && endpoint.via === 'ping' ? ` :${health.port}` : ''}`),
        ),
        h(PanelFrame, { panelUrl }),
      )
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        // v6.30.5（对照 asar 源码 slot-catalog.ts 4320 与 PluginsPanelIcon 修正）：
        // sidebar.panellist list 注册的组件**就是图标本体**——收 {size, active}，
        // 宿主 PanelIcon 工厂用 renderSlot('sidebar.panellist', {size, active}, {only: id}) 渲染它。
        // 旧写法把组件注册成 () => null → 侧栏行只剩文字没图标（实测）；
        // 另注册的 sidebar.panel.icon 是宿主自有 factory，第三方注册它无效还占地。
        ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
          name: 'sidebar.panellist', id: PANEL_ID, order: 60, label: '灵枢',
        }, BrainIcon))
        // 面板本体：key 与入口 id 一致，点侧栏即切到本面板
        ctx.slots.inject('main', () => ctx.slots.register({
          name: 'main', key: PANEL_ID,
        }, LingshuPanel))
      },
    }
  },
})
