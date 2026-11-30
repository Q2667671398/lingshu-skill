# -*- coding: utf-8 -*-
"""B1 额度/认证失败体检（2026-11-29 新增，本地不入库）。

「突然不回复」的常见真因是上游 401/402/403 或 quota/insufficient，
但原先只有 swallowed/failures 统计"吞了几个"，不看"是不是被拒了"。
契约：命中即 WARN 并给出样例；无命中 PASS；坏行/缺文件不得崩。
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
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:800])
    return r.stdout.decode("utf-8-sig", errors="replace")


def _doctor_rows(home: str) -> dict:
    """跑 doctor --json 拿 {name: status}。"""
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                       capture_output=True, env=env, timeout=300)
    txt = r.stdout.decode("utf-8-sig", errors="replace")
    i = txt.find("{")
    if i < 0:
        raise AssertionError(f"doctor --json 没输出 JSON: {txt[:300]} | {r.stderr[:300]!r}")
    d = json.loads(txt[i:])
    return {c["name"]: c["status"] for c in d.get("checks", [])}


def _write_log(home: str, rows: list) -> None:
    p = pathlib.Path(home) / "lingshu.log"
    with p.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def test_clean_home_passes():
    home = tempfile.mkdtemp(prefix="ls-b1-")
    _write_log(home, [{"ts": int(time.time()), "kind": "panel", "level": "info", "msg": "面板空闲"}])
    rows = _doctor_rows(home)
    assert rows.get("auth-quota") == "PASS", rows


def test_quota_failure_warns():
    home = tempfile.mkdtemp(prefix="ls-b1-")
    _write_log(home, [
        {"ts": int(time.time()), "kind": "cron-task", "level": "error",
         "msg": "brain.py 退出码非 0/10；stderr: HTTP 402 Insufficient Balance"},
    ])
    rows = _doctor_rows(home)
    assert rows.get("auth-quota") == "WARN", rows


def test_unauthorized_and_invalid_key_warns():
    home = tempfile.mkdtemp(prefix="ls-b1-")
    _write_log(home, [
        {"ts": int(time.time()), "kind": "llm", "level": "error",
         "msg": "401 Unauthorized: invalid_api_key"},
    ])
    rows = _doctor_rows(home)
    assert rows.get("auth-quota") == "WARN", rows


def test_old_entries_ignored():
    """窗口外的旧记录不该一直报（否则永远清不掉）。"""
    home = tempfile.mkdtemp(prefix="ls-b1-")
    _write_log(home, [
        {"ts": int(time.time()) - 30 * 86400, "kind": "llm", "level": "error",
         "msg": "402 Insufficient Balance"},
    ])
    rows = _doctor_rows(home)
    assert rows.get("auth-quota") == "PASS", rows


def test_garbage_lines_do_not_crash():
    home = tempfile.mkdtemp(prefix="ls-b1-")
    p = pathlib.Path(home) / "lingshu.log"
    p.write_text("这不是 JSON\n{\"ts\": \"bad\"}\n\n", encoding="utf-8")
    rows = _doctor_rows(home)
    assert "auth-quota" in rows, rows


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
