# -*- coding: utf-8 -*-
"""reranker 熔断（do-later #4，本地不入库）。

契约：
  · 失败后进入冷却，冷却期内**不再发起网络调用**（这是省 3s 等待的关键）；
  · 冷却期过（或 fail_cooldown_sec=0）会重试；
  · 未熔断时正常解析 scores / results 两种响应。
"""
from __future__ import annotations

import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import core  # noqa: E402


class _Resp:
    def __init__(self, body: bytes):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_breaker_skips_network_after_failure():
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise OSError("connection refused")

    orig = (core._rerank_cfg, core.urllib.request.urlopen if hasattr(core, "urllib") else None)
    core._rerank_cfg = lambda: {"url": "http://127.0.0.1:9/x", "model": "m", "top_n": 3,
                                "timeout_sec": 1, "fail_cooldown_sec": 60}  # type: ignore
    core._rerank_fail_until = 0.0
    import urllib.request
    old_open = urllib.request.urlopen
    urllib.request.urlopen = boom  # type: ignore
    try:
        assert core.rerank_docs("q", ["a"]) is None
        assert calls["n"] == 1, calls
        # 熔断期内：不再调用网络
        t0 = time.time()
        assert core.rerank_docs("q", ["a"]) is None
        assert calls["n"] == 1, calls
        assert time.time() - t0 < 0.5
    finally:
        urllib.request.urlopen = old_open  # type: ignore
        core._rerank_fail_until = 0.0


def test_retries_when_cooldown_zero():
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise OSError("x")

    core._rerank_cfg = lambda: {"url": "http://x", "model": "m", "top_n": 3,  # type: ignore
                                "timeout_sec": 1, "fail_cooldown_sec": 0}
    core._rerank_fail_until = 0.0
    import urllib.request
    old_open = urllib.request.urlopen
    urllib.request.urlopen = boom  # type: ignore
    try:
        core.rerank_docs("q", ["a"])
        core.rerank_docs("q", ["a"])
        assert calls["n"] == 2, calls
    finally:
        urllib.request.urlopen = old_open  # type: ignore
        core._rerank_fail_until = 0.0


def test_parses_scores_when_healthy():
    core._rerank_cfg = lambda: {"url": "http://x", "model": "m", "top_n": 3,  # type: ignore
                                "timeout_sec": 1, "fail_cooldown_sec": 60}
    core._rerank_fail_until = 0.0
    import json
    import urllib.request
    old_open = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: _Resp(json.dumps({"scores": [0.2, 0.9]}).encode())  # type: ignore
    try:
        pairs = core.rerank_docs("q", ["a", "b"])
        assert pairs and pairs[0][0] == 1, pairs
    finally:
        urllib.request.urlopen = old_open  # type: ignore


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