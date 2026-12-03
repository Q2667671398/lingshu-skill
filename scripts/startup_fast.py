"""SPEED-2: startup 走常驻 serve 的 HTTP 快路径（可选优化，失败静默回退）。

原理：面板 serve（panel_server.py）常驻时，memory/graph 模块已加载、
系统页缓存已热——通过 /api/startup-fast 拿注入包能跳过本进程的
import brain（~151ms）+ 冷读盘，实测省 ~150-200ms/次。

协议：
- GET /api/startup-fast?q=<query>&budget=<tokens>
- 响应 {"packet": str, "via": "serve"}；任何失败返回非 200，调用方回退本进程。
- 超时 1200ms：快路径的价值就是快，超时宁可直接本进程跑（总成本更低）。

调用方（cli.py cmd_startup）在 config.startup_use_serve 为 True（默认 true）
时先试这条路；面板没开/超时/出错一律静默回退，零风险。
"""
from __future__ import annotations

import json
import urllib.request

_FAST_TIMEOUT = 1.2  # 秒


def try_serve_startup(query: str = "", budget_tokens: int | None = None,
                      port: int = 18997) -> str | None:
    """尝试从常驻面板拿注入包。成功返回注入文本，任何失败返回 None。"""
    try:
        qs = f"q={urllib.parse.quote(query or '')}"
        if budget_tokens:
            qs += f"&budget={int(budget_tokens)}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/startup-fast?{qs}",
            headers={"User-Agent": "lingshu-startup-fast"})
        with urllib.request.urlopen(req, timeout=_FAST_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
        packet = data.get("packet")
        return packet if isinstance(packet, str) and packet else None
    except Exception:
        return None   # 静默回退：面板没开/超时/任何错都不影响主链路
