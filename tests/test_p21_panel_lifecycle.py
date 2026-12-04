# -*- coding: utf-8 -*-
"""面板生命周期回归：ping / shutdown / 空闲配置 / 启动器单实例 / 心跳（本地不入库）。

注：空闲自退的完整等待（~90 秒）不适合放进测试套件，已在开发时手工验证过
（panel_idle_minutes=1 → 91 秒后自动退出）。这里只钉"配置可读 + 机制在位"。
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable
TOKEN = "t"


def _home(**cfg_over):
    home = tempfile.mkdtemp(prefix="ls-life-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, LINGSHU_PANEL_TOKEN=TOKEN,
               PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    cfg = pathlib.Path(home) / "config.json"
    d = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    d.update(cfg_over)
    cfg.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return home, env


def _ping(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def _alive(port):
    s = socket.socket(); s.settimeout(0.6)
    try:
        s.connect(("127.0.0.1", port)); return True
    except Exception:
        return False
    finally:
        s.close()


def _serve(env, port):
    p = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                          "--port", str(port), "--no-browser"], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        time.sleep(0.3)
        if _ping(port):
            return p
    p.terminate()
    raise AssertionError("面板服务没起来")


def test_ping_is_token_free_and_identifies_app():
    home, env = _home()
    p = _serve(env, 18811)
    try:
        info = _ping(18811)          # 故意不带 token
        assert info and info.get("app") == "lingshu-panel", info
        assert info.get("port") == 18811, info
        assert info.get("pid"), info
    finally:
        p.terminate(); p.wait(timeout=5)


def test_shutdown_stops_the_server():
    home, env = _home()
    p = _serve(env, 18812)
    try:
        r = urllib.request.Request("http://127.0.0.1:18812/api/shutdown",
                                   data=b"{}", method="POST")
        r.add_header("Authorization", "Bearer " + TOKEN)
        r.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(r, timeout=5) as resp:
            assert json.loads(resp.read().decode()).get("ok") is True
        gone = False
        for _ in range(25):
            time.sleep(0.4)
            if not _alive(18812):
                gone = True
                break
        assert gone, "shutdown 之后端口仍可连——进程没退出"
    finally:
        try:
            p.terminate(); p.wait(timeout=5)
        except Exception:
            p.kill()


def test_idle_default_is_one_and_zero_disables():
    """panel_idle_minutes 默认 30；0 = 永不退。"""
    home, env = _home()
    r = subprocess.run([PY, "-c",
                        "import sys;sys.path.insert(0,r'%s');"
                        "import brain,core;"
                        "print(core.load_config().get('panel_idle_minutes'))"
                        % str(ROOT / "scripts")],
                       capture_output=True, env=env, timeout=60)
    val = (r.stdout or b"").decode().strip()
    assert val == "1", f"默认应为 1（关掉页面尽快回收），实际 {val}"

    home2, env2 = _home(panel_idle_minutes=0)
    p = _serve(env2, 18813)
    try:
        time.sleep(1)
        assert _alive(18813), "idle=0 时服务应保持运行"
    finally:
        p.terminate(); p.wait(timeout=5)


def test_alive_endpoint_exists():
    """长轮询端点 /api/alive 必须存在（抗后台定时器节流靠它）。"""
    home, env = _home()
    p = _serve(env, 18815)
    try:
        # 它会被按住最多 25 秒；这里只用 1 秒超时确认"不是 404"
        # LS-150（v5.70）：仅接受真实端点响应——连接拒绝/重置/DNS 错误都算失败！
        # 旧实现 `except Exception: got = True` 把所有网络故障都当"服务端按住"，
        # 服务根本没起来（连接拒绝）也照样通过。现在只有 404 之外的真实 HTTP 响应
        # 或明确的读超时（服务端按住长轮询）才通过。
        try:
            urllib.request.urlopen("http://127.0.0.1:18815/api/alive", timeout=1).read()
            got = True
        except urllib.error.HTTPError as exc:
            got = exc.code != 404
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", "")
            got = isinstance(reason, TimeoutError) or "timed out" in str(reason).lower()
        except (TimeoutError, socket.timeout):
            got = True          # 读超时=正常（服务端正按住它）
        except Exception:
            got = False         # 连接拒绝/重置/DNS 等其他故障 = 服务不可达 = 失败
        assert got, "/api/alive 不可达或返回 404，长轮询端点不存在"
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()


def test_heartbeat_and_quit_button_in_panel():
    html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8")
    assert "/api/ping" in html, "面板缺保活心跳"
    assert "btn-panel-quit" in html, "面板缺「退出服务」按钮"


def test_shortcut_points_to_launcher():
    """快捷方式必须指向启动器（单实例），不是 panel_server 本体。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    import brain  # noqa: F401  合并命名空间
    import desktop_shortcut as ds
    assert ds._panel_script().name == "panel_launcher.py", ds._panel_script()


def test_launcher_singleton_does_not_double_start():
    """已在跑时启动器只应退出 0，不新起进程（端口不会被二次绑定）。"""
    home, env = _home(panel_port=18814)
    p = _serve(env, 18814)
    try:
        r = subprocess.run([PY, str(ROOT / "scripts" / "panel_launcher.py")],
                           capture_output=True, env=env, timeout=60)
        assert r.returncode == 0, (r.returncode, r.stderr[:300])
        # 原服务还在（说明没被顶掉，也没因端口冲突崩）
        assert _alive(18814), "启动器不该把已有服务搞挂"
    finally:
        p.terminate(); p.wait(timeout=5)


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
