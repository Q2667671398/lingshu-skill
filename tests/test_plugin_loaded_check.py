# -*- coding: utf-8 -*-
"""B2 插件加载自检的底层函数（2026-11-29 新增，本地不入库）。

四步里的可离线部分：副本指纹、启动记录时间、面板健康。
"""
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
              + "import cli\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:800])
    return r.stdout.decode("utf-8-sig", errors="replace")


def test_file_sig_detects_change():
    home = tempfile.mkdtemp(prefix="ls-b2-")
    code = """
import json, pathlib
d = pathlib.Path(r'%s')
a = d / 'a.txt'; b = d / 'b.txt'; c = d / 'c.txt'
a.write_text('相同内容', encoding='utf-8')
b.write_text('相同内容', encoding='utf-8')
c.write_text('不同内容', encoding='utf-8')
print(json.dumps({'same': cli._file_sig(a) == cli._file_sig(b),
                  'diff': cli._file_sig(a) != cli._file_sig(c),
                  'missing': cli._file_sig(d / 'nope.txt')}))
""" % home
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["same"] is True, d
    assert d["diff"] is True, d
    assert d["missing"] == "", d


def test_newest_startup_ts():
    home = tempfile.mkdtemp(prefix="ls-b2-")
    p = pathlib.Path(home) / "lingshu.log"
    now = int(time.time())
    rows = [
        {"ts": now - 500, "kind": "startup", "level": "info", "msg": "会话开始，注入完成"},
        {"ts": now, "kind": "startup", "level": "info", "msg": "会话开始，注入完成"},
        {"ts": now + 999, "kind": "panel", "level": "info", "msg": "面板空闲"},  # 不是启动记录
        {"ts": now + 500, "kind": "startup", "level": "info", "msg": "别的什么"},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n不是JSON\n",
                 encoding="utf-8")
    out = _run("print(cli._newest_startup_ts(r'%s'))" % home, home)
    assert int(out.strip().splitlines()[-1]) == now


def test_newest_startup_ts_missing_log():
    home = tempfile.mkdtemp(prefix="ls-b2-")
    out = _run("print(cli._newest_startup_ts(r'%s'))" % home, home)
    assert int(out.strip().splitlines()[-1]) == 0


def test_ping_panel_returns_none_when_nothing_listens():
    home = tempfile.mkdtemp(prefix="ls-b2-")
    # 用一个几乎肯定没人监听的端口 + 极短超时，验证"探测不到就返回 None、绝不抛"
    out = _run("print(cli._ping_panel(ports=(9,), timeout=0.2))", home)
    assert out.strip().splitlines()[-1] == "None"


def test_doctor_reports_plugin_loaded():
    home = tempfile.mkdtemp(prefix="ls-b2-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                       capture_output=True, env=env, timeout=300)
    txt = r.stdout.decode("utf-8-sig", errors="replace")
    i = txt.find("{")
    assert i >= 0, f"没输出 JSON: {txt[:200]} | {r.stderr[:300]!r}"
    names = {c["name"] for c in json.loads(txt[i:]).get("checks", [])}
    assert "plugin-loaded" in names, names


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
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
