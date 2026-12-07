# -*- coding: utf-8 -*-
"""缺口记忆（#51，本地不入库）。

契约：
  · add 后 kind 必须被改回 gap（remember 会归一成 fact，这坑真实存在）；
  · maturity 只在 age 时涨、有上限；不到 min_days 不动；
  · surface 只返回过阈值的；close 后 list 不再列它（原文仍在）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile


def _fresh():
    """每个用例独立 HOME，避免污染真实库。"""
    home = tempfile.mkdtemp(prefix="ls-gap-")
    for k, v in list(os.environ.items()):
        if k in ("BRAIN_MEMORY_HOME",):
            del os.environ[k]
    os.environ["BRAIN_MEMORY_HOME"] = home
    for m in ("gap_memory", "memory", "core", "brain", "cli", "persona", "emotion", "dream"):
        sys.modules.pop(m, None)
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "scripts"))
    import gap_memory
    return gap_memory


def test_add_sets_kind_and_fields():
    gm = _fresh()
    mid = gm.add("注入包超预算怎么无损丢", unsolved_branch="只能整段丢",
                 reject_reason="当时只兜底总量", latent_potential="有优先级评分后",
                 maturity=0.2)
    rows = [m for m in gm.memory.load_all() if m.get("id") == mid]
    assert rows, mid
    r = rows[0]
    assert r["kind"] == "gap", r
    assert r["unsolved_branch"] == "只能整段丢", r
    assert abs(float(r["maturity"]) - 0.2) < 1e-6, r
    assert r.get("gap_open") is True, r


def test_list_and_surface_threshold():
    gm = _fresh()
    gm.add("低成熟", maturity=0.1)
    gm.add("高成熟", maturity=0.8)
    assert len(gm.list_gaps()) == 2
    s = gm.surface(0.6)
    assert len(s) == 1 and "高成熟" in s[0]["text"], s


def test_age_respects_min_days_and_cap():
    gm = _fresh()
    mid = gm.add("久置的坑", maturity=0.1)
    # min_days 很大 → 不动
    r0 = gm.age(bump=0.2, min_days=9999)
    assert r0["aged"] == 0, r0
    # min_days=0 → 涨，但不超过 cap
    r1 = gm.age(bump=0.2, min_days=0, cap=0.9)
    assert r1["aged"] == 1, r1
    cur = [m for m in gm.memory.load_all() if m.get("id") == mid][0]
    assert abs(float(cur["maturity"]) - 0.3) < 1e-6, cur
    gm.age(bump=5.0, min_days=0, cap=0.9)
    cur = [m for m in gm.memory.load_all() if m.get("id") == mid][0]
    assert float(cur["maturity"]) <= 0.9 + 1e-9, cur


def test_close_hides_from_list():
    gm = _fresh()
    mid = gm.add("会被解决的坑", maturity=0.2)
    assert gm.close(mid, how="做完了")
    assert all(m.get("id") != mid for m in gm.list_gaps())
    # 原文仍可查（不删）
    assert any(m.get("id") == mid for m in gm.list_gaps(include_closed=True))


def test_render_contains_fields():
    gm = _fresh()
    gm.add("渲染测试", unsolved_branch="卡点A", latent_potential="条件B", maturity=0.3)
    txt = "\n".join(gm.render(gm.list_gaps()))
    assert "卡点A" in txt and "条件B" in txt, txt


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