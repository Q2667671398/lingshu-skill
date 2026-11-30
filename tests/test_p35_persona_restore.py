# -*- coding: utf-8 -*-
"""persona_restore 结构校验回归（本地不入库）。

背景：`load_persona()` 要求 identity/traits/history 三键且类型正确，而
`persona_restore()` 原来是 `d.get("persona") or {}` → 缺键/空/截断都得到空 dict，
随后整档覆盖，写出**读不回来**的 persona.json → 人格子系统整体不可用。
现在两者共用 `_validate_persona_struct()`，恢复前 fail-closed。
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


def _env():
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p35-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, persona as pe\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:900])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_missing_persona_key_rejected():
    """快照里没有 persona 键 → 拒绝，且当前人格不被改动。"""
    home, env = _env()
    d = _run(env, '''
sd = pe.PERSONA_SNAP_DIR
sd.mkdir(parents=True, exist_ok=True)
(sd / "bad_missing.json").write_text(json.dumps({"ts": 1, "label": "x"}), encoding="utf-8")
before = json.dumps(pe.load_persona().get("identity"), ensure_ascii=False, sort_keys=True)
raised = False
try:
    pe.persona_restore("bad_missing")
except ValueError:
    raised = True
after = json.dumps(pe.load_persona().get("identity"), ensure_ascii=False, sort_keys=True)
print(json.dumps({"raised": raised, "unchanged": before == after}))
''')
    assert d["raised"] is True, "缺 persona 键竟然恢复成功"
    assert d["unchanged"] is True, "坏快照把人格改了"


def test_missing_required_field_rejected():
    """persona 缺 traits → 拒绝。"""
    home, env = _env()
    d = _run(env, '''
sd = pe.PERSONA_SNAP_DIR
sd.mkdir(parents=True, exist_ok=True)
(sd / "bad_nt.json").write_text(json.dumps(
    {"ts": 1, "persona": {"identity": {}, "history": []}}), encoding="utf-8")
raised = False
try:
    pe.persona_restore("bad_nt")
except ValueError:
    raised = True
print(json.dumps({"raised": raised}))
''')
    assert d["raised"] is True, d


def test_wrong_type_rejected():
    """identity 不是 dict → 拒绝。"""
    home, env = _env()
    d = _run(env, '''
sd = pe.PERSONA_SNAP_DIR
sd.mkdir(parents=True, exist_ok=True)
(sd / "bad_type.json").write_text(json.dumps(
    {"ts": 1, "persona": {"identity": "oops", "traits": {}, "history": []}}),
    encoding="utf-8")
raised = False
try:
    pe.persona_restore("bad_type")
except ValueError:
    raised = True
print(json.dumps({"raised": raised}))
''')
    assert d["raised"] is True, d


def test_good_snapshot_still_restores():
    """完整快照必须仍能恢复（别把校验做成永久拒绝）。"""
    home, env = _env()
    d = _run(env, '''
live = pe.load_persona()
sd = pe.PERSONA_SNAP_DIR
sd.mkdir(parents=True, exist_ok=True)
snap = json.loads(json.dumps(live))
snap["identity"]["name"] = "回归用新名字"
snap["history"] = []
(sd / "good_one.json").write_text(json.dumps(
    {"ts": 123, "label": "好", "persona": snap}, ensure_ascii=False), encoding="utf-8")
pe.persona_restore("good_one")
after = pe.load_persona().get("identity", {}).get("name")
print(json.dumps({"name": after}, ensure_ascii=False))
''')
    assert d["name"] == "回归用新名字", d


def test_load_persona_uses_shared_validator():
    """load_persona 与 persona_restore 必须共用同一套校验口径。"""
    src = (ROOT / "scripts" / "persona.py").read_text(encoding="utf-8")
    assert "_validate_persona_struct" in src, "缺少共用校验函数"
    assert src.count("_validate_persona_struct(") >= 3, \
        "load_persona 或 persona_restore 没有复用共用校验（口径会漂移）"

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
