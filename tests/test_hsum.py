# -*- coding: utf-8 -*-
"""增量分层摘要（do-later L，本地不入库）。

契约：
  · 同一 covers 只生成一次（幂等）；
  · 新摘要保留率 < 阈值 → **拒绝写入**（宁可旧不可烂）；
  · L2 不足一组（10 条 L1）时不产出半组摘要；
  · 覆盖范围 key 与顺序无关。
"""
from __future__ import annotations

import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  合并命名空间
import hsum  # noqa: E402


def _tmp_dir(td: str) -> None:
    hsum._dir = lambda: pathlib.Path(td)  # type: ignore


def test_covers_key_order_insensitive():
    assert hsum.covers_key(["a", "b"]) == hsum.covers_key(["b", "a"])
    assert hsum.covers_key(["a"]) != hsum.covers_key(["a", "b"])


def test_build_is_idempotent_for_same_covers():
    td = tempfile.mkdtemp(prefix="hs-")
    _tmp_dir(td)
    units = [{"covers": ["turn1"], "text": "灵枢 v5.34 折叠压缩已上线，保留率 0.9", "chars": 40}]
    hsum._units_from_session = lambda: list(units)  # type: ignore
    r1 = hsum.build(level=1, max_units=5)
    assert r1["created"] == 1, r1
    r2 = hsum.build(level=1, max_units=5)
    assert r2["created"] == 0 and r2["skipped_same_covers"] == 1, r2
    assert len(hsum.load_rows(1)) == 1


def test_low_retention_is_rejected():
    td = tempfile.mkdtemp(prefix="hs-")
    _tmp_dir(td)
    units = [{"covers": ["turn9"], "text": "版本 5.34 路径 E:\\a\\b 日期 2026-11-30 不要删除", "chars": 40}]
    hsum._units_from_session = lambda: list(units)  # type: ignore
    orig = hsum.summarize_text
    hsum.summarize_text = lambda text, max_chars=400: "完全无关的一句话"  # type: ignore
    try:
        r = hsum.build(level=1, max_units=5)
        assert r["created"] == 0 and r["rejected"], r
        assert hsum.load_rows(1) == []
    finally:
        hsum.summarize_text = orig


def test_l2_needs_full_group():
    td = tempfile.mkdtemp(prefix="hs-")
    _tmp_dir(td)
    # 只有 3 条 L1 → 不足一组，L2 不产出
    hsum._units_from_session = lambda: [
        {"covers": [f"turn{i}"], "text": f"第{i}轮的要点内容足够长", "chars": 20}
        for i in range(3)
    ]  # type: ignore
    hsum.build(level=1, max_units=10)
    assert len(hsum.load_rows(1)) == 3
    r2 = hsum.build(level=2, max_units=5)
    assert r2["units"] == 0 and r2["created"] == 0, r2


def test_render_mentions_rejection():
    r = {"ok": True, "level": 1, "units": 2, "created": 1, "skipped_same_covers": 1,
         "dry_run": False, "rows": [{"id": "L1_x", "covers": ["turn1"], "retention": 0.9}],
         "rejected": [{"covers": ["turn2"], "rate": 0.2}]}
    out = "\n".join(hsum.render(r))
    assert "拒绝" in out and "L1_x" in out, out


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