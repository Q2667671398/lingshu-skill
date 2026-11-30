# -*- coding: utf-8 -*-
"""APP 上下文自动折叠（v5.34，本地不入库）。

契约：
  · 水位低于阈值 → 不动（skipped=water_low）；
  · 没有可折轮 → 不动（no_eligible_turns）；
  · dry_run 不写账本；
  · 只写账本（context-folds.json），不改任何决策消息——真正生效靠插件 contextFold。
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
              + "import app_context\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=120)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:600])
    return r.stdout.decode("utf-8-sig", errors="replace")


def _fake(monkey: str, home: str) -> dict:
    """构造一个"水位/计划"受控的 analyze，验证 autofold 的三条分支。"""
    code = f"""
import json, pathlib
_plan = {monkey}
app_context.find_session = lambda *a, **k: pathlib.Path('x.jsonl.zstd')
app_context.analyze = lambda p: {{
    'pressure': {{'pct': _plan['pct']}},
    'plan': _plan.get('turns') or [],
}}
app_context.load_folds = lambda: {{'version': 1, 'folds': []}}
_calls = []
app_context.create_fold = lambda turn, path, **kw: (_calls.append(turn) or
    {{'id': 'f_test', 'turn': turn, 'chars_before': 100, 'chars_after': 10}})
r = app_context.autofold(min_pct=_plan['min_pct'], max_turns=2,
                         dry_run=_plan.get('dry', False))
r['_called'] = _calls
r.pop('created', None)
print(json.dumps(r, ensure_ascii=False))
"""
    return json.loads(_run(code, home).strip().splitlines()[-1])


def test_water_low_skips():
    home = tempfile.mkdtemp(prefix="ls-af-")
    d = _fake("{'pct': 30.0, 'min_pct': 60.0, 'turns': [{'turn': 2}, {'turn': 3}]}", home)
    assert d["skipped"] == "water_low", d
    assert d["_called"] == [], d


def test_no_turns_skips():
    home = tempfile.mkdtemp(prefix="ls-af-")
    d = _fake("{'pct': 80.0, 'min_pct': 60.0, 'turns': []}", home)
    assert d["skipped"] == "no_eligible_turns", d
    assert d["_called"] == [], d


def test_folds_up_to_max_turns():
    home = tempfile.mkdtemp(prefix="ls-af-")
    d = _fake("{'pct': 80.0, 'min_pct': 60.0, 'turns': [{'turn': 2}, {'turn': 3}, {'turn': 4}]}", home)
    assert d["ok"] is True and "skipped" not in d, d
    assert d["_called"] == [2, 3], d      # max_turns=2


def test_dry_run_does_not_write():
    home = tempfile.mkdtemp(prefix="ls-af-")
    d = _fake("{'pct': 80.0, 'min_pct': 60.0, 'turns': [{'turn': 2}], 'dry': True}", home)
    assert d["dry_run"] is True, d
    assert d["_called"] == [], d          # 干跑不落账本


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