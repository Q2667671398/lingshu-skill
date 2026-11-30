# -*- coding: utf-8 -*-
"""做梦 pending 与 relink 加锁的回归（本地不入库）。

钉住两条已修的真 bug：
  ① `dream.py`：沿用旧任务时**不许覆盖 pending.json**；写盘时 `task_id` 必须与
     `report["task_id"]` 一致（原先 task_id 被改写后 new_pending 没同步 →
     `dream --auto` 必然报"任务对不上"，稳定死循环）。
  ② `cli.cmd_relink`：整库 `save_all` 必须持写锁（原先 61 行里 0 处 `_locked`，
     注释却写着"整体一把写锁"）。

做梦那段用 monkeypatch 替换 `cluster_memories`：正常跑很难凑出 promoted 集合，
patch 掉才能精确地只测 pending 的写盘逻辑。假簇的形状必须与真实返回一致
（见 `cluster_memories` L226-233：{ids, texts:[{id,kind,text,importance,age_days}], tags, entities}）。
"""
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p39-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\nimport memory as mem\nimport dream\n" + code.strip("\n") + "\n")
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


STUB = '''
def _fake_cluster(records, max_clusters=6, include_ids=None):
    if not records:
        return []
    g = records[:2]
    return [{
        "ids": [m["id"] for m in g],
        "texts": [{"id": m["id"], "kind": m.get("kind", "fact"),
                   "text": m.get("text", ""),
                   "importance": m.get("importance", 0.5), "age_days": 0.0} for m in g],
        "tags": ["部署"], "entities": ["部署流程"],
    }]
dream.cluster_memories = _fake_cluster
'''


def test_dream_keeps_old_pending():
    """①-A 新鲜的旧 pending → 不覆盖、不顶掉旧簇、task_id 与盘一致。"""
    home, env = _env()
    d = _run(env, STUB + '''
pend = core.HOME / "dreams" / "pending.json"
pend.parent.mkdir(parents=True, exist_ok=True)
core.atomic_json(pend, {"task_id": "OLD_TASK_ID", "created": int(time.time()) - 60,
                        "clusters": [["旧簇一", "旧簇二"]], "trigger": "manual"})
before = json.loads(pend.read_text(encoding="utf-8"))
for i in range(4):
    mem.remember(f"碎片 {i}：部署流程细节", kind="episode", importance=0.5)
rep = dream.dream(trigger="manual", dry_run=False)
after = json.loads(pend.read_text(encoding="utf-8"))
print(json.dumps({
    "kept": rep.get("pending_kept"),
    "disk_id": after.get("task_id"),
    "clusters_intact": after.get("clusters") == before.get("clusters"),
    "id_consistent": rep.get("task_id") == after.get("task_id"),
}))
''')
    assert d["kept"] is True, f"应标记 pending_kept：{d}"
    assert d["disk_id"] == "OLD_TASK_ID", f"旧任务被覆盖了：{d}"
    assert d["clusters_intact"] is True, f"旧簇被新簇顶掉了：{d}"
    assert d["id_consistent"] is True, f"report 与盘上 task_id 不一致：{d}"


def test_dream_archives_orphan_and_writes_new():
    """①-B 超时的旧 pending → 归档 + 写新任务 + id 一致。"""
    home, env = _env()
    d = _run(env, STUB + '''
pend = core.HOME / "dreams" / "pending.json"
pend.parent.mkdir(parents=True, exist_ok=True)
core.atomic_json(pend, {"task_id": "STALE_TASK_ID",
                        "created": int(time.time()) - 999 * 3600,
                        "clusters": [["过期簇"]], "trigger": "manual"})
for i in range(4):
    mem.remember(f"碎片 {i}：部署流程细节", kind="episode", importance=0.5)
rep = dream.dream(trigger="manual", dry_run=False)
after = json.loads(pend.read_text(encoding="utf-8"))
print(json.dumps({
    "orphaned": rep.get("orphaned_task_id"),
    "disk_id_is_new": after.get("task_id") != "STALE_TASK_ID",
    "id_consistent": rep.get("task_id") == after.get("task_id"),
    "archive_file": (core.HOME / "dreams" / "orphaned_STALE_TASK_ID.json").is_file(),
}))
''')
    assert d["orphaned"] == "STALE_TASK_ID", d
    assert d["disk_id_is_new"] is True, f"仍是旧任务：{d}"
    assert d["id_consistent"] is True, f"report 与盘上不一致：{d}"
    assert d["archive_file"] is True, f"孤儿没归档：{d}"


