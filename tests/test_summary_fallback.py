# -*- coding: utf-8 -*-
"""离线摘要的兜底补段（本地不入库）。

契约：
  · 没有明显信号时，"未决/原话"仍应有内容（用已有消息补，不编造）；
  · 空段文案要**诚实**（"本轮没有明显约束"，而不是"未提取到"）；
  · 同一句不重复出现在多段（既有约束不能回归）。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import summarizer as s  # noqa: E402


def _txt(turns, n=600):
    return s.extractive_fallback(turns, n)


def test_pending_and_quote_filled_without_cues():
    turns = [{"role": "user", "text": "帮我看下这个配置为什么不起作用"},
             {"role": "assistant", "text": "看起来是路径写错了，我改一下。"},
             {"role": "user", "text": "改完了，你再确认一下"}]
    out = _txt(turns)
    assert "未提取到" not in out, out
    assert "待确认" in out, out            # 未决被兜底填充
    assert "「" in out, out                 # 原话引用被兜底填充


def test_empty_sections_use_honest_wording():
    out = _txt([{"role": "user", "text": "你好"}])
    assert "本轮没有明显约束" in out, out
    assert "（未提取到）" not in out, out


def test_no_duplicate_line_across_sections():
    turns = [{"role": "user", "text": "必须今天上线，不要动配置"},
             {"role": "user", "text": "必须今天上线，不要动配置"}]
    out = _txt(turns)
    # 同一句不该在多个小节重复出现
    line = "- 必须今天上线，不要动配置"
    assert out.count(line) <= 1, out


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