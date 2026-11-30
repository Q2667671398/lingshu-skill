# -*- coding: utf-8 -*-
"""OCC 6 类 + Big Five（本地不入库）。

契约：
  · OCC 6 类各自能被认出；**预期违背拆正负两向**（失望=neg / 释然=pos）；
  · 无线索时不硬猜（occ 为空）；
  · Big Five 能把嵌套 traits（{value,...}）换算成 5 维；未映射 traits **不计分**。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  合并命名空间
import bigfive as b5  # noqa: E402
import occ  # noqa: E402


def test_occ_six_classes():
    cases = {
        "他答应明天交付，结果没做到": "失望",
        "我担心会崩，还好没事": "释然",
        "终于跑通了，比预期顺利": "满意",
        "多亏你帮我，不然完不成": "感激",
        "他居然偷偷改我配置，太过分了": "愤怒",
        "万一线上出问题，回滚不了": "焦虑",
    }
    for text, want in cases.items():
        got = occ.label(text)["occ"]
        assert got == want, (text, got, want)


def test_expected_violation_directions():
    neg = occ.expected_violation("他答应了却没做到")
    pos = occ.expected_violation("担心会出事，还好没发生")
    assert neg["violated"] and neg["direction"] == "neg", neg
    assert pos["violated"] and pos["direction"] == "pos", pos
    # 非预期违背类不算
    other = occ.expected_violation("终于修好了")
    assert other["violated"] is False, other


def test_occ_no_false_positive_on_plain_text():
    assert occ.label("今天下午三点开会")["occ"] == ""
    assert occ.label("")["occ"] == ""


def test_bigfive_nested_traits_and_unmapped():
    persona = {"traits": {"好奇": {"value": 80, "why": "x"},
                          "理智": {"value": 70, "why": "x"},
                          "八字": {"value": 50, "why": "x"}}}
    v = b5.compute(persona)
    assert v["开放性"] == 80.0, v
    assert v["尽责性"] == 70.0, v
    assert "八字" in v["_unmapped"], v
    assert v["外向性"] is None, v


def test_bigfive_save_writes_persona():
    calls = {}
    orig = (brain.load_persona, brain.save_persona)
    brain.load_persona = lambda: {"traits": {"好奇": {"value": 90}}}  # type: ignore
    brain.save_persona = lambda p: calls.setdefault("p", p)  # type: ignore
    try:
        saved = b5.save()
        assert saved["开放性"] == 90.0, saved
        assert calls["p"]["big_five"]["开放性"] == 90.0, calls
    finally:
        brain.load_persona, brain.save_persona = orig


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