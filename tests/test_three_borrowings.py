# -*- coding: utf-8 -*-
"""P5 #21 三项借鉴：意图层 / 群规 / agentId 隔离（本地不入库）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def _run(code: str) -> dict:
    td = tempfile.mkdtemp(prefix="ls-borrow-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(f"子进程失败: {r.stderr.decode('utf-8',errors='replace')[:300]}")
    return json.loads(r.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])


def test_intent_lifecycle():
    d = _run("""
import brain,json
m,_=brain.remember('准备跑马拉松',kind='intent',source='user')
brain.set_intent_state(m['id'],'active')
before=len(brain.active_intents())
brain.set_intent_state(m['id'],'done')
after=len(brain.active_intents())
print(json.dumps({'before':before,'after':after}))
""")
    assert d["before"] >= 1 and d["after"] == d["before"] - 1, d


def test_group_norm_visible_to_all():
    d = _run("""
import brain,json
brain.remember('本群发言用中文',kind='norm',channel='qq',group_id='G1',source='user')
r1=brain.recall('中文',channel='qq',group_id='G1',user='qq:U2')
r2=brain.recall('中文',channel='qq',group_id='G1',user='qq:U1')
print(json.dumps({'u2':any(m['kind']=='norm' for m,_,_ in r1),'u1':any(m['kind']=='norm' for m,_,_ in r2)}))
""")
    assert d["u2"] and d["u1"], d


def test_personal_exception_isolated():
    d = _run("""
import brain,json
brain.remember('我偏好用英文',kind='preference',channel='qq',group_id='G1',user='qq:U1',source='user')
u1=brain.recall('英文',channel='qq',group_id='G1',user='qq:U1')
u2=brain.recall('英文',channel='qq',group_id='G1',user='qq:U2')
print(json.dumps({'u1':len(u1),'u2':len(u2)}))
""")
    assert d["u1"] >= 1 and d["u2"] == 0, d


def test_agent_id_isolation():
    d = _run("""
import brain,json
brain.remember('香蕉是黄色的',source='user')
brain.remember('阿尔法机器人巡检机房',agent_id='agentA',source='user')
brain.remember('贝塔机器人浇灌绿植',agent_id='agentB',source='user')
a=brain.recall('机器人',agent_id='agentA')
b=brain.recall('机器人',agent_id='agentB')
allr=brain.recall('机器人')
print(json.dumps({'a':[m['text'] for m,_,_ in a],'b':[m['text'] for m,_,_ in b],'all':len(allr)}))
""")
    assert any("阿尔法" in x for x in d["a"]) and not any("贝塔" in x for x in d["a"]), d
    assert any("贝塔" in x for x in d["b"]) and not any("阿尔法" in x for x in d["b"]), d
    assert d["all"] >= 2, d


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
