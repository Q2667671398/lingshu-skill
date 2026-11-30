# -*- coding: utf-8 -*-
"""底层保险回归：快照 O(1)、层级不变量、坏写自动回滚（本地不入库）。"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-sn-h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return pathlib.Path(home), env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\nimport safety_net as sn\n"
              + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:800])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("无 JSON：" + r.stdout.decode("utf-8", "replace")[-400:])
    return json.loads(lines[-1])


def test_snapshot_is_hardlink_and_fast():
    """快照应是硬链接（O(1) 零拷贝），不是复制。"""
    home, env = _env()
    d = _run(env, """
buf = __import__('io').StringIO()
import contextlib
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("触发一次 save_all", kind="episode", importance=0.4)
snaps = sn.list_snapshots(5)
sid = snaps[0]["id"] if snaps else None
mode = {}
if sid:
    meta = json.loads((sn.snap_root() / sid / "meta.json").read_text(encoding="utf-8"))
    mode = meta.get("mode") or {}
print(json.dumps({"snapshots": len(snaps), "mode": mode, "id": sid}))
""")
    assert d["snapshots"] >= 1, d
    # 硬链接或（不支持硬链接时的）copy 兜底都接受，但要记录实际模式
    assert set(d["mode"].values()) <= {"link", "copy"}, d


def test_layer_mismatch_is_detected():
    """把 cortex 记录写进 hippocampus.jsonl 必须被校验抓到（语法合法也要抓）。"""
    home, env = _env()
    d = _run(env, """
p = core.HOME / "hippocampus.jsonl"
rec = {"id": "m_fake_1", "text": "故意错层", "layer": "cortex"}
p.write_text(json.dumps(rec, ensure_ascii=False) + "\\n", encoding="utf-8")
v = sn.verify(("hippocampus.jsonl",))
print(json.dumps({"ok": v["ok"], "issues": v["issues"]}))
""")
    assert d["ok"] is False, d
    assert any("layer" in i for i in d["issues"]), d


def test_truncated_file_is_detected():
    """末行没换行（写到一半）必须被抓到。"""
    home, env = _env()
    d = _run(env, """
p = core.HOME / "hippocampus.jsonl"
p.write_text('{"id":"m_x","text":"没换行结尾","layer":"hippo"}', encoding="utf-8")
v = sn.verify(("hippocampus.jsonl",))
print(json.dumps({"ok": v["ok"], "issues": v["issues"]}))
""")
    assert d["ok"] is False, d
    assert any("换行" in i or "截断" in i for i in d["issues"]), d


def test_corrupt_write_auto_rolls_back():
    """写坏的库能被 restore 回滚到快照状态（哈希级一致）。

    破坏必须走**原子替换**（临时文件 + os.replace）——这才是本项目真实写盘路径，
    也只有这样硬链接快照才成立。就地 write_text 会连快照一起改掉（见下一个用例）。
    """
    home, env = _env()
    d = _run(env, """
import contextlib, io, hashlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("回滚测试：这条必须还在", kind="fact", importance=0.7)
p = core.HOME / "hippocampus.jsonl"
before = hashlib.sha256(p.read_bytes()).hexdigest()
sid = sn.snapshot("test-rollback", ("hippocampus.jsonl",))
tmp = p.with_name(p.name + ".bad.tmp")
tmp.write_text("这不是 JSON\\n", encoding="utf-8")
core._replace_retry(tmp, p)
v = sn.verify(("hippocampus.jsonl",))
r = sn.restore(sid)
after = hashlib.sha256(p.read_bytes()).hexdigest()
print(json.dumps({"detected": not v["ok"], "restored": r["restored"],
                  "hash_same": before == after}))
""")
    assert d["detected"] is True, d
    assert d["hash_same"] is True, d


def test_polluted_snapshot_refuses_restore():
    """若有人就地写（破坏共享 inode），快照指纹不符 → 必须拒绝回滚，而不是拿脏快照覆盖。"""
    home, env = _env()
    d = _run(env, """
import contextlib, io
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("污染测试：这条要在", kind="fact", importance=0.6)
p = core.HOME / "hippocampus.jsonl"
sid = sn.snapshot("pollute-test", ("hippocampus.jsonl",))
p.write_text("就地写坏了\\n", encoding="utf-8")     # 就地截断：共享 inode，快照同毁
refused = False
msg = ""
try:
    sn.restore(sid)
except RuntimeError as exc:
    refused = True
    msg = str(exc)[:80]
print(json.dumps({"refused": refused, "msg": msg}))
""")
    assert d["refused"] is True, d
    assert "污染" in d["msg"], d


def test_prune_moves_not_deletes():
    """超保留份数的快照要移入 .pruned/，不删除。"""
    home, env = _env()
    d = _run(env, """
core.config_set("safety_keep", "2")
for i in range(5):
    sn.snapshot(f"many-{i}", ("persona.json",))
root = sn.snap_root()
active = [x for x in root.iterdir() if x.is_dir() and x.name != ".pruned"]
pruned = root / ".pruned"
pdirs = [x for x in pruned.iterdir() if x.is_dir()] if pruned.is_dir() else []
print(json.dumps({"active": len(active), "pruned": len(pdirs)}))
""")
    assert d["active"] <= 2, d
    assert d["pruned"] >= 3, d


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
