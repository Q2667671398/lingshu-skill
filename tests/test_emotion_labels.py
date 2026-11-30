# -*- coding: utf-8 -*-
"""心情标签细化 + 正向事件门槛 + extract 自动情绪（v3.55）回归。

背景：用户问「心情满足怎么一直能满足？」。排查发现三件事叠在一起：
  1. `_mood_label()` 把 `v ≥ 0.45 且 a < 0.35` 一律叫「满足」，没有中间档；
  2. 心境 EMA 让正向余温粘一天多，事件散尽后仍显示「满足」（假的）；
  3. 七情只有显式 `emotion feel/evaluate/mirror` 才写，日常对话永不产生情绪。

本测试锁住 v3.55 的口径：
  - 正面低唤醒按唤醒度分「开心 / 愉快 / 平和」，负面补「低落」；
  - `active` 里没有 weight ≥0.05 的正向事件时，正面标签回落「平静」（EMA 之后同样）；
  - `auto_appraise()`：纯词表、正负混说不猜、命中 <2 不猜、强度封顶 0.35、
    配置 `emotion_auto_extract: false` 时零写入。

零依赖：纯标准库，`python tests/test_emotion_labels.py` 直接跑。
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 自隔离：emotion/core 的路径常量在 import 时算好，必须在此之前指定记忆库
if not os.environ.get("BRAIN_MEMORY_HOME"):
    _tmp = Path(tempfile.mkdtemp(prefix="ls-emotion-"))
    os.environ["BRAIN_MEMORY_HOME"] = str(_tmp / "home")
    Path(os.environ["BRAIN_MEMORY_HOME"]).mkdir(parents=True, exist_ok=True)
    atexit.register(shutil.rmtree, _tmp, True)

sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: E402,F401  （装配跨模块命名空间：compile_persona 等名字靠它注入）
import core  # noqa: E402
import emotion  # noqa: E402


def _reset(rows: list | None = None, ema: dict | None = None) -> None:
    """清空情绪流（可写入指定事件），并按需写一份心境 EMA 残值。"""
    p = core.HOME / "emotions.jsonl"
    if rows is None:
        if p.exists():
            p.unlink()
    else:
        core.write_jsonl(p, rows)
    persona = core.HOME / "persona.json"
    if ema is None:
        if persona.exists():
            persona.unlink()
    else:
        persona.write_text(json.dumps({"state": {"mood_ema": ema}}, ensure_ascii=False),
                           encoding="utf-8")


def _event(valence: float, arousal: float, intensity: float,
           emotion_name: str = "满足", age_h: float = 0.0) -> dict:
    return {"id": f"e-{valence}-{arousal}-{intensity}-{age_h}",
            "ts": core.now_ts() - age_h * 3600,
            "emotion": emotion_name, "valence": valence, "arousal": arousal,
            "intensity": intensity, "why": "", "about": "",
            "decay_hours": 6.0, "genesis": True}


# ---------------------------------------------------------------- 标签档位

def test_positive_band_split():
    """正面低唤醒不再一律「满足」：0.35/0.20 两条线切出开心/愉快/平和。"""
    assert emotion._mood_label(0.45, 0.65) == "兴奋"
    assert emotion._mood_label(0.45, 0.64) == "开心"
    assert emotion._mood_label(0.45, 0.35) == "开心"
    assert emotion._mood_label(0.45, 0.34) == "愉快"
    assert emotion._mood_label(0.45, 0.20) == "愉快"
    assert emotion._mood_label(0.45, 0.19) == "平和"
    assert emotion._mood_label(0.70, 0.25) == "愉快", "旧的「满足」兜底桶应已消失"


def test_neutral_band_unchanged():
    """中间带的边界不允许被细化顺手改掉。"""
    assert emotion._mood_label(0.44, 0.60) == "期待"
    assert emotion._mood_label(0.44, 0.59) == "平静"
    assert emotion._mood_label(0.15, 0.60) == "期待"
    assert emotion._mood_label(0.14, 0.30) == "平静"
    assert emotion._mood_label(-0.14, 0.60) == "烦躁"
    assert emotion._mood_label(-0.14, 0.59) == "平静"


def test_negative_band_low_arousal():
    """负面低唤醒补「低落」，且不挤掉焦虑/失落/生气/委屈/难过。"""
    assert emotion._mood_label(-0.16, 0.60) == "焦虑"
    assert emotion._mood_label(-0.16, 0.20) == "失落"
    assert emotion._mood_label(-0.16, 0.19) == "低落"
    assert emotion._mood_label(-0.15, 0.10) == "低落"
    assert emotion._mood_label(-0.45, 0.70) == "生气"
    assert emotion._mood_label(-0.45, 0.50) == "委屈"
    assert emotion._mood_label(-0.45, 0.40) == "难过"


# ---------------------------------------------------------------- 正向事件门槛

def test_gate_without_positive_event():
    """没有正向事件（或权重不够）时，正面标签一律回落「平静」。"""
    assert emotion._label_with_gate(0.70, 0.25, []) == "平静"
    assert emotion._label_with_gate(
        0.70, 0.25, [{"valence": 0.7, "weight": 0.049}]) == "平静"
    assert emotion._label_with_gate(
        0.70, 0.25, [{"valence": -0.7, "weight": 0.5}]) == "平静"
    assert emotion._label_with_gate(
        0.70, 0.25, [{"valence": 0.7, "weight": 0.05}]) == "愉快"


def test_mood_now_cleared_events_are_quiet():
    """清空情绪事件 → 平静；只剩权重 <0.02 的正面事件 → 也不许说「满足」。"""
    _reset()
    assert emotion.mood_now()["label"] == "平静"
    _reset([_event(0.7, 0.25, 0.015)])
    m = emotion.mood_now()
    assert m["active"] == [], m
    assert m["label"] == "平静", m


def test_mood_now_gate_after_ema():
    """EMA 残值把 valence 拉高、但正向事件不够分量时，标签仍须回落「平静」。"""
    _reset([_event(0.7, 0.25, 0.04)],
           ema={"ts": core.now_ts(), "valence": 0.95, "arousal": 0.25})
    m = emotion.mood_now()
    assert m["valence"] >= 0.45, m          # EMA 把数值拉高了
    assert m["label"] == "平静", m          # 但标签不许跟着漂


def test_mood_now_positive_event_keeps_label():
    """真有正向事件在起作用时，正常出正面标签。"""
    _reset([_event(0.7, 0.25, 0.9)])
    m = emotion.mood_now()
    assert m["label"] != "平静", m
    assert m["label"] in emotion.POSITIVE_LABELS, m


# ---------------------------------------------------------------- extract 自动情绪

_TALK = ("今天这段对话挺长的，我先把来龙去脉说一遍：早上把备份脚本重跑了，"
         "你说太好了、真棒，我也挺开心，后面又顺手把清单理顺了，"
         "整个过程比预想的顺，最后还留了点时间把测试补上，算是收得比较干净。")


def test_auto_appraise_writes_one_event():
    _reset()
    r = emotion.auto_appraise(_TALK)
    assert r and r["polarity"] == "positive", r
    assert r["intensity"] <= emotion.AUTO_EXTRACT_MAX_INTENSITY, r
    rows = core.read_jsonl(core.HOME / "emotions.jsonl")
    assert len(rows) == 1, rows
    assert rows[0]["about"] == "对话" and rows[0]["genesis"] is True


def test_auto_appraise_respects_switch():
    _reset()
    assert emotion.auto_appraise(_TALK, {"emotion_auto_extract": False}) is None
    assert core.read_jsonl(core.HOME / "emotions.jsonl") == []


def test_auto_appraise_needs_enough_signal():
    """没有命中 / 只命中一个词 / 正负混着说 → 都不写（宁可漏，不可误）。"""
    _reset()
    assert emotion.auto_appraise("嗯，行，好的。" + "今天没什么特别的。" * 20) is None
    assert emotion.auto_appraise("谢谢。" + "今天没什么特别的。" * 20) is None
    assert emotion.auto_appraise("谢谢，太好了，不过真的烦死了" + "今天没什么特别的。" * 10) is None
    assert core.read_jsonl(core.HOME / "emotions.jsonl") == []


def test_auto_appraise_negative_text():
    _reset()
    r = emotion.auto_appraise("真的好累，太累了，也有点失望。" + "这段先放一放。" * 12)
    assert r and r["polarity"] == "negative", r
    assert r["emotion"] in emotion.EMOTIONS, r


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
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
