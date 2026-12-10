#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记忆投递策略（#44 人格池分区 / #47 投递触发 / #50 寄生钩子 / #45 缓存守卫）。

统一在这里判"这条记忆该不该进上下文、要不要加权"，**只读**、纯函数、可单测。
四个特性共享一次选择逻辑（避免三次改同一个地方）。

配置（config 里全是可选键，缺省即默认）：
    persona_pool       默认 true    人格演化池（kind=seed/gap 或 tags 命中）默认不进任务上下文
    delivery_trigger   默认 false   记忆的 trigger 块命中当前上下文时加权
    delivery_hooks     默认 false   记忆的 hooks（写时预埋）命中当前上下文时加权
    prior_cooldown_sec 默认 300     同一 digest 的 prior 查询冷却（缓存守卫代理，见 §13.3）
"""
from __future__ import annotations

# 人格演化池：这些"不是任务知识，是灵枢自己的成长碎片"
PERSONA_KINDS = frozenset({"seed", "gap"})
PERSONA_TAGS = frozenset({"persona", "evolve", "self", "seed", "gap"})

# 自省类查询：只有这类才允许把人格局拉进上下文
SELF_CUES = ("我是谁", "自省", "人格", "成长", "灵枢自己", "你的感受", "你怎么想",
             "persona self", "演化", "回看自己")

TRIGGER_WEIGHT = 0.18      # 触发命中：最多 +18%（和相关性同量级但更弱）
HOOK_WEIGHT = 0.15         # 钩子命中：最多 +15%


def is_self_query(query: str) -> bool:
    q = str(query or "").lower()
    return any(c in q for c in SELF_CUES)


def is_persona_pool(m: dict) -> bool:
    """这条记忆属不属于"人格演化池"。"""
    if str(m.get("kind") or "") in PERSONA_KINDS:
        return True
    tags = {str(t).lower() for t in (m.get("tags") or [])}
    return bool(tags & PERSONA_TAGS)


def _terms(text: str) -> set:
    try:
        import brain
        return set(brain.terms(text))
    except Exception:
        return set(str(text or "").lower().split())


def trigger_match(m: dict, ctx_terms: set) -> float:
    """#47：记忆自带的 trigger 是否命中当前上下文（0~1）。"""
    tr = m.get("trigger")
    if not isinstance(tr, dict):
        return 0.0
    kinds = {str(x) for x in (tr.get("topic_kinds") or [])}
    words = {str(x) for x in (tr.get("terms") or [])}
    hit = 0
    if kinds & {str(t) for t in (m.get("tags") or [])}:
        hit += 1
    if words & ctx_terms:
        hit += 1
    base = float(tr.get("aggressiveness") or 0.5)
    if hit == 0:
        return 0.0
    return min(1.0, base * (1.0 + 0.5 * (hit - 1)))


def hook_match(m: dict, ctx_terms: set) -> float:
    """#50：写记忆时预埋的钩子（词法近似）是否命中（0~1）。"""
    hk = m.get("hooks")
    if not isinstance(hk, dict):
        return 0.0
    near = {str(x) for x in (hk.get("near") or [])}
    far = hk.get("far") if isinstance(hk.get("far"), dict) else {}
    far_terms = {str(x) for x in (far.get("terms") or [])}
    inter = (near | far_terms) & ctx_terms
    if not inter:
        return 0.0
    return min(1.0, len(inter) / max(1, len(near | far_terms) ** 0.5) / 3.0)


def decide(m: dict, ctx_terms: set, query: str, cfg: dict) -> tuple:
    """返回 (keep, factor, reason)。

    keep  —— False 表示"这条不该进任务上下文"（人格池且非自省查询）。
    factor—— 分数乘性因子（1.0 表示不加权）。
    """
    cfg = cfg or {}
    if cfg.get("persona_pool", True) and is_persona_pool(m) and not is_self_query(query):
        return False, 1.0, "persona-pool"
    factor = 1.0
    reason = ""
    if cfg.get("delivery_trigger"):
        t = trigger_match(m, ctx_terms)
        if t:
            factor *= (1.0 + TRIGGER_WEIGHT * t)
            reason = "trigger"
    if cfg.get("delivery_hooks"):
        h = hook_match(m, ctx_terms)
        if h:
            factor *= (1.0 + HOOK_WEIGHT * h)
            reason = (reason + "+hooks") if reason else "hooks"
    return True, factor, reason


def attach_hooks(text: str, kind: str, topic: str = "") -> dict:
    """写记忆时生成钩子（只对 mistake/insight 有意义：它们最容易"重复踩坑"）。"""
    if str(kind or "") not in ("mistake", "insight"):
        return {}
    t = _terms(text)
    # 近钩：文本里较长的词（更像具体对象）；远钩：话题 + 同样的词（跨会话匹配）
    near = sorted({x for x in t if len(x) >= 2}, key=len, reverse=True)[:6]
    return {"near": near, "far": {"topic": str(topic or ""), "terms": near[:4]}}