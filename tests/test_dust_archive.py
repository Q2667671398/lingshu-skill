# -*- coding: utf-8 -*-
"""淡忘区超量自动归档（v5.34，本地不入库）。

契约：
  · 只动 `layer=dust` 且**非** verbatim/pinned/identity/pending 的记录；
  · 只挪「超出 keep 的最旧那部分」，重要度低的先走；
  · 绝不删除：走 _append_archive + save_all（restore 可回热）；
  · keep 之内、或池子空了 → count 0，不改盘。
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


def _run(code: str, home: str) -> str:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import memory\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=180)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:800])
    return r.stdout.decode("utf-8-sig", errors="replace")


_RECORDS = """
recs = [
    {"id": "d1", "layer": "dust", "text": "旧的低重要", "importance": 0.2, "created": 1000},
    {"id": "d2", "layer": "dust", "text": "旧的中重要", "importance": 0.5, "created": 900},
    {"id": "d3", "layer": "dust", "text": "新的", "importance": 0.4, "created": 5000},
    {"id": "d4", "layer": "dust", "text": "封存原文", "verbatim": True, "created": 1},
    {"id": "d5", "layer": "dust", "text": "被钉住", "pinned": True, "created": 2},
    {"id": "h1", "layer": "hippo", "text": "活跃层", "importance": 0.9, "created": 3},
]
"""


def test_archives_oldest_non_protected_only():
    home = tempfile.mkdtemp(prefix="ls-dust-")
    code = _RECORDS + """
import json
saved = []
mem_archive = []
memory.load_all = lambda: list(recs)
memory.save_all = lambda rows: saved.append([m["id"] for m in rows])
memory._append_archive = lambda rows: mem_archive.append([m["id"] for m in rows])
r = memory.dust_archive(keep=1, dry_run=False)
print(json.dumps({"count": r["count"], "archived": [x["id"] for x in r["archived"]],
                  "saved": saved, "to_archive": mem_archive,
                  "kept": r["kept"], "keep": r["keep"]}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    # dust 共 5 条，keep=1 → 需要挪 4 条；但 d4/d5 受保护，可选池只有 d1/d2/d3
    assert d["count"] == 3, d
    assert set(d["archived"]) == {"d1", "d2", "d3"}, d
    # 先写归档层、再从热层摘：热层里 d1-d3 消失，d4/d5/h1 保留
    assert d["saved"] == [["d4", "d5", "h1"]], d
    # 顺序按「重要度低→高」（0.2 d1 → 0.4 d3 → 0.5 d2），所以比集合
    assert set(d["to_archive"][0]) == {"d1", "d2", "d3"}, d


def test_noop_when_within_keep():
    home = tempfile.mkdtemp(prefix="ls-dust-")
    code = _RECORDS + """
import json
memory.load_all = lambda: list(recs)
memory.save_all = lambda rows: (_ for _ in ()).throw(AssertionError("不该写盘"))
r = memory.dust_archive(keep=99, dry_run=False)
print(json.dumps({"count": r["count"], "kept": r["kept"]}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["count"] == 0, d


def test_dry_run_does_not_write():
    home = tempfile.mkdtemp(prefix="ls-dust-")
    code = _RECORDS + """
import json
memory.load_all = lambda: list(recs)
memory.save_all = lambda rows: (_ for _ in ()).throw(AssertionError("干跑不该写盘"))
memory._append_archive = lambda rows: (_ for _ in ()).throw(AssertionError("干跑不该写归档"))
r = memory.dust_archive(keep=1, dry_run=True)
print(json.dumps({"count": r["count"], "dry": r["dry_run"]}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["count"] == 3 and d["dry"] is True, d


def test_all_protected_returns_zero():
    home = tempfile.mkdtemp(prefix="ls-dust-")
    code = """
import json
recs = [{"id": "v%d" % i, "layer": "dust", "text": "封存", "verbatim": True} for i in range(5)]
memory.load_all = lambda: list(recs)
memory.save_all = lambda rows: (_ for _ in ()).throw(AssertionError("不该写盘"))
r = memory.dust_archive(keep=1, dry_run=False)
print(json.dumps({"count": r["count"]}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["count"] == 0, d


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _f = getattr(_s, "reconfigure", None)
        if callable(_f):
            try:
                _f(encoding="utf-8", errors="replace")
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