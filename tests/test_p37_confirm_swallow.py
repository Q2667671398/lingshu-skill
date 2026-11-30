# -*- coding: utf-8 -*-
"""统一确认原语 + 被吞异常计数（本地不入库）。

钉住两件事：
  ① `safety.require_token` 与 `safety.confirm_destructive` 是**同一套原语**：
     设了 `expect_token` 就必须匹配，连 `--yes` 也绕不过；`memory.purge` 走它。
  ② `core.swallow()` 计数可靠、`swallow_report()` 只看近 N 天、doctor 有 `swallowed` 项。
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p37-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os,io;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, safety\nimport memory as mem\n" + code.strip("\n") + "\n")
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


def test_require_token_match_and_mismatch():
    home, env = _env()
    d = _run(env, '''
ok = True
try:
    safety.require_token("测试", "abc12345", "abc12345")
except Exception:
    ok = False
bad = 0
for wrong in ("", "wrong", "abc1234", "ABC12345"):
    try:
        safety.require_token("测试", wrong, "abc12345")
    except ValueError:
        bad += 1
print(json.dumps({"match_ok": ok, "mismatch_caught": bad}))
''')
    assert d["match_ok"] is True, d
    assert d["mismatch_caught"] == 4, f"应拦下 4 种错码，实际 {d['mismatch_caught']}"


def test_yes_cannot_bypass_token():
    """核心：--yes 也绕不过指纹。"""
    home, env = _env()
    d = _run(env, '''
raised = False
try:
    safety.confirm_destructive("危险", ["影响"], assume_yes=True,
                               stream=io.StringIO(), token="bad", expect_token="good1234")
except ValueError:
    raised = True
ok = safety.confirm_destructive("危险", ["影响"], assume_yes=True,
                                stream=io.StringIO(), token="good1234",
                                expect_token="good1234")
print(json.dumps({"raised_on_bad": raised, "ok_on_good": bool(ok)}))
''')
    assert d["raised_on_bad"] is True, "--yes 竟然绕过了指纹"
    assert d["ok_on_good"] is True, d


def test_purge_uses_shared_primitive():
    """purge 的错码报错应带 safety 的统一文案（[物理删除记忆] 前缀）。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("待删", kind="fact")
msg = ""
try:
    mem.purge(rec["id"], "wrong")
except ValueError as e:
    msg = str(e)
print(json.dumps({"msg": msg[:40]}, ensure_ascii=False))
''')
    assert "[物理删除记忆]" in d["msg"], f"purge 没走 safety.require_token：{d}"


def test_swallow_counts_and_report():
    home, env = _env()
    d = _run(env, '''
core.swallow("a.kind", ValueError("x"))
core.swallow("a.kind", ValueError("y"))
core.swallow("b.kind", None)
r = core.swallow_report(7)
print(json.dumps({"total": r["total"], "by": r["by_kind"],
                  "file": core.SWALLOW_FILE.is_file()}))
''')
    assert d["total"] == 3, d
    assert d["by"] == {"a.kind": 2, "b.kind": 1}, d
    assert d["file"] is True, d


def test_swallow_report_window():
    """超过 N 天的计数不该进报告。"""
    home, env = _env()
    d = _run(env, '''
core.swallow("old.kind", None)
# 手工把日期改到 20 天前
data = json.loads(core.SWALLOW_FILE.read_text(encoding="utf-8"))
oldday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 20 * core.DAY))
data[oldday + "|old.kind"] = {"n": 9, "last": "", "where": ""}
core.SWALLOW_FILE.write_text(json.dumps(data), encoding="utf-8")
r7 = core.swallow_report(7)
r30 = core.swallow_report(30)
print(json.dumps({"d7": r7["total"], "d30": r30["total"]}))
''')
    assert d["d7"] == 1, f"7 天窗口把旧计数算进来了：{d}"
    assert d["d30"] == 10, f"30 天窗口应含旧计数：{d}"


def test_swallow_never_raises():
    """计数器自己在异常路径上，绝不能抛。"""
    home, env = _env()
    d = _run(env, '''
bad = 0
for arg in (None, "", object(), Exception("boom")):
    try:
        core.swallow(arg if isinstance(arg, str) else "x.kind", arg if isinstance(arg, BaseException) else None)
    except Exception:
        bad += 1
# 故意把文件写坏，也不能抛
core.SWALLOW_FILE.write_text("{ not json", encoding="utf-8")
try:
    core.swallow("after.corrupt", None)
    core.swallow_report(7)
except Exception:
    bad += 1
print(json.dumps({"bad": bad}))
''')
    assert d["bad"] == 0, f"swallow 抛了 {d['bad']} 次"


def test_doctor_has_swallowed_item():
    home, env = _env()
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                       capture_output=True, env=env, timeout=300)
    data = json.loads(r.stdout.decode("utf-8", "replace"))
    names = [c["name"] for c in data.get("checks") or []]
    assert "swallowed" in names, names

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
