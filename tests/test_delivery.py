# -*- coding: utf-8 -*-
"""记忆投递策略 (#44/#47/#50/#45)（本地不入库）。

契约：
  · 人格池（kind=seed/gap 或 tags 命中）默认**不进任务上下文**；自省类查询才放行；
  · trigger/hooks 命中才加权，未命中 factor=1.0（不能凭空加）；
  · 配置关掉时一律放行、不加权（fail-open）；
  · attach_hooks 只对 mistake/insight 产字段。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  合并命名空间
import delivery as dl  # noqa: E402


def test_persona_pool_excluded_from_task_context():
    m = {"kind": "seed", "text": "[种子] 好奇80", "tags": ["seed"]}
    keep, fac, why = dl.decide(m, set(), "修一下注入预算", {})
    assert keep is False and why == "persona-pool", (keep, fac, why)


def test_persona_pool_allowed_for_self_query():
    m = {"kind": "seed", "text": "[种子] 好奇80", "tags": ["seed"]}
    keep, _, _ = dl.decide(m, set(), "回看自己的人格演化", {})
    assert keep is True, keep


def test_persona_pool_can_be_disabled():
    m = {"kind": "gap", "text": "缺口", "tags": ["gap"]}
    keep, _, _ = dl.decide(m, set(), "任务", {"persona_pool": False})
    assert keep is True, keep


def test_trigger_boosts_only_on_match():
    # 注意：tags 故意**不带** topic_kinds 里的词，才能测到"未命中不加权"
    m = {"kind": "fact", "text": "旧的架构决定", "tags": ["历史"],
         "trigger": {"topic_kinds": ["架构"], "terms": ["缓存"], "aggressiveness": 0.5}}
    _k, fac_hit, why = dl.decide(m, set(), "任务", {"delivery_trigger": True})
    # 未命中任何上下文词/标签 → 不加权
    assert fac_hit == 1.0 and why == "", (fac_hit, why)
    m2 = dict(m, tags=["架构"])
    _k2, fac2, why2 = dl.decide(m2, {"架构"}, "任务", {"delivery_trigger": True})
    assert fac2 > 1.0 and why2 == "trigger", (fac2, why2)


def test_hooks_boost_only_on_overlap():
    m = {"kind": "mistake", "text": "为了功能牺牲缓存",
         "hooks": {"near": ["缓存", "功能"], "far": {"terms": ["取舍"]}}}
    _k, fac0, _ = dl.decide(m, {"无关"}, "任务", {"delivery_hooks": True})
    assert fac0 == 1.0, fac0
    _k2, fac1, why1 = dl.decide(m, {"缓存"}, "任务", {"delivery_hooks": True})
    assert fac1 > 1.0 and "hooks" in why1, (fac1, why1)


def test_attach_hooks_only_for_mistake_insight():
    assert dl.attach_hooks("为了功能牺牲缓存命中率", "fact") == {}
    hk = dl.attach_hooks("为了功能牺牲缓存命中率", "mistake")
    assert hk and hk["near"], hk
    assert isinstance(hk.get("far"), dict), hk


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