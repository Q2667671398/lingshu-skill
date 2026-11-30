# -*- coding: utf-8 -*-
"""错卦（否定极性）回归：方向相反要打标，方向一致不打扰（本地不入库）。"""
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
    home = tempfile.mkdtemp(prefix="ls-pol-h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:700])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    # 既接受对象也接受数组：取最后一个以 { 或 [ 开头的完整片段
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


SEED = """
import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("不要用 DiskGenius 恢复分区，会破坏分区表", kind="mistake",
                 importance=0.8, avoid=True)
    mem.remember("用 DiskGenius 做分区备份是可行的做法", kind="fact", importance=0.6)
"""


def test_polarity_detector():
    home, env = _env()
    d = _run(env, """
out = {
  "neg1": mem._polarity_of("不要用这个"),
  "neg2": mem._polarity_of("禁止在群里发"),
  "neg3": mem._polarity_of("避免用 rm -rf"),
  "pos1": mem._polarity_of("用这个方案部署"),
  "pos2": mem._polarity_of("特别推荐这个做法"),
  "empty": mem._polarity_of(""),
}
print(json.dumps(out, ensure_ascii=False))
""")
    assert d["neg1"] == "neg" and d["neg2"] == "neg" and d["neg3"] == "neg", d
    assert d["pos1"] == "pos" and d["pos2"] == "pos", d
    assert d["empty"] == "", d


def test_avoid_flag_counts_as_neg():
    """显式 avoid 标记即使正文没有否定词，也要判为 neg。"""
    home, env = _env()
    d = _run(env, """
print(json.dumps({"p": mem._memory_polarity({"avoid": True, "text": "DiskGenius 恢复分区"})}))
""")
    assert d["p"] == "neg", d


def test_positive_query_flags_prohibition():
    """肯定查询命中"不要用"那条 → 必须带 polarity_conflict 标记。"""
    home, env = _env()
    d = _run(env, SEED + """
res = mem.recall("用 DiskGenius 恢复分区", k=5, mode="fast", strengthen=False)
rows = []
for m, _s, p in res:
    rows.append({"text": str(m.get("text"))[:24],
                 "conflict": bool((p or {}).get("polarity_conflict")),
                 "polarity": (p or {}).get("polarity")})
print(json.dumps(rows, ensure_ascii=False))
""")
    flagged = [r for r in d if r["conflict"]]
    assert flagged, d
    assert flagged[0]["polarity"] == "neg", d
    assert "不要用" in flagged[0]["text"], d


def test_negative_query_flags_positive_memory():
    """否定查询命中"可行做法"那条 → 同样要打标（方向相反）。"""
    home, env = _env()
    d = _run(env, SEED + """
res = mem.recall("不要用 DiskGenius 恢复分区", k=5, mode="fast", strengthen=False)
rows = [{"text": str(m.get("text"))[:24], "conflict": bool((p or {}).get("polarity_conflict"))}
        for m, _s, p in res]
print(json.dumps(rows, ensure_ascii=False))
""")
    assert any(r["conflict"] and "可行" in r["text"] for r in d), d


def test_same_direction_not_flagged():
    """方向一致时不该乱打标（避免狼来了）。"""
    home, env = _env()
    d = _run(env, """
import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    mem.remember("用 pytest 跑单元测试比较稳", kind="fact", importance=0.6)
res = mem.recall("用 pytest 跑测试", k=5, mode="fast", strengthen=False)
print(json.dumps([bool((p or {}).get("polarity_conflict")) for m, _s, p in res]))
""")
    assert d == [False] or all(x is False for x in d), d


def test_cli_shows_warning():
    """CLI 输出里必须出现 ⚠ 提示行。"""
    home, env = _env()
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "remember",
                    "不要用 DiskGenius 恢复分区", "--kind", "mistake", "--avoid"],
                   capture_output=True, env=env, timeout=90)
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "recall",
                        "用 DiskGenius 恢复分区"],
                       capture_output=True, env=env, timeout=120)
    out = (r.stdout or b"").decode("utf-8", "replace")
    assert "⚠" in out and "禁止" in out, out[-400:]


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
