# -*- coding: utf-8 -*-
"""图标可见性回归：快捷方式指向 ASCII 图标路径 + /favicon.ico 返回真图标（本地不入库）。"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-icoh-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=180)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:600])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("无 JSON：" + r.stdout.decode("utf-8", "replace")[-300:])
    return json.loads(lines[-1])


def test_icon_copied_to_ascii_path():
    """图标必须复制到数据目录（纯 ASCII 路径）——中文路径会让 Explorer 回退白图标。"""
    home, env = _env()
    d = _run(env, """
import desktop_shortcut as ds
p = ds._icon_path()
print(json.dumps({
  'path': str(p) if p else None,
  'ascii_only': bool(p) and all(ord(c) < 128 for c in str(p)),
  'in_home': bool(p) and str(p).startswith(str(core.HOME)),
  'is_file': bool(p) and pathlib.Path(p).is_file(),
  'size_ok': bool(p) and pathlib.Path(p).stat().st_size > 2000,
}))
""")
    assert d["is_file"] is True, d
    assert d["ascii_only"] is True, d
    assert d["in_home"] is True, d
    assert d["size_ok"] is True, d


def test_favicon_returns_real_ico():
    """/favicon.ico 必须返回真 ICO（原来恒返回透明 1×1 PNG，标签页图标空白）。"""
    home, env = _env()
    port = 18793
    env2 = dict(env, LINGSHU_PANEL_TOKEN="t")
    proc = subprocess.Popen([PY, str(ROOT / "scripts" / "panel_server.py"),
                             "--port", str(port)], cwd=str(ROOT), env=env2,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        data = None
        for _ in range(40):
            time.sleep(0.4)
            try:
                r = urllib.request.Request(f"http://127.0.0.1:{port}/favicon.ico")
                r.add_header("Authorization", "Bearer t")
                with urllib.request.urlopen(r, timeout=5) as resp:
                    data = resp.read()
                    break
            except Exception:
                continue
        assert data, "拿不到 favicon"
        assert data[:4] == b"\x00\x00\x01\x00", f"不是 ICO：{data[:8]!r}"
        assert len(data) > 2000, f"太小，可能是占位 PNG：{len(data)}B"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def test_panel_html_declares_icon():
    html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8")
    assert 'rel="icon"' in html, "面板页面应声明 rel=icon"
    assert "/favicon.ico" in html, "应指向 /favicon.ico"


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
