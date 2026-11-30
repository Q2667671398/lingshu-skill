# -*- coding: utf-8 -*-
"""面板入口健壮性回归：端口独占 / 连点竞态 / 快捷方式可重建（本地不入库）。

钉住三条真事故：
  ① Windows 上 SO_REUSEADDR 会允许**两个进程同时监听同一端口**（连点两次 → 两个面板常驻）；
  ② 竞态时输家会弹 MessageBox **阻塞**，或卡在 webbrowser.open 上不退；
  ③ 用户删了桌面快捷方式后没有可发现的恢复路径。
"""
from __future__ import annotations

import json
import os
import pathlib
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _port() -> int:
    return random.randint(21000, 24000)


def _home(**over):
    home = tempfile.mkdtemp(prefix="ls-ent-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, LINGSHU_PANEL_TOKEN="t",
               LINGSHU_NO_MSGBOX="1", PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    cfg = pathlib.Path(home) / "config.json"
    d = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    d.update(over)
    cfg.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return home, env


def _ping(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def _wait_up(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if _ping(port):
            return True
        time.sleep(0.3)
    return False


def _kill_port(port):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"(Get-NetTCPConnection -LocalPort {port} -State Listen "
                            f"-ErrorAction SilentlyContinue).OwningProcess"],
                           capture_output=True, text=True, timeout=20)
        for pid in set(x for x in (r.stdout or "").split() if x.isdigit()):
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, timeout=15)
    except Exception:
        pass


def test_port_is_exclusive():
    """第二个进程绑同一端口必须失败（Windows SO_REUSEADDR 抢占坑）。"""
    port = _port()
    home, env = _home(panel_port=port, panel_idle_minutes=0)
    p1 = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                           "--port", str(port), "--no-browser"], env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        assert _wait_up(port), "第一个面板没起来"
        r = subprocess.run([PY, str(ROOT / "scripts" / "panel_server.py"),
                            "--port", str(port), "--no-browser"], env=env,
                           capture_output=True, timeout=40)
        assert r.returncode != 0, "第二个进程居然也绑成功了——端口不是独占的"
        # 第一个还活着
        assert _ping(port), "第一个面板被顶掉了"
    finally:
        p1.terminate()
        try:
            p1.wait(timeout=5)
        except Exception:
            p1.kill()
        _kill_port(port)


def test_rapid_launch_only_one_stays():
    """连点 3 次：只能有 1 个常驻，其余必须 exit 0（不弹窗、不卡住）。"""
    port = _port()
    home, env = _home(panel_port=port, panel_idle_minutes=0)
    procs = [subprocess.Popen([PY, str(ROOT / "scripts" / "panel_launcher.py")], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
             for _ in range(3)]
    try:
        time.sleep(9)
        alive = [i for i, p in enumerate(procs) if p.poll() is None]
        assert len(alive) == 1, f"应恰好 1 个常驻，实际 {len(alive)} 个（{alive}）"
        assert _ping(port), "端口没有在服务"
        for i, p in enumerate(procs):
            if i in alive:
                continue
            out, err = p.communicate(timeout=20)
            assert p.returncode == 0, f"输家 #{i+1} 退出码 {p.returncode}，应为 0"
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
        _kill_port(port)


def test_launcher_exits_fast_when_already_running():
    """已有服务时，启动器必须在几秒内退出（不能卡在 webbrowser.open 上）。"""
    port = _port()
    home, env = _home(panel_port=port, panel_idle_minutes=0)
    srv = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                            "--port", str(port), "--no-browser"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_up(port), "服务没起来"
        t0 = time.time()
        r = subprocess.run([PY, str(ROOT / "scripts" / "panel_launcher.py")], env=env,
                           capture_output=True, timeout=30)
        dur = time.time() - t0
        assert r.returncode == 0, (r.returncode, r.stderr[:200])
        assert dur < 12, f"启动器耗时 {dur:.1f}s，疑似卡在开浏览器"
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        _kill_port(port)


def test_doctor_reports_shortcut_state():
    """doctor 必须有一项 desktop-shortcut，丢了给 WARN + 恢复命令。"""
    home, env = _home()
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                       capture_output=True, env=env, timeout=180)
    data = json.loads((r.stdout or b"").decode("utf-8", "replace"))
    names = [c["name"] for c in data.get("checks") or []]
    assert "desktop-shortcut" in names, names
    item = next(c for c in data["checks"] if c["name"] == "desktop-shortcut")
    assert item["status"] in ("PASS", "WARN"), item
    if item["status"] == "WARN":
        assert "shortcut --ensure" in item["detail"], item


def test_panel_uses_long_poll_keepalive():
    """面板必须用长轮询保活——只靠 setInterval 会被浏览器后台节流误杀。"""
    html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8")
    assert "/api/alive" in html, "面板没挂长轮询，默认 1 分钟自退可能误杀开着的页面"


def test_ping_is_reachable_without_token():
    """/api/ping 必须免 token——启动器探测时拿不到 token。

    真事故：ping 被 `/api/` 统一 token 闸挡住返回 403，启动器把"自己的面板"
    误判成"别的程序占端口"，连点时报假错误。
    """
    port = _port()
    home, env = _home(panel_port=port, panel_idle_minutes=0)
    srv = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                            "--port", str(port), "--no-browser"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_up(port), "面板没起来"
        # 明确不带 Authorization
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping")
        with urllib.request.urlopen(req, timeout=3) as r:
            assert r.status == 200, r.status
            data = json.loads(r.read().decode())
        assert data.get("app") == "lingshu-panel", data
        # 但其它 API 仍必须挡住
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=3)
            raise AssertionError("/api/config 竟然不需要 token")
        except urllib.error.HTTPError as exc:
            assert exc.code in (401, 403), exc.code
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        _kill_port(port)


def test_legacy_panel_is_recognized():
    """升级过渡期：老面板没有 /api/ping，靠 `GET /` 也要能认出来。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    import panel_launcher as pl
    port = _port()
    home, env = _home(panel_port=port, panel_idle_minutes=0)
    srv = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                            "--port", str(port), "--no-browser"], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_up(port), "面板没起来"
        assert pl._looks_like_panel(port) is True, "回退识别没认出自家面板"
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        _kill_port(port)


def test_legacy_check_rejects_foreign_server():
    """别的程序占端口时，回退识别不能误判成自家面板。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    import panel_launcher as pl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"hello from some other app"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    port = _port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        assert pl._looks_like_panel(port) is False, "把别的程序误判成面板了"
    finally:
        srv.shutdown()
        srv.server_close()


def test_shortcut_ensure_recreates():
    """快捷方式可以幂等重建（用户删了之后能一键找回）。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    import brain  # noqa: F401  合并命名空间
    import desktop_shortcut as ds
    assert ds.SHORTCUT_NAME == "灵枢面板"
    r = ds.ensure()
    assert r.get("ok") or r.get("skipped"), r
    assert ds._panel_script().name == "panel_launcher.py"


def _ensure_utf8_stdout() -> None:
    """stdout/stderr 切 UTF-8——Windows CI 是 cp1252，print 中文会直接崩。"""
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        try:
            import io
            _buf = getattr(_s, "buffer", None)
            if _buf is not None:
                setattr(sys, _name,
                        io.TextIOWrapper(_buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:
            pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    bad = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            bad += 1
            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - bad}/{len(fns)} passed")
    sys.exit(1 if bad else 0)
