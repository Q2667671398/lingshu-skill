# -*- coding: utf-8 -*-
"""P5 #21 verbatim 逐字召回（本地不入库）。

用子进程 + 隔离 HOME：新记忆走 path、老记忆走 text-match、非 verbatim 拒绝。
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


def _run(code: str) -> dict:
    td = tempfile.mkdtemp(prefix="ls-vb-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = (
        "import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
        + "import brain\n" + code
    )
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(f"子进程失败: {r.stderr.decode('utf-8',errors='replace')[:300]}")
    return json.loads(r.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])


def test_new_memory_via_path():
    d = _run("""
import brain,json
cap=brain.capture('用户亲口说：项目下周五发布新版本')
mid=cap['saved'][0]['id']
assert cap['saved'][0].get('verbatim_path')
r=brain.verbatim_source(mid)
print(json.dumps({'via':r.get('via'),'has_text':'下周五发布' in r.get('text','')}))
""")
    assert d["via"] == "path", d
    assert d["has_text"], d


def test_legacy_memory_via_text_match():
    d = _run("""
import brain,json
cap=brain.capture('这是一条老测试的原文，用来验证兜底匹配')
mid=cap['saved'][0]['id']
# 模拟老记忆：抹掉 path 字段后重新落盘
rows=brain.load_all()
for m in rows:
    if m['id']==mid: m.pop('verbatim_path',None)
brain.save_all(rows)
r=brain.verbatim_source(mid)
print(json.dumps({'via':r.get('via'),'has_text':'老测试的原文' in r.get('text','')}))
""")
    assert d["via"] == "text-match", d
    assert d["has_text"], d


def test_non_verbatim_rejected():
    d = _run("""
import brain,json
m,_=brain.remember('普通记忆不是封存的',source='user')
r=brain.verbatim_source(m['id'])
print(json.dumps({'ok':r.get('ok'),'reason':r.get('reason','')}))
""")
    assert d["ok"] is False and "verbatim" in d["reason"], d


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
