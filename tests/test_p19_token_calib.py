# -*- coding: utf-8 -*-
"""盈不足标定回归：拟合数学、合理性闸、与 JS 侧常量一致（本地不入库）。"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-tc-h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return pathlib.Path(home), env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\nimport token_calib as tc\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=180)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:600])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_fit_recovers_known_params():
    """构造 tokens = chars/2 + 18000 的样本，拟合应还原 ratio=2、overhead=18000。"""
    home, env = _env()
    d = _run(env, """
samples = [{"chars": 10000, "tokens": 23000, "at": 0},
           {"chars": 40000, "tokens": 38000, "at": 0}]
print(json.dumps(tc.fit(samples)))
""")
    assert d, "应有拟合结果"
    assert abs(d["charsPerToken"] - 2.0) < 0.05, d
    assert abs(d["systemOverheadTokens"] - 18000) <= 60, d


def test_needs_two_samples():
    home, env = _env()
    d = _run(env, """
print(json.dumps({"one": tc.fit([{"chars": 10000, "tokens": 23000}])}))
""")
    assert d["one"] is None, d


def test_needs_span():
    """字符跨度太小 → 解不稳定，拒绝拟合。"""
    home, env = _env()
    d = _run(env, """
samples = [{"chars": 10000, "tokens": 23000}, {"chars": 10500, "tokens": 23500}]
print(json.dumps({"fit": tc.fit(samples), "span_min": tc.MIN_SPAN}))
""")
    assert d["fit"] is None, d
    assert d["span_min"] == 2000, d


def test_rejects_implausible():
    """斜率荒谬（ratio 超出 0.5~5）必须被拒。"""
    home, env = _env()
    d = _run(env, """
# 20000 字符只多 100 token → ratio 200，离谱
samples = [{"chars": 10000, "tokens": 23000}, {"chars": 30000, "tokens": 23100}]
print(json.dumps({"fit": tc.fit(samples)}))
""")
    assert d["fit"] is None, d


def test_samples_roundtrip_and_render():
    home, env = _env()
    d = _run(env, """
sp, fp = tc._paths()
sp.write_text('\\n'.join([
  '{"chars": 10000, "tokens": 23000, "at": 1}',
  '{"chars": 40000, "tokens": 38000, "at": 2}',
  'not-json-should-be-skipped',
]) + '\\n', encoding="utf-8")
rep = tc.refit(write=False)
txt = tc.render(rep)
print(json.dumps({"n": rep["samples"], "fit": rep["fit"],
                  "has_default_line": "charsPerToken=2" in txt}))
""")
    assert d["n"] == 2, d
    assert d["fit"]["charsPerToken"] > 0, d
    assert d["has_default_line"] is True, d


def test_js_constants_match_python():
    """JS 侧与 Python 侧的常量必须一致，否则两边拟合会悄悄分叉。"""
    js = (ROOT / "cordis-plugin" / "lingshu-cron" / "plugin.js").read_text(encoding="utf-8")
    m1 = re.search(r"CALIB_MIN_SPAN\s*=\s*(\d+)", js)
    m2 = re.search(r"CALIB_SAMPLES\s*=\s*(\d+)", js)
    assert m1 and m2, "JS 里没找到标定常量"
    py = (ROOT / "scripts" / "token_calib.py").read_text(encoding="utf-8")
    py_span = int(re.search(r"MIN_SPAN\s*=\s*(\d+)", py).group(1))
    py_max = int(re.search(r"MAX_SAMPLES\s*=\s*(\d+)", py).group(1))
    assert int(m1.group(1)) == py_span, (m1.group(1), py_span)
    assert int(m2.group(1)) == py_max, (m2.group(1), py_max)


def test_cli_smoke():
    home, env = _env()
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "token-calib"],
                       capture_output=True, env=env, timeout=120)
    out = (r.stdout or b"").decode("utf-8", "replace")
    assert r.returncode == 0, out[-300:]
    assert "样本不足" in out or "样本" in out, out[-300:]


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
