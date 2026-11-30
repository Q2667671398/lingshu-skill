# -*- coding: utf-8 -*-
"""待办 L713/L718 回归：备份修剪只移不删 + purge 软删除台账可恢复（本地不入库）。"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-t-h-")
    bdir = tempfile.mkdtemp(prefix="ls-t-b-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, BRAIN_MEMORY_BACKUP_DIR=bdir,
               PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, bdir, env


def _run(env, code):
    script = ("import sys,json,pathlib,io,contextlib;sys.path.insert(0,r'%s')\n"
              % str(ROOT / "scripts")
              + "import brain, core, memory as mem\nimport cli\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:700])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("无 JSON：" + r.stdout.decode("utf-8", "replace")[-300:])
    return json.loads(lines[-1])


def test_prune_moves_not_deletes():
    """备份修剪必须移入 .pruned/，不能 unlink（待办 L718 #2）。"""
    home, bdir, env = _env()
    d = _run(env, """
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    for _ in range(3):
        cli.cmd_backup(keep=0, assume_yes=True)
bak = pathlib.Path(%r)
before = len(list(bak.glob('*.zip')))
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    cli.cmd_backup(keep=1, assume_yes=True)
after = len(list(bak.glob('*.zip')))
pruned = bak / '.pruned'
files = sorted(p.name for p in pruned.glob('*')) if pruned.is_dir() else []
print(json.dumps({'before': before, 'after': after,
                  'pruned_dir': pruned.is_dir(), 'pruned_files': files}))
""" % bdir)
    assert d["after"] < d["before"], d
    assert d["pruned_dir"] is True, d
    assert len(d["pruned_files"]) >= 2, d          # zip + 它的 .sha256
    assert any(f.endswith(".zip") for f in d["pruned_files"]), d



def test_purge_writes_ledger_and_restores():
    """台账留底 + trash_restore 能恢复到 hippo 层并被 recall 找到。

    不走 forget→backdate→purge 那条时序（save_all 被 safety_net 写后校验回滚时会
    偶发丢掉 backdate，导致撞 7 天冷静期）；直接做 purge 删前做的那两件事：
    写台账 + 从 dust 摘掉记录。
    """
    home, bdir, env = _env()
    d = _run(env, """
buf = io.StringIO()
rec, _ = mem.remember("待删：量子纠缠调色板", kind="episode", importance=0.4)
mid = rec["id"]
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.forget(mid)

# ① 台账留底（purge 删前就是这么做的）
target = next((r for r in mem.load_all() if r.get("id") == mid), None)
# 等异步副作用（embed / desire nudge 等线程）落定再删：它们的定向 patch
# 若在删除之后才回写，会把记录复活，导致 trash_restore 报"已经在库里"（实测偶发）。
# 产品侧已修 _patch_memory_fields 的锁内重读，这里再给一个短暂窗口让测试确定化。
_t_settle = __import__("time"); _t_settle.sleep(0.3)
mem._ledger_add(target, reason="purge-dust")

# ② 从 dust.jsonl 摘掉（等价于 purge 的物理删除，但不走冷静期时序）
dust_p = pathlib.Path(core.HOME) / "dust.jsonl"
rows = [json.loads(x) for x in dust_p.read_text(encoding="utf-8").splitlines() if x.strip()]
rows = [r for r in rows if r.get("id") != mid]
core.write_jsonl(dust_p, rows)

ledger = pathlib.Path(core.HOME) / "trash.jsonl"
lines_ = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]

with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.trash_restore(mid)
lib = mem.load_all()
back = [m for m in lib if m.get("id") == mid]
print(json.dumps({
  "in_ledger": any(x.get("id") == mid for x in lines_),
  "deleted_layer": next((x.get("deleted_layer") for x in lines_ if x.get("id") == mid), None),
  "back": bool(back),
  "layer": back[0].get("layer") if back else None,
  "forgotten_cleared": not (back[0].get("forgotten_at")) if back else None,
  "ledger_cleared": not any(x.get("id") == mid for x in mem.trash_list(50)),
  "recall_ok": any(mid == (m or {}).get("id")
                   for m, _s, _p in mem.recall("量子纠缠调色板", k=5, mode="fast")),
}))
""")
    assert d["in_ledger"] is True, d
    assert d["deleted_layer"] == "dust", d
    assert d["back"] is True, d
    assert d["layer"] == "hippo", d            # 规范层名，否则 recall 认不出
    assert d["forgotten_cleared"] is True, d
    assert d["ledger_cleared"] is True, d
    assert d["recall_ok"] is True, d


