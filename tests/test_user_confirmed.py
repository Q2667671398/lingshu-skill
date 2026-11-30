# -*- coding: utf-8 -*-
"""P5 #20 方案 A：source=user 直接 confirmed（本地不入库）。

用子进程 + 隔离 HOME 跑，避免模块 reload 的命名空间桥接问题。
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
    td = tempfile.mkdtemp(prefix="ls-arch-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = (
        "import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
        + "import brain\n"  # brain 做命名空间桥接
        + code
    )
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    out = r.stdout.decode("utf-8-sig", errors="replace").strip()
    if r.returncode != 0:
        raise AssertionError(f"子进程失败: {r.stderr.decode('utf-8',errors='replace')[:300]}")
    return json.loads(out)


def test_make_record_source_semantics():
    d = _run("""
import brain
u=brain.make_record('这是用户亲口说的事实',kind='fact',source='user')
a=brain.make_record('这是AI提炼的内容',kind='fact',source='ai')
print(__import__('json').dumps({'user_review':u.get('review'),'user_src':u.get('review_source'),'ai_review':a.get('review')}))
""")
    assert d["user_review"] == "confirmed", d
    assert d["user_src"] == "user-statement", d
    assert d["ai_review"] is None, d


def test_remember_source_semantics():
    d = _run("""
import brain
m1,_=brain.remember('用户说的',source='user')
m2,_=brain.remember('AI 记的高重要性事',source='ai',importance=0.9)
print(__import__('json').dumps({'u':m1.get('review'),'a':m2.get('review')}))
""")
    assert d["u"] == "confirmed", d
    assert d["a"] == "pending", d  # 高 importance + ai → 仍待审


def test_source_user_reaches_knowledge():
    d = _run("""
import brain,growth
# 用不带时间词的纯事实陈述，确保 _classify_pending 判为 fact
m,_=brain.remember('我的手机号码是一二三',kind='fact',source='user',importance=0.6)
r=brain.auto_archive()
ks=growth.load_knowledge()
hit=any('一二三' in str(k) for k in ks)
print(__import__('json').dumps({'review':m.get('review'),'knowledge':r['moved']['knowledge'],'in_kb':hit}))
""")
    assert d["review"] == "confirmed", d
    assert d["knowledge"] >= 1 and d["in_kb"], d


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
