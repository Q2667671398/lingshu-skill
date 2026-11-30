# -*- coding: utf-8 -*-
"""面板设置页后端：白名单 + 校验 + 点号路径落盘（本地不入库）。"""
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
    td = tempfile.mkdtemp(prefix="ls-cfgset-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, panel_settings as ps\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=90)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:500])
    out = r.stdout.decode("utf-8-sig", errors="replace").strip()
    return {} if not out else json.loads(out.splitlines()[-1])


def test_schema_shape():
    d = _run("""
import json
items = ps.all_items()
print(json.dumps({
  'n': len(items),
  'groups': sorted({i['group'] for i in items}),
  'all_have_label': all(i.get('label') and i.get('kind') for i in items),
  'keys': [i['key'] for i in items][:3],
}))
""")
    assert d["n"] >= 15, d
    assert len(d["groups"]) >= 4, d
    assert d["all_have_label"] is True, d


def test_whitelist_rejects_unknown():
    d = _run("""
import json
try:
    ps.set_value('some_random_key', '1')
    print(json.dumps({'rejected': False}))
except KeyError:
    print(json.dumps({'rejected': True}))
""")
    assert d["rejected"] is True, d


def test_validation_rules():
    d = _run("""
import json
bad = [('budget_tokens','abc'), ('review_threshold', 5), ('inject_mode','weird'),
       ('panel_port', 1), ('embed.timeout_sec', 999)]
res = []
for k, v in bad:
    try:
        ps.set_value(k, v); res.append(False)
    except (ValueError, KeyError):
        res.append(True)
print(json.dumps({'all_rejected': all(res), 'detail': res}))
""")
    assert d["all_rejected"] is True, d


def test_writes_flat_and_nested():
    d = _run("""
import json, pathlib
ps.set_value('budget_tokens', '1500')
ps.set_value('embed.timeout_sec', 25)
ps.set_value('emotion_auto_extract', False)
cfg = json.loads((core.HOME / 'config.json').read_text(encoding='utf-8'))
print(json.dumps({
  'budget': cfg.get('budget_tokens'),
  'embed_to': (cfg.get('embed') or {}).get('timeout_sec'),
  'flat_dotted_leak': 'embed.timeout_sec' in cfg,
  'emo': cfg.get('emotion_auto_extract'),
}))
""")
    assert d["budget"] == 1500, d
    assert d["embed_to"] == 25, d
    assert d["flat_dotted_leak"] is False, d     # 不能写成字面键
    assert d["emo"] is False, d


def test_core_dotted_config_set():
    """core.config_set 本身也要支持点号路径（CLI 同样受益）。"""
    d = _run("""
import json
core.config_set('embed.fail_cooldown_sec', '120')
cfg = json.loads((core.HOME / 'config.json').read_text(encoding='utf-8'))
core.config_unset('embed.fail_cooldown_sec')
after = json.loads((core.HOME / 'config.json').read_text(encoding='utf-8'))
print(json.dumps({
  'set': (cfg.get('embed') or {}).get('fail_cooldown_sec'),
  'after_unset': (after.get('embed') or {}).get('fail_cooldown_sec'),
}))
""")
    assert d["set"] == 120, d
    assert d["after_unset"] is None, d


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
