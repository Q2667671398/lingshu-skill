# -*- coding: utf-8 -*-
"""信息保留率（§2 do-now #1，本地不入库）。

契约：抽硬锚（数字/版本/路径/日期/否定词/引号实体），按"留在新文本里"计保留率；
中文、缺类目、空文本都不能崩。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import anchor_retention as ar  # noqa: E402


def test_anchors_extract_kinds():
    a = ar.anchors("备份在 D:\\brain-memory-backups，2026-11-29 完成，v5.34，不要动「原文」")
    assert "D:\\brain-memory-backups" in " ".join(a.get("path") or [])
    assert any("2026" in x for x in (a.get("date") or []))
    assert any("5.34" in x for x in (a.get("version") or []))
    assert "不要" in (a.get("keyword") or [])
    assert "原文" in (a.get("quoted") or [])


def test_compare_counts_kept_and_missing():
    src = "版本 5.34，路径 E:\\a\\b，2026-11-29，不要删除"
    dst = "版本 5.34，路径 E:\\a\\b"
    d = ar.compare(src, dst)
    assert d["total"] > 0, d
    assert 0 < d["rate"] < 1, d
    kinds = {m["kind"] for m in d["missing"]}
    assert "keyword" in kinds or "date" in kinds, d


def test_compare_full_keep_is_one():
    src = "版本 5.34，路径 E:\\a\\b"
    d = ar.compare(src, src)
    assert d["rate"] == 1.0, d
    assert d["missing"] == [], d


def test_compare_empty_is_safe():
    for a, b in (("", ""), ("", "有内容"), ("有 5.34", "")):
        d = ar.compare(a, b)
        assert isinstance(d["rate"], float), d
    assert ar.anchors("") == {}


def test_render_mentions_rate():
    d = ar.compare("5.34 不要 2026-11-29", "5.34")
    out = "\n".join(ar.render(d))
    assert "保留率" in out, out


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