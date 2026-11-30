# -*- coding: utf-8 -*-
"""shape-audit 回归：签名映射、三条不变量、只读性（本地不入库）。"""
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
    home = tempfile.mkdtemp(prefix="ls-sa-h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\nimport shape_audit as sa\n"
              + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:700])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("无 JSON：" + r.stdout.decode("utf-8", "replace")[-300:])
    return json.loads(lines[-1])


def test_signature_bit_mapping():
    """六位按"初最低位"映射，全 1 应得 63，全 0 应得 0。"""
    home, env = _env()
    d = _run(env, """
allone = {"source": "user", "review": "confirmed", "layer": "hippo",
          "kind": "fact", "confidence": 0.9}
allzero = {"source": "ai", "review": "pending", "layer": "dust",
           "kind": "episode", "confidence": 0.2, "review_by": 1}
print(json.dumps({"one": sa.signature(allone), "zero": sa.signature(allzero)}))
""")
    assert d["one"] == 63, d
    assert d["zero"] == 0, d


def test_three_invariants():
    """三条不变量各自能被触发（且互不干扰地归桶）。"""
    home, env = _env()
    d = _run(env, """
cases = {
  "hallucination": {"source": "ai", "review": "confirmed", "layer": "hippo",
                    "kind": "fact", "confidence": 0.3},
  "sunk": {"source": "user", "review": "confirmed", "layer": "dust",
           "kind": "fact", "confidence": 0.9},
  "stale": {"source": "user", "review": "confirmed", "layer": "cortex",
            "kind": "fact", "confidence": 0.9, "review_by": 1},
  "clean": {"source": "user", "review": "confirmed", "layer": "hippo",
            "kind": "fact", "confidence": 0.9},
}
out = {}
for name, rec in cases.items():
    a = sa.analyse(rec)
    out[name] = {"issues": a["issues"], "clean": a["clean"]}
print(json.dumps(out, ensure_ascii=False))
""")
    assert any("幻觉" in i for i in d["hallucination"]["issues"]), d
    assert any("沉" in i or "淡忘" in i for i in d["sunk"]["issues"]), d
    assert any("过期" in i for i in d["stale"]["issues"]), d
    assert d["clean"]["clean"] is True, d


def test_audit_is_readonly():
    """跑审计前后，库里数据文件哈希必须完全不变。"""
    home, env = _env()
    d = _run(env, """
import contextlib, io, hashlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("审计只读性验证", kind="fact", importance=0.7)
def hashes():
    out = {}
    for n in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl", "persona.json"):
        p = pathlib.Path(core.HOME) / n
        if p.is_file():
            out[n] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out
before = hashes()
rep = sa.audit(limit=100)
after = hashes()
print(json.dumps({"same": before == after, "total": rep.get("total"),
                  "changed": [k for k in before if before.get(k) != after.get(k)]}))
""")
    assert d["same"] is True, d
    assert d["changed"] == [], d
    assert d["total"] >= 1, d


def test_audit_reports_cells():
    home, env = _env()
    d = _run(env, """
print(json.dumps(sa.audit(limit=100)))
""")
    assert "cells" in d and isinstance(d["cells"], dict), d
    assert d["distinct_cells"] == len(d["cells"]), d
    assert d.get("note"), "报告应注明字面谓词无区分度这一实测结论"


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
