# -*- coding: utf-8 -*-
"""P6 只读缺陷修复回归（#22/#23，本地不入库）。

#22: 强制只读不可被面板写请求自愈
#23: read_jsonl 只读环境读路径不写盘 + 并发时跳过覆盖
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def test_forced_readonly_flag():
    """显式强制只读时 READONLY_FORCED=True，自动降级时 False。"""
    import core
    old = os.environ.get("BRAIN_MEMORY_READONLY")
    try:
        os.environ["BRAIN_MEMORY_READONLY"] = "1"
        core._resolve_readonly()
        assert core.READONLY is True and core.READONLY_FORCED is True
        os.environ["BRAIN_MEMORY_READONLY"] = "0"
        core._resolve_readonly()
        assert core.READONLY is False and core.READONLY_FORCED is False
    finally:
        if old is None:
            os.environ.pop("BRAIN_MEMORY_READONLY", None)
        else:
            os.environ["BRAIN_MEMORY_READONLY"] = old
        core._resolve_readonly()


def test_readonly_does_not_rewrite_on_bad_block():
    """只读环境下读含坏块的 jsonl，不写 .corrupt、不改原文件。"""
    import core
    td = pathlib.Path(tempfile.mkdtemp(prefix="ls-ro-"))
    p = td / "bad.jsonl"
    original = '{"ok": 1}\nBROKEN{BROKEN\n'
    p.write_text(original, encoding="utf-8")
    old_ro, old_home = core.READONLY, core.HOME
    try:
        core.READONLY = True
        out = core.read_jsonl(p)
        assert len(out) == 1 and out[0].get("ok") == 1, out
        assert p.read_text(encoding="utf-8") == original, "只读环境原文件被改写"
        assert not (td / "bad.jsonl.corrupt").exists(), "只读环境写了 .corrupt"
    finally:
        core.READONLY, core.HOME = old_ro, old_home


def test_writable_repairs_bad_block():
    """可写环境下坏块自愈：好记录保留、坏块进 .corrupt、原文件只剩好记录。"""
    import core
    td = pathlib.Path(tempfile.mkdtemp(prefix="ls-rw-"))
    p = td / "writable_bad.jsonl"   # 唯一文件名，避开 _corrupt_reported 的模块级去重
    p.write_text('{"ok": 1}\nBROKEN{BROKEN\n', encoding="utf-8")
    old_ro, old_home = core.READONLY, core.HOME
    try:
        core.READONLY = False
        out = core.read_jsonl(p)
        assert len(out) == 1 and out[0].get("ok") == 1, out
        assert (td / "writable_bad.jsonl.corrupt").exists(), "可写环境未写 .corrupt"
        assert "BROKEN" not in p.read_text(encoding="utf-8"), "原文件坏块未清除"
    finally:
        core.READONLY, core.HOME = old_ro, old_home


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
