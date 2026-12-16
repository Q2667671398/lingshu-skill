"""SPEED-2: startup 走常驻 serve 的 HTTP 快路径（可选优化，失败静默回退）。

原理：面板 serve（panel_server.py）常驻时，memory/graph 模块已加载、
系统页缓存已热——通过 /api/startup-fast 拿注入包能跳过本进程的
import brain（~151ms）+ 冷读盘，实测省 ~150-200ms/次。

import core

协议：
- GET /api/startup-fast?q=<query>&budget=<tokens>
- 响应 {"packet": str, "via": "serve"}；任何失败返回非 200，调用方回退本进程。
- 超时 1200ms：快路径的价值就是快，超时宁可直接本进程跑（总成本更低）。

调用方（cli.py cmd_startup）在 config.startup_use_serve 为 True（默认 true）
时先试这条路；面板没开/超时/出错一律静默回退，零风险。
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request

# v6.41.20：补模块级 import core。
# 教训：这个文件**文档字符串里**写着「import core」（是说明文字，不是代码），
# 我上一轮把 `log_event(` 改成 `core.log_event(` 时没有核实真代码里有没有
# import core —— 实际只有 `from core import HOME, load_config`。
# 于是 `_probe_port` 的 except 分支变成 NameError（又被外层 except 吞掉）。
# 检查裸名时**必须看 AST/真代码，不能信文档字符串里的字面**。
import core

_FAST_TIMEOUT = 1.2  # 秒


def _port_is_open(port: int) -> bool:
    """极速 socket 探测（5-10ms）端口是否真有服务监听。
    若端口未开启，直接返回 False，避免 urllib 走系统网络栈死等 1200ms 超时。"""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.02)  # 20ms 足够本地 127.0.0.1 响应
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def try_serve_startup(query: str = "", budget_tokens: int | None = None,
                      port: int | None = None) -> str | None:
    """尝试从常驻面板拿注入包。成功返回注入文本，任何失败返回 None。

    port 缺省时按序探测：1) 面板配置里记录的实际端口（panel_server 启动时写
    config.json 的 panel_port）；2) 默认 18997。探测失败静默回退本进程。
    """
    if port is None:
        port = _probe_port()
    if not _port_is_open(port):
        return None  # 面板没开直接跳过，零延迟回退（从 1200ms 降为 1ms）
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


def _probe_port() -> int:
    """从数据目录 config.json 读面板实际端口；没有就用默认 18997。"""
    try:
        from core import HOME, load_config
        cfg = load_config()
        p = int(cfg.get("panel_port") or 0)
        if p:
            return p
    except Exception as _e:
        core.log_event("startup_fast", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return 18997
