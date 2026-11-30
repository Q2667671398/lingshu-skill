# -*- coding: utf-8 -*-
"""BM25 相关性（§2 do-now #3，本地不入库）。

契约：
  · `terms()` 仍是 set（`&`/`len()`/jaccard 照旧），但带着 counts 与 length；
  · relevance 有词频时走 BM25：词频越高分越高、长文本被长度归一压下去；
  · 没有 TermSet（旧调用/纯集合）时退回原来的 idf 集合余弦，不报错。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import mem_score as ms  # noqa: E402


def test_terms_is_set_with_counts():
    t = ms.terms("部署 部署 上线")
    assert isinstance(t, set), type(t)
    assert "部署" in t                      # 集合语义还在
    assert t.counts.get("部署") == 2, t.counts
    assert t.length >= 2, t.length
    # 集合运算仍可用（返回普通 set 也没关系）
    assert (t & {"部署"}) == {"部署"}


def test_tf_raises_score():
    idf = {"部署": 1.0}
    one = ms.relevance(ms.terms("部署"), ms.terms("部署"), idf, 10)
    three = ms.relevance(ms.terms("部署"), ms.terms("部署 部署 部署"), idf, 10)
    assert three > one, (one, three)


def test_length_normalization_downweights_rambling():
    idf = {"部署": 1.0}
    short = ms.relevance(ms.terms("部署"), ms.terms("部署一次"), idf, 10)
    long_ = ms.relevance(ms.terms("部署"), ms.terms("部署" + "闲聊内容" * 30), idf, 10)
    assert short > long_, (short, long_)


def test_fallback_to_cosine_for_plain_sets():
    # 传普通 set（旧调用方）不应崩，且仍能给分
    q, d = {"部署", "上线"}, {"部署", "回滚"}
    idf = {"部署": 1.0, "上线": 1.0, "回滚": 1.0}
    v = ms.relevance(q, d, idf)
    assert 0.0 < v <= 1.0, v
    assert ms.relevance(set(), d, idf) == 0.0


def test_bm25_bounds():
    idf = {"a": 1.0}
    assert ms.bm25({}, {"a": 1}, idf) == 0.0
    v = ms.bm25({"a": 1}, {"a": 50}, idf, 5)
    assert 0.0 <= v <= 1.0, v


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