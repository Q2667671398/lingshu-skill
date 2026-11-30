# -*- coding: utf-8 -*-
"""#43 abstract / #52 seed / #53 loops（本地不入库）。

契约：
  · 没配模型时 abstract **不造假**（返回 reason，不改数据）；
  · seed 产出的记忆 kind 必须是 seed（remember 会归一，需改回）；
  · loops 连边幂等（跑两次不重复加边）。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  合并命名空间
import memory_extras as mx  # noqa: E402


def test_abstract_refuses_without_model(monkeypatch=None):
    import core
    orig = core.load_config
    core.load_config = lambda: {}  # type: ignore
    try:
        r = mx.stamp_abstract(limit=3)
        assert r["done"] == 0 and "summary" in r.get("reason", ""), r
    finally:
        core.load_config = orig


def test_seed_creates_kind_seed():
    calls = {}

    def fake_remember(text, **kw):
        calls["text"] = text
        return ({"id": "m_seed1"}, "created")

    recs = [{"id": "m_seed1", "kind": "fact", "text": "x"}]
    orig = (brain.remember, brain.load_persona, brain.load_all, brain.save_all)
    brain.remember = fake_remember  # type: ignore
    brain.load_persona = lambda: {"traits": {"好奇": 80, "温和": 60}, "drives": {"求知": 70}}  # type: ignore
    brain.load_all = lambda: list(recs)  # type: ignore
    brain.save_all = lambda rows: calls.setdefault("saved", rows)  # type: ignore
    try:
        r = mx.make_seed("测试代")
        assert r and r["id"] == "m_seed1", r
        assert "演化底色" in calls["text"], calls
        saved = calls.get("saved") or []
        assert saved and saved[0]["kind"] == "seed", saved
        assert saved[0].get("seed_label") == "测试代", saved
    finally:
        brain.remember, brain.load_persona, brain.load_all, brain.save_all = orig


def test_seed_none_when_persona_empty():
    orig = brain.load_persona
    brain.load_persona = lambda: {}  # type: ignore
    try:
        assert mx.make_seed("x") is None
    finally:
        brain.load_persona = orig


def test_loops_idempotent():
    recs = [
        {"id": "a", "kind": "mistake", "layer": "hippo", "text": "为了功能牺牲缓存命中率，后来出问题"},
        {"id": "b", "kind": "mistake", "layer": "hippo", "text": "为了功能牺牲缓存命中率，又踩一次"},
    ]
    saved = {"rows": None}
    orig = (brain.load_all, brain.save_all)
    brain.load_all = lambda: [dict(x) for x in recs]  # type: ignore
    brain.save_all = lambda rows: saved.__setitem__("rows", rows)  # type: ignore
    try:
        r1 = mx.build_loops(min_overlap=2, limit=10)
        assert r1["pairs"] >= 1 and r1["edges"] >= 1, r1
        # 第二次：把上一次的结果当作库现状（模拟幂等）
        first = saved["rows"] or []
        brain.load_all = lambda: [dict(x) for x in first]  # type: ignore
        r2 = mx.build_loops(min_overlap=2, limit=10)
        assert r2["edges"] == 0, r2
    finally:
        brain.load_all, brain.save_all = orig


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