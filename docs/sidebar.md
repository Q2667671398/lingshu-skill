# DSH 侧栏面板：部署、排障与开发

> 适用 v6.31.x。讲清「DSH 左侧栏那个灵枢脑图标」从哪来、面板怎么起、
> 白屏/没响应时按什么顺序查、以及本地开发怎么改不被覆盖。

---

## 一、它是什么

DSH（DeepSeek Harness）左侧栏会多一个「灵枢」入口（脑回图标）。
点开不是新开浏览器，而是把面板直接嵌在 DSH 里。

```
DSH 桌面端（父页面 dsh-app://app）
  └─ sidebar.panellist  注册「灵枢」入口 + 图标组件
  └─ main (key=lingshu-panel)  注册面板容器
        └─ iframe → http://127.0.0.1:8765/   （本机 Python 面板服务）
```

所以它**依赖本机有一个 Python 进程在跑**。这是与 DSH 官方插件
（原生 React 组件、零外部进程）最大的架构差异——好处是面板可以是一整套
独立 HTML 应用，代价是进程可能没起来，本页大半篇幅都在解决这件事。

---

## 二、装完就该能用（正常流程）

1. `npm i lingshu-skill`（或插件市场装）
2. 重启 DSH
3. 侧栏点「灵枢」→ 面板出现

正常情况下**不需要你做任何事**：cron 插件挂载时自动后台 spawn 面板服务，
DSH 退出时跟着退。

前提只有一条：**机器上有 Python 3**（灵枢本体也需要它）。

---

## 三、出现「面板未在运行」时，按这个顺序查

### ① 先分辨：是服务没起，还是只是嵌不进去

点侧栏离线页的 **「在新窗口打开面板」**：

| 结果 | 说明 | 往下看 |
|---|---|---|
| 新窗口能打开面板 | 服务正常，问题在 iframe 嵌入（CSP） | → 第 4 节「白屏」 |
| 新窗口也打不开 | 服务真没起 | → ② ③ |

### ② 看托管失败原因

面板起不来时，托管会写一份诊断：

```
~/.dsh/lingshu-panel-diag.json
```

按 `kind` 字段定位：

| kind | 含义 | 处理 |
|---|---|---|
| `panel-no-python` | PATH 上找不到 python | 装 Python 3.10+，或给插件配 `python` 绝对路径 |
| `panel-no-script` | 包内缺 `scripts/panel_server.py` | 安装不完整，重装 |
| `panel-start-failed` | 找到 Python 但服务没常驻 | 常见：8765 端口被占、数据目录不可写、Python 版本过低 |

### ③ 手动起一次，看真实报错

在灵枢技能目录：

```bash
python scripts/panel_server.py --no-browser
```

前台跑会直接把错误打出来（端口占用 `EADDRINUSE`、import 失败、权限问题都看得到）。

面板在跑时还可以访问自检端点：

```bash
curl http://127.0.0.1:8765/api/diag
```

返回 Python 版本、平台、数据目录路径与可写性、是否只读模式——
**「面板能起但功能异常」时先看这个**。

---

## 四、白屏（服务在跑，但侧栏里空白）

iframe 加载要连过三道关卡，少一条就白屏。历史上这四条都真实踩过：

### 关卡 1：`frame-ancestors` 必须含 `dsh-app:`

DSH 桌面端的父页面是 **`dsh-app://app`**——Electron 自定义协议，
**不是** `http://127.0.0.1:*`。

```python
# scripts/panel_server.py
_fa = "'self' dsh-app: http://127.0.0.1:* http://localhost:* http://[::1]:*"
```

只写 `'self'` 或只写 http 源，iframe 都会被 CSP 拒掉。

**怎么确认**：浏览器控制台会出现
`Framing 'http://127.0.0.1:8765/' violates ... "frame-ancestors ..."`。

### 关卡 2：Origin 放行 + CORS 头

侧栏页面的 Origin 是 `http://127.0.0.1:<GUI端口>`，**GUI 端口每次重启都变**。
旧的白名单只认面板自己的 8765 → 一律 403。

现在放行 loopback 任意端口（Host 校验不变，DNS rebinding 照拒），并回显
`Access-Control-Allow-Origin`，`do_OPTIONS` 预检回 204。

### 关卡 3：探测方式必须是图片

GUI 页面对**跨源 `fetch`** 有额外限制（服务端 CORS 全通也会失败）。
所以侧栏健康探测走 `new Image()` 加载 `/icon.png`：

```js
// client.js
img.onload = () => finish(true)    // 面板在线
img.onerror = () => finish(false)  // 离线
```

跨源图片不受 CORS / `connect-src` 约束。

---

## 五、本地开发：不要在 node_modules 里改

**这是最重要的一条。**

DSH profile 的 `pnpm-lock.yaml` 锁着具体版本。你直接改
`node_modules/lingshu-skill/` 里的文件，**任何一次 pnpm install
或依赖一致性检查都会把你改的东西冲掉**（回到 lockfile 里的版本）。

### 正确做法：link 到开发副本

编 `~/.dsh/profiles/desktop/package.json`：

```json
{
  "dependencies": {
    "lingshu-skill": "link:E:/你的路径/灵枢-skill"
  }
}
```

然后：

```bash
cd ~/.dsh/profiles/desktop
pnpm install --no-frozen-lockfile
```

成功输出形如：

```
- lingshu-skill 6.7.1
+ lingshu-skill 6.30.2 <- E:\...\灵枢-skill
```

`node_modules/lingshu-skill` 变成指向开发副本的 SymbolicLink。
从此：

- 改开发副本 → 立即生效（重启 DSH 或刷新页面）
- **永不被 pnpm 覆盖**
- 桌面快捷方式的 vbs 若也指向这份副本，双击图标用的就是同一份代码

参考先例：profile 里 `dsh-danger-guard`、`dsh-thinking-proxy` 都是 `link:` 方式。

---

## 六、相关文件速查

| 文件 | 作用 |
|---|---|
| `client.js` | 侧栏入口/图标/面板容器（`sidebar.panellist` + `main`） |
| `cordis-plugin/panel-host.js` | 面板进程启停、看门狗、失败诊断 |
| `cordis-plugin/lingshu-cron/plugin.js` | 挂载时调 `ensurePanelService` + `startPanelWatchdog` |
| `scripts/panel_server.py` | 面板 HTTP 服务（CSP / CORS / `/api/ping` / `/api/diag`） |
| `assets/panel.html` | 面板页面本体（含窄列自适应样式） |
| `~/.dsh/lingshu-panel-diag.json` | 托管失败诊断（运行时生成） |

---

## 七、两个设计取舍

**为什么用 iframe 而不是原生 React 组件？**
面板是一整套独立 HTML 应用（400KB+，18 个页签），改成原生组件等于重写全部 UI。
iframe 让「浏览器里能和 DSH 里能用」共用同一份代码。

**为什么探测用图片而不是 `/api/ping`？**
服务端 CORS 全通也没用——DSH 桌面端页面对跨源 `fetch` 有额外限制。
图片加载不受这些约束，是当前环境下唯一稳定的本机探活手段。
