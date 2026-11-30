# -*- coding: utf-8 -*-
"""P9 #58 注入噪音过滤（本地不入库）。

- _is_noise_text 判据
- capture 跳过噪音段、真实内容不丢
- auto_dream 拼接前滤噪音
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

NOISE = 'user：<system-reminder> The following information describes your current session. </system-reminder>'
REAL = '用户说：项目下周三上线，记得提前准备发布脚本和回滚方案'


def _run(code: str) -> dict:
    td = tempfile.mkdtemp(prefix="ls-noise-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
    return json.loads(r.stdout.decode("utf-8-sig", errors="replace").strip().splitlines()[-1])


def test_noise_detector():
    d = _run("""
import brain, json
cases = [
  ('user：<system-reminder> The following information describes your current session.', True),
  ('Current Coding Agent Web GUI URL: "http://127.0.0.1:2097". </system-reminder>', True),
  ('Approval prompts are disabled in this session: actions that require approval are rejected automatically', True),
  ('用户说：项目下周三上线，记得提前准备发布脚本', False),
]
print(json.dumps([brain._is_noise_text(t) == w for t, w in cases]))
""")
    assert all(d), d


def test_capture_skips_noise_keeps_real():
    d = _run("""
import brain, json
cap = brain.capture(""" + repr(NOISE + "\n\n" + REAL) + """)
texts = [m.get("text", "") for m in brain.load_all()]
joined = " ".join(texts)
print(json.dumps({
  "saved": len(cap.get("saved", [])),
  "has_real": "下周三上线" in joined,
  "has_noise": "system-reminder" in joined,
}))
""")
    assert d["has_real"] is True, d
    assert d["has_noise"] is False, d


def test_capture_keeps_mixed_segment():
    """样板+真实内容混合的段应保留（宁多存不漏存）。"""
    mixed = ('<system-reminder>x</system-reminder> 用户要求把 read_pressure '
             '优先用 tokenMeter，这样降档才响应实时水位')
    d = _run(
        "import brain, json\n"
        f"cap = brain.capture({mixed!r})\n"
        "joined = ' '.join(m.get('text','') for m in brain.load_all())\n"
        "print(json.dumps({'has_real': 'tokenMeter' in joined}))\n"
    )
    assert d["has_real"] is True, d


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
