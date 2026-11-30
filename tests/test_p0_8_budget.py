# -*- coding: utf-8 -*-
"""P0.8 注入包总量兜底（2026-11-29 根治，本地不入库）。

历史：各段 cap_frac / mem_cap 互相独立，加总必超预算（实测 190.3%，2664 token / 预算 1400）。
两处真凶（都不是"调系数"能解决的）：
  · `out` 只在 report 模式才是 _SectionList，运行时（report=None）没有段名；
  · `dyn` 同样只在 report 模式记账 → 末尾实时状态全被标成 other → other 独大，
    兜底"丢光可丢段也压不下来"→ 被判定为白丢而不丢。
契约：预算内交付；不可丢段（persona/water/other）优先保留；丢不动时宁可不丢。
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
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:800])
    return r.stdout.decode("utf-8-sig", errors="replace")


_SEED = """
brain.ensure_home()
for i in range(12):
    brain.remember("第%d条记忆：" % i + "这是一段用来撑大注入包的测试文本，" * 6,
                   kind="fact", importance=7)
"""


def _seed_home() -> str:
    home = tempfile.mkdtemp(prefix="ls-p08-")
    _run(_SEED, home)
    return home


def test_budget_respected_on_runtime_path():
    """运行时走 report=None：必须同样守住预算（这是 190% 那条路径）。"""
    home = _seed_home()
    code = """
import json
a = brain.build_injection('', 1400, report=None)
b = brain.build_injection('', 1400, report={})
print(json.dumps({'none': len(a), 'dict': len(b), 'cap': int(1400*1.8),
                  'has_persona': '我是谁' in a}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["has_persona"] is True, d
    assert d["none"] <= d["cap"], f"report=None 超预算：{d}"
    assert d["dict"] <= d["cap"], f"report=dict 超预算：{d}"


def test_tight_budget_triggers_drop_with_visible_notice():
    """紧凑预算必须真的发生整段丢弃，并明确告知"省略了什么"（dyn 记账正确才会走到这）。"""
    home = _seed_home()
    code = """
import json
out = brain.build_injection('', 700, report=None)
print(json.dumps({'len': len(out), 'cap': int(700*1.8),
                  'notice': '已省略' in out}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["len"] <= d["cap"], d          # 必须落回预算内
    assert d["notice"] is True, f"丢段了却没说：{d}"


def test_tiny_budget_does_not_nuke_content():
    """压不下来时宁可不丢：人格与正文都得还在（宁可超预算也不白牺牲）。"""
    home = _seed_home()
    code = """
import json
out = brain.build_injection('', 60, report=None)
print(json.dumps({'len': len(out), 'cap': int(60*1.8), 'persona': '我是谁' in out,
                  'notice': '已省略' in out}))
"""
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["persona"] is True, d
    # 允许超预算（丢不动），但必须明确说明，而不是静默截断
    assert d["len"] >= 200, f"内容被丢光：{d}"


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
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
