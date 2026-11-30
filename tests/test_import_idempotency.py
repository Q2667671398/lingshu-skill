# -*- coding: utf-8 -*-
"""session_import 持久化幂等键（do-later #5，本地不入库）。

契约：
  · 同一行（内容相同、键序不同）→ 同键；内容/会话不同 → 不同键；
  · seen 集合能落盘再读回（跨运行去重的前提）；
  · 坏文件/坏 JSON 不炸。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import session_import as si  # noqa: E402


def test_row_key_stable_and_discriminating():
    a = {"role": "user", "text": "你好"}
    b = {"text": "你好", "role": "user"}      # 键序不同
    c = {"role": "user", "text": "你好!"}
    assert si.row_key("s1", a) == si.row_key("s1", b)
    assert si.row_key("s1", a) != si.row_key("s1", c)
    assert si.row_key("s1", a) != si.row_key("s2", a)


def test_seen_roundtrip():
    home = tempfile.mkdtemp(prefix="ls-seen-")
    orig = si._seen_path
    si._seen_path = lambda: pathlib.Path(home) / si.SEEN_FILE  # type: ignore
    try:
        assert si.load_seen_keys() == set()
        si.save_seen_keys({"k1", "k2"})
        got = si.load_seen_keys()
        assert got == {"k1", "k2"}, got
        # 再存一次（合并语义由调用方保证，这里只验证覆盖写）
        si.save_seen_keys({"k3"})
        assert si.load_seen_keys() == {"k3"}
    finally:
        si._seen_path = orig


def test_seen_survives_bad_file():
    home = tempfile.mkdtemp(prefix="ls-seen-bad-")
    p = pathlib.Path(home) / si.SEEN_FILE
    p.write_text("{not-json", encoding="utf-8")
    orig = si._seen_path
    si._seen_path = lambda: p  # type: ignore
    try:
        assert si.load_seen_keys() == set()
    finally:
        si._seen_path = orig


def test_seen_cap_keeps_recent():
    home = tempfile.mkdtemp(prefix="ls-seen-cap-")
    orig = si._seen_path
    si._seen_path = lambda: pathlib.Path(home) / si.SEEN_FILE  # type: ignore
    old_cap = si.SEEN_CAP
    si.SEEN_CAP = 5
    try:
        si.save_seen_keys({f"k{i}" for i in range(20)})
        got = si.load_seen_keys()
        assert len(got) <= 5, got
    finally:
        si.SEEN_CAP = old_cap
        si._seen_path = orig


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