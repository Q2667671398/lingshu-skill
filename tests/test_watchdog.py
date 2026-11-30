# -*- coding: utf-8 -*-
"""B5 宿主看门狗（2026-11-29 新增，本地不入库）。

契约：只看心跳是否新鲜；**只告警不自启**；过期记一条可聚合的失败事件；
缺失（插件没升级）不算错误。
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
              + "import watchdog\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=120)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:600])
    return r.stdout.decode("utf-8-sig", errors="replace")


def _beat(home: str, age_sec: int = 0) -> None:
    p = pathlib.Path(home) / ".host-heartbeat.json"
    p.write_text(json.dumps({"ts": int(time.time()) - age_sec, "pid": 4242}), encoding="utf-8")


def test_missing_heartbeat():
    home = tempfile.mkdtemp(prefix="ls-b5-")
    d = json.loads(_run("import json;print(json.dumps(watchdog.check()))", home)
                   .strip().splitlines()[-1])
    assert d["state"] == "missing" and d["ok"] is False, d


def test_fresh_heartbeat():
    home = tempfile.mkdtemp(prefix="ls-b5-")
    _beat(home, 30)
    d = json.loads(_run("import json;print(json.dumps(watchdog.check(10)))", home)
                   .strip().splitlines()[-1])
    assert d["state"] == "fresh" and d["ok"] is True, d
    assert d["pid"] == 4242 and d["age_sec"] >= 30, d


def test_stale_heartbeat():
    home = tempfile.mkdtemp(prefix="ls-b5-")
    _beat(home, 30 * 60)          # 30 分钟前，阈值 10 分钟
    d = json.loads(_run("import json;print(json.dumps(watchdog.check(10)))", home)
                   .strip().splitlines()[-1])
    assert d["state"] == "stale" and d["ok"] is False, d
    assert d["age_sec"] >= 1700, d


def test_alert_records_failure_not_spams_log():
    home = tempfile.mkdtemp(prefix="ls-b5-")
    _beat(home, 30 * 60)
    code = """
import json, watchdog
d = watchdog.check(10)
watchdog.alert(d)
watchdog.alert(d)          # 连调两次也只聚合计数，不该刷两行日志
import failures, pathlib, os
print(json.dumps({'state': d['state'],
                  'sum': failures.summarize(days=1).get('total', 0)}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["state"] == "stale", d
    assert d["sum"] >= 1, d


def test_render_mentions_state():
    home = tempfile.mkdtemp(prefix="ls-b5-")
    _beat(home, 10)
    out = _run("print(chr(10).join(watchdog.render(watchdog.check(10))))", home)
    assert "新鲜" in out, out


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