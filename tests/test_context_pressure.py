# -*- coding: utf-8 -*-
"""v3.86 上下文压力采集：Python 侧读取 DSH tokenMeter 快照（本地不入库）。"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _run(code: str, home: str) -> str:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
    return r.stdout.decode("utf-8-sig", errors="replace")


def test_token_pressure_read():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    p = pathlib.Path(home) / ".context-pressure.json"
    p.write_text(json.dumps({"ts": int(time.time()), "available": True,
                             "pressure_tokens": 39000, "context_window": 100000,
                             "pct": 39.0, "source": "token-meter"}), encoding="utf-8")
    out = _run("""
import brain,json
tp=brain.token_context_pressure()
wl=brain._water_level()
print(json.dumps({'tp_pct':tp['pct'] if tp else None,'wl_pct':wl['pct'],'wl_source':wl.get('source'),'wl_stale':wl.get('stale')}))
""", home)
    d = json.loads(out.strip().splitlines()[-1])
    assert d["tp_pct"] == 39.0, d
    assert d["wl_source"] == "token-meter", d
    assert d["wl_stale"] is False, d


def test_stale_pressure_ignored():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    p = pathlib.Path(home) / ".context-pressure.json"
    p.write_text(json.dumps({"ts": int(time.time()) - 3600, "available": True,
                             "pressure_tokens": 39000, "context_window": 100000,
                             "pct": 39.0}), encoding="utf-8")
    out = _run("print('none' if brain.token_context_pressure() is None else 'got')", home)
    assert out.strip().splitlines()[-1] == "none", out


def test_unavailable_ignored():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    p = pathlib.Path(home) / ".context-pressure.json"
    p.write_text(json.dumps({"ts": int(time.time()), "available": False,
                             "reason": "no provider usage"}), encoding="utf-8")
    out = _run("print('none' if brain.token_context_pressure() is None else 'got')", home)
    assert out.strip().splitlines()[-1] == "none", out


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
