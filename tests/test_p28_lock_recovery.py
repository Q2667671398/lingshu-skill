# -*- coding: utf-8 -*-
"""写锁自愈回归（本地不入库）。

真事故（v5.16 挖出来的）：Windows 上 `_pid_alive` 对**不存在的 pid** 也返回 True
（`OpenProcess` 失败时"保守判活"），于是崩溃/被杀进程留下的 `.lock` 永远不算陈旧；
而 `STALE_LOCK_SECONDS(30) > _locked.timeout(10)`，一次异常退出就让后续写入
**连续报"等不到写锁"**，只能手动删锁文件。这里钉住四条自愈通道：

  ① pid 不存在 → 判死（GetLastError=87 与"无权限"区分开）
  ② 已死进程的锁 → 1 秒内接管（不是 10 秒超时）
  ③ 本进程遗留的孤儿锁 → 快速接管
  ④ 空锁文件（O_CREAT 与写 pid 之间的窗口）→ 过宽限后接管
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


def _env():
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p28-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,os,time;sys.path.insert(0,r'%s')\n"
              % str(ROOT / "scripts")
              + "import brain, core, memory as mem\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:900])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_dead_pid_is_dead():
    """不存在的 pid 必须判死（曾因"保守判活"导致死锁永不回收）。"""
    home, env = _env()
    d = _run(env, '''
print(json.dumps({"dead": core._pid_alive(999999),
                  "self": core._pid_alive(os.getpid())}))
''')
    assert d["dead"] is False, d
    assert d["self"] is True, d


def test_dead_owner_lock_taken_over_fast():
    """已死进程留下的锁：应在 ~1 秒内接管，而不是等满 10 秒超时。"""
    home, env = _env()
    d = _run(env, '''
target = core.HOME / "hippocampus.jsonl"
lock = target.with_name(target.name + ".lock")
lock.write_text("999999 fakehost", encoding="utf-8")
old = time.time() - 2
os.utime(lock, (old, old))
t0 = time.time()
with core._locked(target):
    took = time.time() - t0
print(json.dumps({"took": round(took, 2), "released": not lock.exists()}))
''')
    assert d["took"] < 5, f"接管耗时 {d['took']}s，太慢了（应 ~1s）：{d}"
    assert d["released"] is True, d


def test_self_orphan_lock_taken_over():
    """锁里写着本进程 pid 但本进程没持有 → 孤儿，快速接管。"""
    home, env = _env()
    d = _run(env, '''
target = core.HOME / "hippocampus.jsonl"
lock = target.with_name(target.name + ".lock")
lock.write_text(str(os.getpid()), encoding="utf-8")
old = time.time() - 2
os.utime(lock, (old, old))
t0 = time.time()
with core._locked(target):
    took = time.time() - t0
print(json.dumps({"took": round(took, 2)}))
''')
    assert d["took"] < 5, d


def test_empty_lock_taken_over():
    """空锁文件（创建与写 pid 之间的窗口）过宽限后应被接管。"""
    home, env = _env()
    d = _run(env, '''
target = core.HOME / "hippocampus.jsonl"
lock = target.with_name(target.name + ".lock")
lock.write_text("", encoding="utf-8")
old = time.time() - 3
os.utime(lock, (old, old))
t0 = time.time()
with core._locked(target):
    took = time.time() - t0
print(json.dumps({"took": round(took, 2)}))
''')
    assert d["took"] < 5, d


def test_dead_lock_does_not_block_remember():
    """端到端：留一把死锁后，remember 仍能写成功（这是用户实际会遇到的场景）。"""
    home, env = _env()
    d = _run(env, '''
target = core.HOME / "hippocampus.jsonl"
lock = target.with_name(target.name + ".lock")
lock.write_text("999999 fakehost", encoding="utf-8")
old = time.time() - 2
os.utime(lock, (old, old))
t0 = time.time()
rec, _ = mem.remember("死锁之后的写入应当成功", kind="fact", importance=0.5)
print(json.dumps({"ok": bool(rec.get("id")), "took": round(time.time() - t0, 2)}))
''')
    assert d["ok"] is True, d
    assert d["took"] < 8, d


def test_live_owner_lock_is_respected():
    """活着的**别的**进程持锁时不能抢（否则会两个进程同时写）。"""
    home, env = _env()
    # 由父测试进程自己当"活着的持锁者"
    holder = os.getpid()
    body = '''
target = core.HOME / "hippocampus.jsonl"
lock = target.with_name(target.name + ".lock")
lock.write_text(str(HOLDER_PID) + " host", encoding="utf-8")
old = time.time() - 5
os.utime(lock, (old, old))
t0 = time.time()
try:
    with core._locked(target, timeout=2.0):
        got = True
except TimeoutError:
    got = False
print(json.dumps({"acquired": got, "took": round(time.time() - t0, 2)}))
'''.replace("HOLDER_PID", str(holder))
    d = _run(env, body)
    assert d["acquired"] is False, f"抢了活进程的锁：{d}"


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
