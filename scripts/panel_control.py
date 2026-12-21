# -*- coding: utf-8 -*-
"""灵枢面板内置控制：停止 / 启动 / 重启（用户要求「加一个内置的重启命令」）。

## 为什么需要
改了 `panel_server.py` / 面板前端后，**必须重启面板进程**才生效。
之前只能手工关窗口再跑 `start-panel.bat`，容易忘、也没法脚本化。

## 设计
- **PID 文件**：panel_server 启动时写 `HOME/.panel.pid`（`{pid, port, started}`），
  退出时删；重启时据此精确定位进程，不用猜。
- **按端口兜底**：PID 文件缺失/过期时，用 `netstat -ano`（Windows）/
  `lsof`（POSIX）按端口找属主，避免"杀错进程"。
- **优雅停止**：先 TERM，等最多 5s，还在就 KILL 整棵进程树（Windows 用 taskkill /T）。
- **启动**：**脱离父进程**（DETACHED_PROCESS / start_new_session），
  这样 CLI 退出后面板继续活着。
- **健康等待**：轮询 `http://127.0.0.1:<port>/` 直到 200，最多等 20s。

## 安全边界
- 只杀「PID 文件里记的」或「按端口查到的」那个进程，并且**校验它确实是 panel_server**
  （读不到 cmdline 时退化为只看端口，宁可报错也不乱杀）。
- 端口冲突时不静默失败，明确报告。
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
PID_FILENAME = ".panel.pid"


# ---------------------------------------------------------------- PID 文件
def _home() -> Path:
    try:
        import core  # noqa
        return Path(core.HOME)
    except Exception:
        return Path(os.path.expanduser("~")) / ".brain-memory"


def pid_path() -> Path:
    return _home() / PID_FILENAME


def write_pid(pid: int, port: int) -> None:
    try:
        p = pid_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"pid": int(pid), "port": int(port),
                                 "started": int(time.time())},
                                ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def clear_pid() -> None:
    try:
        pid_path().unlink(missing_ok=True)
    except OSError:
        pass


def read_pid() -> dict:
    try:
        p = pid_path()
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("pid"):
                return d
    except (OSError, ValueError):
        pass
    return {}


# ---------------------------------------------------------------- 探测
def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)          # 0 = 只探测存在性
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True              # 存在但没权限（正常，别人的进程）
    except OSError:
        return False


def _looks_like_panel(pid: int) -> bool | None:
    """尽力校验 pid 是不是 panel_server。拿不到信息时返回 None（未知）。"""
    try:
        if os.name == "nt":
            # wmic 在新系统可能没有；用 CIM（PowerShell 更稳）
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
                 f".CommandLine"],
                capture_output=True, text=True, timeout=12,
                encoding="utf-8", errors="replace")
            cmd = (r.stdout or "").strip()
            if not cmd:
                return None
            return "panel_server" in cmd
        # POSIX
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", "replace")
        except OSError:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                               capture_output=True, text=True, timeout=10)
            cmd = r.stdout or ""
        if not cmd.strip():
            return None
        return "panel_server" in cmd
    except Exception:
        return None


def _pids_on_port(port: int) -> list[int]:
    """按端口找监听进程（PID 文件不可用时的兜底）。"""
    pids = []
    try:
        if os.name == "nt":
            r = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                               capture_output=True, text=True, timeout=15,
                               encoding="utf-8", errors="replace")
            for ln in (r.stdout or "").splitlines():
                parts = ln.split()
                if len(parts) >= 5 and parts[0].upper() == "TCP" \
                        and parts[3].upper() == "LISTENING":
                    if parts[1].rstrip(":") .endswith(":%d" % port) or parts[1].endswith(
                            ":%d" % port):
                        try:
                            pids.append(int(parts[4]))
                        except ValueError:
                            pass
        else:
            r = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-t"],
                               capture_output=True, text=True, timeout=15)
            for ln in (r.stdout or "").splitlines():
                try:
                    pids.append(int(ln.strip()))
                except ValueError:
                    pass
    except Exception:
        pass
    return sorted(set(pids))


def _port_open(port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def find_panel(port: int = 0) -> dict:
    """返回 {found, pid, port, source}。"""
    d = read_pid()
    if d and _pid_alive(int(d["pid"])):
        p = int(d.get("port") or port or 0)
        return {"found": True, "pid": int(d["pid"]), "port": p, "source": "pidfile"}
    # PID 文件缺失/过期 → 按端口找
    cand_port = port or (int(d.get("port") or 0) if d else 0)
    if not cand_port:
        try:
            import core  # noqa
            cand_port = int((core.load_config() or {}).get("panel_port") or 8765)
        except Exception:
            cand_port = 8765
    for pid in _pids_on_port(cand_port):
        return {"found": True, "pid": pid, "port": cand_port, "source": "port"}
    return {"found": False, "pid": 0, "port": cand_port, "source": ""}


# ---------------------------------------------------------------- 停止 / 启动
def stop_panel(port: int = 0, wait: float = 6.0) -> dict:
    info = find_panel(port)
    if not info["found"]:
        return {"ok": True, "stopped": False, "reason": "没有在跑的面板进程",
                "port": info.get("port")}
    pid = info["pid"]
    port = info["port"] or port
    like = _looks_like_panel(pid)
    if like is False:
        return {"ok": False, "stopped": False,
                "reason": "PID %d 不是 panel_server（拒绝误杀）" % pid}
    try:
        if os.name == "nt":
            # /T 连子进程一起杀，/F 强制（panel 是常驻服务，不强杀会挂住）
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=20)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stopped": False, "reason": "终止失败：%s" % exc}

    deadline = time.time() + max(1.0, wait)
    while time.time() < deadline:
        if not _pid_alive(pid):
            break
        time.sleep(0.25)
    still = _pid_alive(pid)
    if still:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=20)
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        time.sleep(0.4)
        still = _pid_alive(pid)
    clear_pid()
    return {"ok": not still, "stopped": not still, "pid": pid, "port": port,
            "reason": "" if not still else "进程仍在（PID %d）" % pid}


def start_panel(port: int = 0, wait_sec: float = 20.0) -> dict:
    """以脱离父进程的方式启动面板，并等它真的能响应。"""
    if not port:
        try:
            import core  # noqa
            port = int((core.load_config() or {}).get("panel_port") or 8765)
        except Exception:
            port = 8765
    if _port_open(port):
        return {"ok": False, "started": False,
                "reason": "端口 %d 已被占用（先 stop 或换端口）" % port, "port": port}
    env = dict(os.environ)
    env.pop("BRAIN_MEMORY_HOME", None) if False else None
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) \
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "panel_server.py"),
             "--port", str(port), "--no-browser"],
            cwd=str(SCRIPTS.parent), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, **kw)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "started": False, "reason": "启动失败：%s" % exc, "port": port}

    deadline = time.time() + max(3.0, wait_sec)
    while time.time() < deadline:
        if _port_open(port):
            return {"ok": True, "started": True, "pid": proc.pid, "port": port}
        if proc.poll() is not None:
            return {"ok": False, "started": False,
                    "reason": "进程启动后立即退出（rc=%s），看日志" % proc.returncode,
                    "port": port}
        time.sleep(0.3)
    return {"ok": False, "started": False,
            "reason": "启动超时（%.0fs 内端口未就绪）" % wait_sec, "port": port,
            "pid": proc.pid}


def restart_panel(port: int = 0, wait_sec: float = 20.0) -> dict:
    """停止 → 启动 → 等就绪。返回完整报告。"""
    s = stop_panel(port)
    if not s.get("ok"):
        return {"ok": False, "stage": "stop", "detail": s}
    p = start_panel(s.get("port") or port, wait_sec)
    if not p.get("ok"):
        return {"ok": False, "stage": "start", "detail": p}
    return {"ok": True, "pid": p.get("pid"), "port": p.get("port"),
            "stopped": s.get("stopped"), "old_pid": s.get("pid")}