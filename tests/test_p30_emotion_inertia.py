# -*- coding: utf-8 -*-
"""情绪惯性 + 健康度回归（本地不入库）。

钉住借鉴文档点名的三处"机械感"，以及健康度口径：
  ① 负面衰减慢 20%（半衰期 ×1.25）——"坏事记得久"
  ② 强情绪冷却：强情绪之后同组增益减半，防"越说越气"
  ③ 标签门控：**中性→真实情绪立即反映**；**两个活跃标签之间**要 ≥2 条事件才换
  ④ 各开关关掉后回到原生行为
  ⑤ 健康度 = 100 − FAIL×10 − WARN×3 − failures//5，clamp [0,100]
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p30-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, growth\nimport emotion as em\n"
              + code.strip("\n") + "\n")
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


def test_negative_decays_slower():
    home, env = _env()
    d = _run(env, 'print(json.dumps({"mult": round(em._negative_half_mult(), 3)}))')
    assert abs(d["mult"] - 1.25) < 0.01, d


def test_negative_slow_can_be_disabled():
    home, env = _env()
    d = _run(env, '''
core.config_set("emotion_negative_slow", False)
print(json.dumps({"mult": round(em._negative_half_mult(), 3)}))
''')
    assert abs(d["mult"] - 1.0) < 1e-9, d


def test_master_switch_disables_all():
    home, env = _env()
    d = _run(env, '''
core.config_set("emotion_inertia_enabled", False)
print(json.dumps({"neg": em._inertia_on("emotion_negative_slow", True),
                  "cool": em._inertia_on("emotion_cooldown_enabled", True),
                  "gate": em._inertia_on("emotion_label_gate_enabled", True),
                  "mult": round(em._negative_half_mult(), 3)}))
''')
    assert d["neg"] is False and d["cool"] is False and d["gate"] is False, d
    assert abs(d["mult"] - 1.0) < 1e-9, d


def test_cooldown_window_built_by_strong_emotion():
    home, env = _env()
    d = _run(env, '''
now = int(time.time())
strong = [{"ts": now - 60, "emotion": "生气", "intensity": 0.9}]
weak = [{"ts": now - 60, "emotion": "生气", "intensity": 0.3}]
print(json.dumps({"strong": em._cooldown_groups(strong),
                  "weak": em._cooldown_groups(weak)}, ensure_ascii=False))
''')
    assert d["strong"], f"强情绪应建立冷却窗口：{d}"
    assert d["weak"] == {}, f"弱情绪不该建立窗口：{d}"


def test_neutral_baseline_flips_immediately():
    """从"平静"变成真实情绪必须立刻反映（否则"我很生气、面板写着平静"）。"""
    home, env = _env()
    d = _run(env, '''
base = em.mood_now()["label"]
em.feel("满足", intensity=0.9, why="t")
one = em.mood_now()
print(json.dumps({"base": base, "after": one["label"]}, ensure_ascii=False))
''')
    assert d["base"] == "平静", d
    assert d["after"] == "愉快", f"中性基线应立刻反映真实情绪：{d}"


def test_active_label_needs_two_events():
    """核心验收：两个活跃标签之间不横跳——单条事件不许替换，事件数变多才换。"""
    home, env = _env()
    d = _run(env, '''
em._save_gate({"label": "愉快", "valence": 0.7, "pending": "", "count": 0,
               "pending_events": 2})
a = em._apply_label_gate(-0.75, 0.8, [1, 2], "生气")      # 事件数没变多
b = em._apply_label_gate(-0.8, 0.8, [1, 2, 3], "生气")    # 变多 → 提交
print(json.dumps({"first": a, "second": b}, ensure_ascii=False))
''')
    assert d["first"] == "愉快", f"单条事件就替换了活跃标签：{d}"
    assert d["second"] == "生气", f"第二条事件应完成切换：{d}"


def test_raw_label_always_transparent():
    home, env = _env()
    d = _run(env, '''
em._save_gate({"label": "愉快", "valence": 0.7, "pending": "", "count": 0,
               "pending_events": 2})
em.feel("生气", intensity=0.9, why="t")
m = em.mood_now()
print(json.dumps({"label": m["label"], "raw": m.get("raw_label")}, ensure_ascii=False))
''')
    assert d["label"], d
    assert d["raw"], f"raw_label 缺失：{d}"


def test_label_gate_can_be_disabled():
    home, env = _env()
    d = _run(env, '''
core.config_set("emotion_label_gate_enabled", False)
em._save_gate({"label": "愉快", "valence": 0.7, "pending": "", "count": 0,
               "pending_events": 2})
out = em._apply_label_gate(-0.75, 0.8, [1], "生气")     # 单条事件也不该被压
print(json.dumps({"out": out}, ensure_ascii=False))
''')
    assert d["out"] == "生气", f"关掉门控后应立刻反映：{d}"


def test_health_score_formula():
    home, env = _env()
    d = _run(env, '''
a = growth.health_score(12, 0, 0, failures_7d=0)
b = growth.health_score(10, 2, 1, failures_7d=12)
c = growth.health_score(0, 0, 20, failures_7d=0)
print(json.dumps({"a": a["score"], "b": b["score"], "c": c["score"],
                  "b_deduct": b["deduct"]}))
''')
    assert d["a"] == 100, d
    assert d["b"] == 100 - 10 - 6 - 2, d
    assert d["c"] == 0, d
    assert d["b_deduct"]["fail"] == 10, d


def test_health_score_from_history():
    home, env = _env()
    d = _run(env, '''
growth.record_doctor_run(10, 2, 1, kind="doctor")
h = growth.health_score(failures_7d=0)
print(json.dumps({"score": h["score"], "fail": h["fail"], "warn": h["warn"]}))
''')
    assert d["fail"] == 1 and d["warn"] == 2, d
    assert d["score"] == 100 - 10 - 6, d


def test_stage_carries_health():
    home, env = _env()
    d = _run(env, '''
s = growth.stage_state()
print(json.dumps({"has": isinstance(s.get("health"), dict),
                  "score": (s.get("health") or {}).get("score")}))
''')
    assert d["has"] is True, d
    assert isinstance(d["score"], int), d


def test_panel_shows_health_score():
    html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8")
    assert "健康度 " in html, "面板没有渲染健康度分数"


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
