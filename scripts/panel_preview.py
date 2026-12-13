# -*- coding: utf-8 -*-
"""面板开发预览服务（v6.34.3）：把 assets/ 以静态 HTTP 暴露给设计工作台。

为什么需要它：`panel_build.py` 只做内联构建，不提供 HTTP 服务；而设计工作台
（DSH 右侧「设计台」）要的是**一个能访问的 URL**。之前调试用的是临时脚本起的
临时端口（12290），进程一结束就"连不上"。

用法：
    python scripts/panel_preview.py            # 默认 127.0.0.1:12290
    python scripts/panel_preview.py --port N
    python scripts/panel_preview.py --watch    # 源码变动自动重新构建

安全：只监听回环、只读 assets/ 下的文件、不做目录穿越（用 resolve 后比对前缀）。
"""
from __future__ import annotations

import argparse
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
PANEL = ASSETS / "panel.html"

mimetypes.add_type("text/html; charset=utf-8", ".html")
mimetypes.add_type("image/png", ".png")
mimetypes.add_type("image/x-icon", ".ico")
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _build_manifest() -> str:
    """按真实 panel_server 的 manifest 生成（图标/名称/版本保持一致）。"""
    import json as _j
    ver = ""
    try:
        import re
        txt = (ROOT / "package.json").read_text(encoding="utf-8-sig")
        m = re.search(r'"version"\s*:\s*"([^"]+)"', txt)
        if m:
            ver = m.group(1)
    except Exception:
        pass
    man = {
        "name": "灵枢", "short_name": "灵枢",
        "description": "类脑持久记忆 · 人格 · 成长（开发预览）",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#0f0f12", "theme_color": "#0f0f12",
        "lang": "zh-CN", "version": ver,
        # v6.34.5：与真实服务一致——尺寸对齐真实文件，别让清单说谎
        "icons": [
            {"src": "/icon.png?size=192", "sizes": "192x192",
             "type": "image/png", "purpose": "any"},
            {"src": "/icon.png?size=512", "sizes": "512x512",
             "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return _j.dumps(man, ensure_ascii=False)


# 设计预览用的 API 占位数据：形状对、内容空。
_STUB_API = {
    "/api/ping": {"ok": True, "app": "lingshu-panel-preview", "port": 0, "pid": 0},
    "/api/lan-info": {"lan_enabled": False, "token_configured": False,
                      "port": 0, "urls": [], "hint": "开发预览模式：不提供真实局域网信息。"},
    "/api/pair/devices": {"devices": []},
    "/api/overview": {
        "stats": {"total": 0, "hippo": 0, "cortex": 0, "dust": 0, "archive": 0,
                  "retention": 0},
        "layers": [], "recent": [], "moods": [], "mode": {"mode": "auto"},
        "health": {"stage": "蛋", "score": 0}, "readonly": False,
        "note": "开发预览模式：数据占位，仅用于看布局。",
    },
    "/api/overview?light=1": {
        "stats": {"total": 0, "hippo": 0, "cortex": 0, "dust": 0, "archive": 0,
                  "retention": 0},
        "recent": [], "mode": {"mode": "auto"},
        "health": {"stage": "蛋", "score": 0}, "readonly": False,
        "note": "开发预览模式：数据占位，仅用于看布局。",
    },
    "/api/config": {"items": []},
    "/api/logs": {"lines": []},
}


class Handler(BaseHTTPRequestHandler):
    server_version = "lingshu-preview"

    def log_message(self, fmt, *args):  # 静音：设计台每次刷新都打日志太吵
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        # v6.34.3：/api/* 一律回"温和的空数据"，让设计台能看到**正常形态的界面**
        # 而不是满屏 404 错误卡。设计台只看布局与样式，不需要真数据。
        # /api/ping 单独处理：前端用它判断"面板是否在跑"，回 ok 才不弹离线态。
        if path.startswith("/api/"):
            self._serve_stub_api(path)
            return
        # v6.34.4：补齐面板页面会请求的那些"服务端路由"。
        # 预览服务是纯静态的，这些路径在真实 panel_server 里是动态生成的：
        #   /icon.png、/favicon.ico、/manifest.webmanifest、/sw.js
        # 缺了它们浏览器控制台会刷一串 404（用户截图反馈），虽然不影响看布局，
        # 但噪音会掩盖真正的错误。这里按真实服务的行为复刻，保持两边一致。
        if path in ("/icon.png", "/apple-touch-icon.png"):
            # v6.34.5：?size=192/512 返回 PWA 专用尺寸（与 manifest 声明一致）
            import urllib.parse as _up
            _q = _up.parse_qs(_up.urlparse(self.path).query)
            _sz = (_q.get("size") or [""])[0].strip()
            if _sz in ("192", "512"):
                _f = ASSETS / ("lingshu-icon-%s.png" % _sz)
                if _f.is_file():
                    self._send(200, _f.read_bytes(), "image/png")
                    return
            for cand in ("lingshu-icon.png", "lingshu.ico"):
                f = ASSETS / cand
                if f.is_file():
                    self._send(200, f.read_bytes(),
                               "image/png" if cand.endswith(".png") else "image/x-icon")
                    return
            self._send(404, b"icon missing", "text/plain")
            return
        if path in ("/favicon.ico",):
            f = ASSETS / "lingshu.ico"
            if f.is_file():
                self._send(200, f.read_bytes(), "image/x-icon")
                return
            self._send(404, b"ico missing", "text/plain")
            return
        if path == "/manifest.webmanifest":
            man = _build_manifest()
            self._send(200, man.encode("utf-8"),
                       "application/manifest+json; charset=utf-8")
            return
        if path == "/sw.js":
            # 与真实服务同样的最小实现：不缓存内容，只满足"可安装"
            sw = (
                "self.addEventListener('install', () => self.skipWaiting());\n"
                "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
            )
            self._send(200, sw.encode("utf-8"), "application/javascript; charset=utf-8")
            return
        if path in ("/", "/index.html"):
            target = PANEL
        else:
            # 目录穿越防护：resolve 后必须仍在 assets/ 内
            try:
                target = (ASSETS / path.lstrip("/")).resolve()
            except OSError:
                self._send(400, b"bad path", "text/plain")
                return
            if not str(target).startswith(str(ASSETS.resolve())):
                self._send(403, b"forbidden", "text/plain")
                return
        if not target.is_file():
            self._send(404, b"not found", "text/plain")
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._send(500, b"read error", "text/plain")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        # 开发预览：不缓存，改完刷新就能看到
        self._send(200, body, ctype)

    def _serve_stub_api(self, path):
        """设计预览用的 API 占位。

        原则：形状对（键名与前端的期望一致）、内容空（不假装有真实记忆）。
        这样设计台里看到的布局是真实形态，但不会被假数据误导成"真有什么"。
        """
        import json as _j
        stub = _STUB_API.get(path)
        if stub is None:
            if path == "/api/overview":
                stub = _STUB_API["/api/overview?light=1"]
            else:
                stub = {}
        body = _j.dumps(stub, ensure_ascii=False).encode("utf-8")
        self._send(200, body, "application/json; charset=utf-8")

    def _send(self, code, body, ctype):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True


def _watch_and_rebuild():
    """源码变了就重新构建（脏标记 + 1 秒合并，避免连续编辑触发多次构建）。"""
    import subprocess
    import sys
    srcs = [ROOT / "panel_src"]
    def stamp():
        files = [p for d in srcs for p in d.rglob("*") if p.is_file()]
        return max((p.stat().st_mtime for p in files), default=0)
    last = stamp()
    while True:
        time.sleep(1.0)
        cur = stamp()
        if cur > last:
            last = cur
            try:
                subprocess.run([sys.executable, str(ROOT / "scripts" / "panel_build.py")],
                               capture_output=True, timeout=120)
                print("[preview] 已重新构建 panel.html", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[preview] 构建失败：{exc}", flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="灵枢面板开发预览服务")
    ap.add_argument("--port", type=int, default=12290)
    ap.add_argument("--watch", action="store_true", help="源码变动自动重新构建")
    a = ap.parse_args(argv)

    if not PANEL.is_file():
        raise SystemExit(f"找不到 {PANEL}，先跑 python scripts/panel_build.py")

    if a.watch:
        threading.Thread(target=_watch_and_rebuild, daemon=True).start()
        print("[preview] 已开启源码监听", flush=True)

    httpd = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"[preview] http://127.0.0.1:{a.port}/  （Ctrl+C 退出）", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