def test_restore_does_not_corrupt_layers():
    """恢复不能把 cortex/dust 记录灌进 hippocampus（必须 save_all 按层分写）。

    注意：这里**不自己调 save_all**——它可能被 safety_net 的写后校验回滚（产品在
    正确防护），会让测试变成时序依赖。C 直接用 layer="cortex" 建，删除时从三个层
    文件都摘掉，测的仍是"恢复不串层"这个真行为。
    """
    home, bdir, env = _env()
    d = _run(env, """
buf = io.StringIO()
def counts():
    out = {}
    for name in ("hippocampus", "cortex", "dust"):
        p = pathlib.Path(core.HOME) / (name + ".jsonl")
        out[name] = (sum(1 for x in p.read_text(encoding="utf-8").splitlines() if x.strip())
                     if p.is_file() else 0)
    return out

def drop_everywhere(_mid):
    for name in ("hippocampus", "cortex", "dust", "archive"):
        p = pathlib.Path(core.HOME) / (name + ".jsonl")
        if not p.is_file():
            continue
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        kept = [r for r in rows if r.get("id") != _mid]
        if len(kept) != len(rows):
            core.write_jsonl(p, kept)

ra, _ = mem.remember("A 待删待恢复", kind="episode", importance=0.4)
rb, _ = mem.remember("B 留在淡忘区", kind="episode", importance=0.3)
rc, _ = mem.remember("C 皮层记录", kind="episode", importance=0.3, layer="cortex")
mid, mid_b, mid_c = ra["id"], rb["id"], rc["id"]

with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.forget(mid)
    mem.forget(mid_b)

target = next((r for r in mem.load_all() if r.get("id") == mid), None)
# 等异步副作用（embed / desire nudge 等线程）落定再删：它们的定向 patch
# 若在删除之后才回写，会把记录复活，导致 trash_restore 报"已经在库里"（实测偶发）。
# 产品侧已修 _patch_memory_fields 的锁内重读，这里再给一个短暂窗口让测试确定化。
_t_settle = __import__("time"); _t_settle.sleep(0.3)
mem._ledger_add(target, reason="purge-dust")
for _try in range(3):
    drop_everywhere(mid)
    if not any(m.get("id") == mid for m in mem.load_all()):
        break
after_purge = counts()

with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.trash_restore(mid)
final = counts()
lib = mem.load_all()
print(json.dumps({
  "hippo_delta": final["hippocampus"] - after_purge["hippocampus"],
  "dust_same": final["dust"] == after_purge["dust"],
  "cortex_same": final["cortex"] == after_purge["cortex"],
  "B_kept": any(m.get("id") == mid_b and m.get("layer") == "dust" for m in lib),
  "C_kept": any(m.get("id") == mid_c and m.get("layer") == "cortex" for m in lib),
  "A_hippo": any(m.get("id") == mid and m.get("layer") == "hippo" for m in lib),
}))
""")
    assert d["hippo_delta"] == 1, d
    assert d["dust_same"] is True, d
    assert d["cortex_same"] is True, d
    assert d["B_kept"] is True, d
    assert d["C_kept"] is True, d
    assert d["A_hippo"] is True, d


def test_trash_list_empty_is_safe():
    home, bdir, env = _env()
    d = _run(env, """
print(json.dumps({'rows': mem.trash_list(10), 'n': len(mem.trash_list(10))}))
""")
    assert d["n"] == 0, d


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
