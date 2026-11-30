# -*- coding: utf-8 -*-
"""npm granular token 脱敏（本地不入库）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def test_npm_token_redacted():
    import core
    token = "npm_" + "p2P3IWBhqkRG2e5PZ6yGKRfm3NFAD42FoxZC"
    text = f"测试密钥 {token} 结束"
    out = core.redact(text)
    assert token not in out, out
    assert "[REDACTED:npm-token]" in out, out


def test_other_tokens_still_redacted():
    import core
    assert "sk-" not in core.redact("key sk-abcdefghijklmnopqrstuvwxyz1234 end").replace("key ", "").replace(" end", "") or "[REDACTED" in core.redact("key sk-abcdefghijklmnopqrstuvwxyz1234 end")
    assert "ghp_" not in core.redact("ghp_abcdefghijklmnopqrstuvwxyz1234")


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
