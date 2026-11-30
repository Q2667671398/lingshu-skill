# -*- coding: utf-8 -*-
"""B3 回复风格体检的纯函数（2026-11-29 新增，本地不入库）。

只测不依赖真实会话的部分：指标计算、基线比对、渲染。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import style_check  # noqa: E402


def test_metrics_basic_shapes():
    texts = [
        "第一句。第二句！第三句？",         # 3 句，无换行
        "- 列表一\n- 列表二\n普通一行",      # 3 行，2 个列表行
    ]
    m = style_check.metrics(texts)
    assert m["n"] == 2, m
    assert m["chars"] == sum(len(t) for t in texts), m
    # 平均句长 = 所有非空句子的平均长度（含列表行文本）
    assert m["avg_sent_len"] > 0, m
    assert 0 <= m["comma"] <= 1000, m        # 千字归一后不可能超过 1000；本例没有逗号，允许 0
    # 非空行共 4 行（第一条 1 行 + 第二条 3 行），其中 2 行以 - 开头
    assert m["bullet_ratio"] == 0.5, m


def test_metrics_empty():
    assert style_check.metrics([]) == {"n": 0}


def test_compare_within_tolerance_is_ok():
    base = {"n": 50, "avg_sent_len": 50.0, "avg_chars": 300.0, "comma": 14.0,
            "period": 12.0, "question": 0.4}
    cur = dict(base, avg_sent_len=55.0)      # +10%，远小于容差
    ok, devs = style_check.compare(cur, base)
    assert ok is True and devs == {}, devs


def test_compare_flags_big_drift():
    base = {"n": 50, "avg_sent_len": 50.0, "avg_chars": 300.0, "comma": 14.0,
            "period": 12.0, "question": 0.4}
    cur = dict(base, avg_sent_len=120.0)     # +140%
    ok, devs = style_check.compare(cur, base)
    assert ok is False, devs
    assert "avg_sent_len" in devs, devs
    c, b, rel = devs["avg_sent_len"]
    assert c == 120.0 and b == 50.0 and rel == 140.0, devs


def test_compare_needs_enough_samples():
    base = {"n": 5, "avg_sent_len": 50.0}    # 样本太少
    cur = {"n": 5, "avg_sent_len": 200.0}
    ok, devs = style_check.compare(cur, base)
    assert ok is True and devs == {}, devs


def test_compare_without_baseline_is_ok():
    ok, devs = style_check.compare({"n": 100, "avg_sent_len": 99.0}, None)
    assert ok is True and devs == {}


def test_render_mentions_metrics_and_baseline():
    d = {"state": "ok", "metrics": {"n": 100, "chars": 30000, "avg_chars": 300.0,
                                   "avg_sent_len": 50.0, "comma": 14.0, "period": 12.0,
                                   "question": 0.4, "exclam": 0.1, "bullet_ratio": 0.2},
         "baseline": {"n": 100, "avg_sent_len": 50.0, "avg_chars": 300.0},
         "deviations": {}, "note": ""}
    out = "\n".join(style_check.render(d))
    assert "100 条回复" in out, out
    assert "平均句长" in out, out
    assert "基线" in out, out


def test_render_shows_deviations():
    d = {"state": "drift", "metrics": {"n": 100, "chars": 1, "avg_chars": 1.0,
                                       "avg_sent_len": 120.0},
         "baseline": {"n": 100, "avg_sent_len": 50.0, "avg_chars": 1.0},
         "deviations": {"avg_sent_len": (120.0, 50.0, 140.0)}, "note": "偏离"}
    out = "\n".join(style_check.render(d))
    assert "avg_sent_len" in out and "+140.0%" in out, out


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
