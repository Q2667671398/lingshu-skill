# -*- coding: utf-8 -*-
"""P2-4 成长阶段回归（本地不入库）。

验收线（来自借鉴文档）：doctor 跑过 ≥30 次 → 少年；≥100 次 → 成年。
另外钉住：口径可解释（次数/条数/覆盖率都从真实文件算）、记录只增不改、
下一阶段"还差什么"能算出来、面板 overview 透出 stage。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p29-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem, growth\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:800])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_fresh_library_is_egg():
    home, env = _env()
    d = _run(env, '''
print(json.dumps(growth.stage_state(), ensure_ascii=False))
''')
    assert d["stage"] == "蛋", d
    assert d["doctor_runs"] == 0, d
    assert d["next"], "蛋阶段应告诉用户下一步做什么"


def test_record_is_append_only():
    home, env = _env()
    d = _run(env, '''
for _i in range(3):
    growth.record_doctor_run(10, 2, 0)
print(json.dumps({"n": len(growth.doctor_history()),
                  "file": (core.HOME / growth.DOCTOR_HISTORY).is_file()}))
''')
    assert d["n"] == 3, d
    assert d["file"] is True, d


def test_thirty_runs_reaches_teen():
    """验收线：doctor ≥30 次 + failures<10 + self-review ≥5 → 少年。"""
    home, env = _env()
    d = _run(env, '''
for _i in range(30):
    growth.record_doctor_run(12, 1, 0, kind="doctor")
for _i in range(5):
    growth.record_doctor_run(0, 0, 0, kind="self-review")
s = growth.stage_state()
print(json.dumps({"stage": s["stage"], "runs": s["doctor_runs"],
                  "sr": s["self_reviews"], "fails": s["failures_7d"]}, ensure_ascii=False))
''')
    assert d["runs"] == 30, d
    assert d["sr"] == 5, d
    assert d["stage"] == "少年", d


def test_hundred_runs_reaches_adult():
    """验收线：doctor ≥100 + failures<20 + self-review ≥20 + 漂移修复过 → 成年。"""
    home, env = _env()
    d = _run(env, '''
for _i in range(100):
    growth.record_doctor_run(12, 1, 0, kind="doctor")
for _i in range(20):
    growth.record_doctor_run(0, 0, 0, kind="self-review")
# 造"漂移修复过"：先一条 fail>0，再一条 fail==0
growth.record_doctor_run(11, 1, 1)
growth.record_doctor_run(12, 1, 0)
s = growth.stage_state()
print(json.dumps({"stage": s["stage"], "drift_fixed": s["drift_fixed"],
                  "cov": s["coverage"]}, ensure_ascii=False))
''')
    assert d["drift_fixed"] is True, d
    # 覆盖率可能不足 45%（新库没标签），所以这里允许"成年"或"传奇"，但不能再低
    assert d["stage"] in ("成年", "传奇"), d


def test_failures_block_promotion():
    """failures 太多不能进少年（阈值真实生效，不是只看次数）。"""
    home, env = _env()
    d = _run(env, '''
for _i in range(30):
    growth.record_doctor_run(12, 1, 0, kind="doctor")
for _i in range(5):
    growth.record_doctor_run(0, 0, 0, kind="self-review")
# 灌 12 条 failures（>10，卡住少年）
p = core.HOME / "failures.jsonl"
now = int(time.time())
with open(p, "a", encoding="utf-8") as f:
    for _i in range(12):
        f.write(json.dumps({"ts": now, "kind": "x", "msg": "m"}) + "\\n")
s = growth.stage_state()
print(json.dumps({"stage": s["stage"], "fails": s["failures_7d"],
                  "label": s["label"], "next": s["next"]}, ensure_ascii=False))
''')
    assert d["fails"] >= 12, d
    # 规格：failures < 3 才进幼体。12 条 → 停在"蛋"，但文案必须说明是被 failures 卡住
    # （不能让人以为"系统没记录我跑过 doctor"）
    assert d["stage"] == "蛋", f"failures 超阈值仍被提升：{d}"
    assert "卡在 failures" in str(d.get("label") or ""), d
    assert any("failures" in x for x in (d.get("next") or [])), d


def test_coverage_counts_tagged_memories():
    home, env = _env()
    d = _run(env, '''
mem.remember("有标签的记忆", kind="fact", importance=0.5, tags=["标签"])
mem.remember("没标签也没实体的记忆", kind="fact", importance=0.5)
print(json.dumps({"cov": growth._tag_coverage()}))
''')
    assert 0.0 < d["cov"] <= 1.0, d


def test_cli_stage():
    home, env = _env()
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "stage", "--json"],
                       capture_output=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[:300]
    raw = r.stdout.decode("utf-8", "replace")
    d = json.loads(raw[raw.index("{"):])      # --json 是多行输出，整段解析
    assert d["stage"] in growth_stages(), d


def growth_stages():
    return ("蛋", "幼体", "少年", "成年", "传奇")


def test_overview_exposes_stage():
    home, env = _env()
    d = _run(env, '''
import panel_server as ps
ov = ps.overview()
st = ov.get("stage") or {}
print(json.dumps({"has": "stage" in ov, "label": st.get("label")}, ensure_ascii=False))
''')
    assert d["has"] is True, d
    assert d["label"], d


def test_panel_shows_stage_line():
    html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8")
    assert 'id="ov-stage"' in html, "面板没有成长阶段展示位"
    assert "灵枢健康度" in html, "面板没有渲染成长阶段文案"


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