def test_relink_holds_lock():
    """② 另一线程持锁时 relink 必须等——证明它真的在锁内跑。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p39-lock-"))
    os.environ["BRAIN_MEMORY_HOME"] = str(home)
    import brain  # noqa: F401
    import cli
    import core

    core.ensure_home()
    target = core.HOME / "hippocampus.jsonl"
    import threading
    import time
    hold = 1.2

    def holder():
        with core._locked(target):
            time.sleep(hold)

    th = threading.Thread(target=holder)
    th.start()
    time.sleep(0.15)
    t0 = time.time()
    cli.cmd_relink(min_score=1.0, max_links=3)
    waited = time.time() - t0
    th.join()
    assert waited >= hold * 0.8, \
        f"relink 没等锁（等了 {waited:.2f}s，应 >= {hold*0.8:.2f}s）——锁没生效"


def test_relink_source_has_lock():
    """②补 源码层面确认：cmd_relink 里有 _locked，遍历在 _relink_locked 里。"""
    src = (ROOT / "scripts" / "cli.py").read_text(encoding="utf-8")
    i = src.find("def cmd_relink")
    j = src.find("def _relink_locked")
    assert i > 0 and j > i, "没找到拆分后的两个函数"
    body = src[i:j]
    assert "_locked" in body, "cmd_relink 里没有 _locked"
    assert "_relink_locked(" in body, "cmd_relink 没有委托给 _relink_locked"
    tail = src[j:j + 3000]
    assert "save_all(" in tail, "_relink_locked 里应该有 save_all"


def test_dream_snapshot_covers_all_layers():
    """③ 梦的回滚点必须覆盖 save_all 真正写的三层。

    修复前 core_files 只有 hippocampus.jsonl —— dream 会 promote 到 cortex、
    淡忘到 dust，restore 后 cortex/dust 保持新状态、hippocampus 回到旧状态，
    同一条记忆同时出现在两处，而报告却说"可用 restore 还原"。
    """
    home, env = _env()
    d = _run(env, '''
import zipfile, pathlib, json
snap = dream._dream_snapshot()
p = pathlib.Path(snap)
names = sorted(zipfile.ZipFile(p).namelist()) if p.is_file() else []
import inspect
src = inspect.getsource(mem.save_all)
written = [n for n in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl") if n in src]
print(json.dumps({"names": names, "save_all_writes": written,
                  "exists": p.is_file()}))
''')
    assert d["exists"] is True, f"没生成快照：{d}"
    for need in d["save_all_writes"]:
        assert need in d["names"], f"save_all 写了 {need}，但快照没含它：{d['names']}"
    assert "cortex.jsonl" in d["names"], f"快照缺 cortex：{d['names']}"
    assert "dust.jsonl" in d["names"], f"快照缺 dust：{d['names']}"


def test_dream_snapshot_prunes_to_pruned_dir():
    """③补 超量快照移入 .pruned/，不物理删除（项目规矩：只移不删）。"""
    home, env = _env()
    d = _run(env, '''
import pathlib
snap_dir = core.HOME / "dream-snapshots"
snap_dir.mkdir(parents=True, exist_ok=True)
# 造 12 份假快照，逼出保留逻辑
for i in range(12):
    (snap_dir / f"dream-snap_2026010{i//10}_00000{i%10}.zip").write_bytes(b"x")
dream._dream_snapshot()
kept = len(list(snap_dir.glob("dream-snap_*.zip")))
pruned = len(list((snap_dir / ".pruned").glob("*.zip"))) if (snap_dir / ".pruned").is_dir() else 0
print(json.dumps({"kept": kept, "pruned": pruned}))
''')
    assert d["kept"] <= 10, f"保留超过 10 份：{d}"
    assert d["pruned"] > 0, f"没有移入 .pruned/（可能在物理删除）：{d}"


if __name__ == "__main__":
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
