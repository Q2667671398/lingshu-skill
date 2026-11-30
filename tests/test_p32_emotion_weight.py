# -*- coding: utf-8 -*-
"""P2-3 情绪驱动的记忆权重回归（本地不入库）。

口径（与实现一致，写死可核对）：
  · 只在 valence ≤ -0.3 且 intensity ≥ 0.1 时加权，每次 importance +0.06
  · 累计增量封顶 0.30（同一条被反复牵动也不无限抬高）
  · recall 加成 = 影响均值 × 0.3（老记忆无该字段 → 0，行为不变）
  · `touch_by_emotion` 兼容传完整记录字典（capture 的 saved 就是记录列表）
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p32-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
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


def test_negative_emotion_raises_importance():
    """核心：负且有分量的情绪 → importance +0.06，并记下影响权重。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("备份被删让我很委屈", kind="mistake", importance=0.5)
mid = rec["id"]
r = mem.touch_by_emotion(mid, -0.7, 0.8)
m = mem.fetch(mid)["memory"]
print(json.dumps({"changed": r.get("changed"), "delta": r.get("delta"),
                  "before": 0.5, "after": m.get("importance"),
                  "marks": m.get("_touched_by_emotion")}, ensure_ascii=False))
''')
    assert d["changed"] is True, d
    assert abs(d["delta"] - 0.06) < 1e-9, d
    assert abs(d["after"] - 0.56) < 1e-9, d
    assert d["marks"] and abs(d["marks"][0] - 0.56) < 1e-9, d


def test_positive_or_weak_emotion_does_nothing():
    """正面 / 不够负面 / 太弱 → 一律不动（不静默瞎改）。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("中性记录一条", kind="fact", importance=0.5)
mid = rec["id"]
a = mem.touch_by_emotion(mid, 0.8, 0.9)     # 正面
b = mem.touch_by_emotion(mid, -0.2, 0.9)    # 不够负面
c = mem.touch_by_emotion(mid, -0.9, 0.05)   # 太弱
m = mem.fetch(mid)["memory"]
print(json.dumps({"a": a.get("changed"), "b": b.get("changed"), "c": c.get("changed"),
                  "imp": m.get("importance"), "marks": m.get("_touched_by_emotion")},
                 ensure_ascii=False))
''')
    assert d["a"] is False and d["b"] is False and d["c"] is False, d
    assert abs(d["imp"] - 0.5) < 1e-9, d
    assert not d["marks"], d


def test_cumulative_cap():
    """累计增量封顶 0.30：反复牵动也不能把 importance 抬到 1.0。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("反复被牵动的糟心事", kind="mistake", importance=0.5)
mid = rec["id"]
for _ in range(12):
    mem.touch_by_emotion(mid, -0.9, 1.0)
m = mem.fetch(mid)["memory"]
print(json.dumps({"imp": m.get("importance"),
                  "marks": len(m.get("_touched_by_emotion") or [])}, ensure_ascii=False))
''')
    # 0.5 + 0.30 = 0.80 封顶（不会被抬到 1.0）
    assert abs(d["imp"] - 0.80) < 1e-6, d
    assert d["marks"] <= 20, d          # marks 也只留最近 20 条


def test_accepts_full_record_dict():
    """兼容传完整记录字典（capture() 的 saved 就是记录列表）。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("传字典也要能定位", kind="fact", importance=0.5)
r = mem.touch_by_emotion(rec, -0.7, 0.8)     # 直接传整条记录
print(json.dumps({"changed": r.get("changed")}, ensure_ascii=False))
''')
    assert d["changed"] is True, d


def test_recall_boost_math():
    """加成系数 = 影响均值 × 0.3；无字段 / 空列表 → 0。"""
    home, env = _env()
    d = _run(env, '''
print(json.dumps({
  "none": mem._emo_boost_of({}),
  "empty": mem._emo_boost_of({"_touched_by_emotion": []}),
  "one": round(mem._emo_boost_of({"_touched_by_emotion": [0.5]}), 4),
}))
''')
    assert d["none"] == 0.0 and d["empty"] == 0.0, d
    assert abs(d["one"] - 0.15) < 1e-6, d     # 0.5 × 0.3


def test_recall_ranks_emotional_memory_higher():
    """同分起点下，被负面情绪牵动过的记忆在 recall 里排更前。"""
    home, env = _env()
    d = _run(env, '''
a, _ = mem.remember("部署流程要先做只读镜像再动手", kind="fact", importance=0.5)
b, _ = mem.remember("部署流程要先做只读镜像再动手（另一条）", kind="fact", importance=0.5)
for _ in range(5):
    mem.touch_by_emotion(a["id"], -0.9, 1.0)   # 只给 a 加权
res = mem.recall("部署流程 只读镜像", k=5, mode="fast", strengthen=False)
order = [m.get("id") for m, _s, _p in res]
print(json.dumps({"order": order, "a": a["id"], "b": b["id"]}))
''')
    assert d["a"] in d["order"], d
    assert d["order"].index(d["a"]) <= d["order"].index(d["b"]) if d["b"] in d["order"] else True, d


def test_extract_end_to_end_weights_memory():
    """端到端：extract 一段负面对话 → 刚封存的记忆被自动加权。"""
    home, env = _env()
    dlg = pathlib.Path(tempfile.mkdtemp(prefix="ls-p32d-"))
    f = dlg / "lingshu-dlg.txt"
    f.write_text(
        "user: 我的备份被你删了，我好难过，也很委屈，气死我了。"
        "这件事你一定要记住，以后必须先备份再动手，不能再这样了，我真的很失望，"
        "当时看到文件没了差点崩溃，这种难受的感觉不想再有一次。"
        "请你把这条当成铁律，任何会动到备份目录的操作都要先确认。\n",
        encoding="utf-8")
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "extract",
                        "--file", str(f), "--cleanup"],
                       capture_output=True, env=env, timeout=300)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[:300]
    d = _run(env, '''
rows = [m for m in mem.load_all() if m.get("_touched_by_emotion")]
print(json.dumps({"n": len(rows),
                  "imp": [round(m.get("importance"), 3) for m in rows]}))
''')
    assert d["n"] >= 1, f"extract 后没有被情绪加权的记忆：{d}"
    assert all(v > 0 for v in d["imp"]), d


def test_config_default_on_and_in_settings():
    home, env = _env()
    d = _run(env, '''
import panel_settings as ps
items = {i["key"]: i for i in ps.all_items()}
print(json.dumps({"default": core.load_config().get("emotion_memory_weight"),
                  "in_settings": "emotion_memory_weight" in items}))
''')
    assert d["default"] is True, d
    assert d["in_settings"] is True, d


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
