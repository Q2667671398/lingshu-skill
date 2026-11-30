# -*- coding: utf-8 -*-
"""P9 水位联动：read_pressure 优先 token-meter + 注入降档（本地不入库）。"""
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


def _run(code: str, home: str) -> dict:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
    return json.loads(r.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])


def _home_with_pressure(pct: float) -> str:
    home = tempfile.mkdtemp(prefix="ls-link-")
    p = pathlib.Path(home) / ".context-pressure.json"
    p.write_text(json.dumps({"ts": int(time.time()), "available": True,
                             "pressure_tokens": int(pct * 1000), "context_window": 100000,
                             "pct": pct, "source": "token-meter"}), encoding="utf-8")
    return home


def test_read_pressure_tiers():
    expectations = [(5.0, "full"), (75.0, "lazy"), (90.0, "minimal")]
    for pct, want_tier in expectations:
        d = _run("""
import brain,json
rp=brain.read_pressure()
print(json.dumps({'pct':rp['pct'],'tier':rp['tier'],'source':rp['source']}))
""", _home_with_pressure(pct))
        assert d["pct"] == pct and d["tier"] == want_tier and d["source"] == "token-meter", (pct, d)


def test_injection_shrinks_at_high_pressure():
    # 同一批记忆，高水位注入应显著短于低水位（降档生效）
    def injection_len(pct):
        home = _home_with_pressure(pct)
        env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
        script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
                  + "import brain\n"
                  + "brain.remember('这是一条用于测试注入长度的记忆内容，包含若干细节和标签', source='user')\n"
                  + "print(len(brain.build_injection('测试')))\n")
        r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
        if r.returncode != 0:
            raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
        return int(r.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])
    lo = injection_len(5.0)
    hi = injection_len(90.0)
    assert hi < lo, (lo, hi)


def test_no_sample_falls_back_to_stale():
    """P9 #57：新会话清掉样本后，_water_level 应诚实报 stale（未知），
    不能拿上个会话的数字冒充"本会话实测"。"""
    home = tempfile.mkdtemp(prefix="ls-nosample-")
    # 直接写 config.json（无 set_config API），模拟"上个会话记了 90%"
    (pathlib.Path(home) / "config.json").write_text(json.dumps({
        "last_session_pct": 90.0,
        "last_session_pct_at": int(time.time()) - 3600,
    }), encoding="utf-8")
    d = _run("""
import brain,json
w=brain._water_level()
print(json.dumps({'pct':w['pct'],'source':w['source'],'stale':w['stale'],'last':w.get('last_session_pct')}))
""", home)
    assert d["stale"] is True, d
    assert d["source"] != "token-meter", d
    assert d["last"] == 90.0, d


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
