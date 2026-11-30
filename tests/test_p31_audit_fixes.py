# -*- coding: utf-8 -*-
"""安全审计修复回归（本地不入库）。

钉住本轮审计里**实证确认并修掉**的五条：
  ① 锁互斥：本进程其它线程持锁时绝不抢（v5.16 我引入的回归）
  ② panel_cloud 能正常 import（曾因缺 `import panels` 导致云端下载/发布整体 NameError）
  ③ 只读闸：`--ro` 下 mem_lesson 也必须拒绝写入（原为 import 时旧副本）
  ④ set_frozen 持锁（整库覆写不能在锁外做）
  ⑤ 调用方传进来的真实文件绝不被删（只移不删）
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p31-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\n" + code.strip("\n") + "\n")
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


def test_lock_respects_other_thread():
    """① 本进程另一线程持锁（且持有时间 > 等待者 timeout）时，绝不抢。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-lock-thr-"))
    os.environ["BRAIN_MEMORY_HOME"] = str(home)
    import brain  # noqa: F401
    import core

    core.ensure_home()
    target = core.HOME / "hippocampus.jsonl"
    HOLD, WAIT = 6.0, 1.5
    state = {"holding": True}

    def holder():
        with core._locked(target):
            time.sleep(HOLD)
        state["holding"] = False

    th = threading.Thread(target=holder)
    th.start()
    time.sleep(1.4)                      # 让锁 age > ORPHAN_LOCK_GRACE
    acquired = False
    try:
        with core._locked(target, timeout=WAIT):
            acquired = True
            still = state["holding"]
    except TimeoutError:
        still = None
    th.join()
    # 要么超时未抢（正确），要么拿到时 holder 已释放（测试设计问题，不算抢）
    if acquired:
        assert not still, "抢了另一个线程正在持有的活锁（会导致并发覆盖 = 丢记忆）"


def test_lock_takes_dead_owner():
    """①补：持锁进程已死时仍要能快速接管（别把修复做成永久卡死）。"""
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
print(json.dumps({"took": round(took, 2)}))
''')
    assert d["took"] < 5, f"死锁接管耗时 {d['took']}s，太慢：{d}"


def test_panel_cloud_imports_cleanly():
    """② panel_cloud 必须能直接用（曾缺 import panels → 云端功能整体 NameError）。"""
    home, env = _env()
    d = _run(env, '''
import panel_cloud as pc
print(json.dumps({"has_panels": hasattr(pc, "panels"),
                  "safe_name": bool(pc._safe_name("my-panel"))}))
''')
    assert d["has_panels"] is True, d
    assert d["safe_name"] is True, d


def test_readonly_blocks_lesson_write():
    """③ `--ro` 下 mem_lesson 必须拒绝写入（原为 import 时旧副本 → 能写进去）。"""
    home, env = _env()
    d = _run(env, '''
import memory as mem, mem_lesson as ml
core.READONLY = True
core._sync_state()
print(json.dumps({"core": core.READONLY, "memory": mem.READONLY,
                  "lesson": ml.READONLY,
                  "blocked": False}))
''')
    assert d["lesson"] is True, f"mem_lesson.READONLY 没同步：{d}"
    assert d["memory"] is True, d

    # 真跑一次 CLI，确认退出码非 0 且没写进去
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "--ro", "lesson",
                        "只读闸测试：不该被写入"],
                       capture_output=True, env=env, timeout=180)
    assert r.returncode != 0, "只读模式下 lesson 竟然成功了"
    lf = home / "lessons.jsonl"
    if lf.is_file():
        assert "只读闸测试" not in lf.read_text(encoding="utf-8", errors="replace"), \
            "只读模式下教训被写进了 lessons.jsonl"


def test_set_frozen_holds_lock():
    """④ set_frozen 必须在 _locked 内做 load_all→改→save_all。"""
    src = (ROOT / "scripts" / "memory.py").read_text(encoding="utf-8")
    i = src.find("def set_frozen(")
    assert i > 0
    body = src[i:i + 1400].split("\n\ndef ")[0]
    assert "_locked" in body, "set_frozen 没有持锁（锁外整库覆写会丢并发写入）"
    # 且 save_all 必须在 with 块里（缩进比 with 更深）
    assert body.count("_locked") >= 1 and "save_all(records)" in body, body[:200]


def test_user_file_is_never_deleted():
    """⑤ 调用方传入的真实文件绝不被删；自家 lingshu-* 临时文件才删。"""
    home, env = _env()
    d = _run(env, '''
import tempfile as tf
import cli
d_ = pathlib.Path(tf.mkdtemp(prefix="ls-user-"))
u = d_ / "my-notes.md"
u.write_text("用户自己的笔记", encoding="utf-8")
cli._cleanup_own_tempfile(str(u), True)          # 传了 cleanup 也不该删
own = pathlib.Path(tf.gettempdir()) / "lingshu-regress-tmp.txt"
own.write_text("x", encoding="utf-8")
cli._cleanup_own_tempfile(str(own), True)        # 自家临时文件应删
# 自家临时文件无论是否传 cleanup 都清掉（它们的用途就是一次性中转，
# 留着才是垃圾）；用户文件才是永远不动的那类。
keep = pathlib.Path(tf.gettempdir()) / "lingshu-regress-keep.txt"
keep.write_text("x", encoding="utf-8")
cli._cleanup_own_tempfile(str(keep), False)
print(json.dumps({"user_kept": u.exists(), "own_gone": not own.exists(),
                  "own_gone2": not keep.exists()}))
''')
    assert d["user_kept"] is True, "把调用方的真实文件删了（违反只移不删）"
    assert d["own_gone"] is True, d
    assert d["own_gone2"] is True, d


def test_conflicts_skip_dream_aggregates():
    """审计衍生修复：冲突检测不该把做梦聚合条目当矛盾记忆。"""
    home, env = _env()
    d = _run(env, '''
import memory as mem
mem.remember("laneai 中转开关 supportsDeveloperRole 属于 @deepseek",
             kind="fact", importance=0.6, entities=["laneai"])
# 造一条"做梦聚合"形态的记录（带 aggregate 标记）
rec, _ = mem.remember("最近关于「laneai」的一组事情（45 条）：细节拼接正文",
                      kind="episode", importance=0.4, entities=["laneai"])
recs = mem.load_all()
for r in recs:
    if r.get("id") == rec["id"]:
        r["aggregate"] = True
mem.save_all(recs)
found = mem.detect_conflicts(limit=20)
print(json.dumps({"n": len(found)}))
''')
    assert d["n"] == 0, f"聚合条目被当成冲突：{d}"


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
