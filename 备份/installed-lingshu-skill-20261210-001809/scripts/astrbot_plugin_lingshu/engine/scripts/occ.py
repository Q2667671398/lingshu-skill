#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OCC 结构情绪（do-later「M」，§14.2 已定：**6 类 + 预期违背拆正负两向**）。

为什么需要：现有情绪标签分不出"他答应了"和"他答应了却没做到"——
后者才是用户真有感受的时刻。OCC 把"期望落空/期望没落空"当成独立事件。

6 类（决定版）：
    失望 disappointment  —— 承诺/期望 + 未达成（**负向**预期违背）
    释然 relief          —— 担心/害怕 + 没发生（**正向**预期违背）
    满意 satisfaction    —— 努力/期待 + 达成
    感激 gratitude       —— 对方付出 + 超出预期
    愤怒 anger           —— 被损害/被违背 + 归因他人
    焦虑 fear            —— 未来不确定 + 可能损失

设计：规则版（零依赖、可解释、可测）。不追求覆盖全部语气，只保证**这几类一出现就能被认出来**。
"""
from __future__ import annotations

import re

# 每类：必须命中的"事件线索" + 一个"对象/方向线索"（可选），rule = 全部满足才算
RULES = {
    "失望": {
        "event": ("答应", "承诺", "保证", "说好", "约好", "应该", "本来要", "预期"),
        "negate": ("没", "未", "没有", "做不到", "放了鸽子", "反悔", "又拖", "落空", "泡汤"),
    },
    "释然": {
        "event": ("担心", "害怕", "怕", "提心吊胆", "以为要", "差点"),
        "negate": ("没事", "没发生", "没出", "还好", "幸好", "虚惊", "过去了", "没有坏"),
    },
    "满意": {
        "event": ("完成", "做完了", "达成", "上线了", "搞定", "通过", "跑通", "修好"),
        "negate": ("终于", "如期", "比预期", "顺利", "不错", "符合"),
    },
    "感激": {
        "event": ("帮我", "多亏", "谢谢", "感谢", "麻烦你", "亏得"),
        "negate": ("不然", "否则", "特意", "专门", "还特意", "省了"),
    },
    "愤怒": {
        "event": ("骗", "坑", "违约", "毁约", "背刺", "甩锅", "篡改", "偷偷"),
        "negate": ("太过分", "凭什么", "受不了", "气死", "离谱", "居然"),
    },
    "焦虑": {
        "event": ("万一", "可能", "风险", "不确定", "担心会", "怕会", "要是"),
        "negate": ("崩", "挂", "丢", "来不及", "回滚不了", "出问题", "出事"),
    },
}

# 预期违背的方向（拆两向的关键）：负向 = 失望/愤怒；正向 = 释然/满意
DIRECTION = {"失望": "neg", "释然": "pos", "满意": "pos", "感激": "pos",
             "愤怒": "neg", "焦虑": "neg"}

_CLEAN = re.compile(r"\s+")


def label(text: str) -> dict:
    """返回 {occ, direction, confidence, cues}；识别不出返回 occ=""。"""
    t = _CLEAN.sub(" ", str(text or ""))
    if not t:
        return {"occ": "", "direction": "", "confidence": 0.0, "cues": []}
    best = None
    for name, rule in RULES.items():
        ev = [c for c in rule["event"] if c in t]
        ng = [c for c in rule["negate"] if c in t]
        if not ev or not ng:
            continue
        # 两类线索都命中才算；置信度按命中数（最多 1.0）
        conf = min(1.0, 0.45 + 0.15 * (len(ev) + len(ng)))
        if best is None or conf > best["confidence"]:
            best = {"occ": name, "direction": DIRECTION.get(name, ""),
                    "confidence": round(conf, 3), "cues": (ev + ng)[:4]}
    return best or {"occ": "", "direction": "", "confidence": 0.0, "cues": []}


def expected_violation(text: str) -> dict:
    """只看"预期违背"这一族：负向（失望）还是正向（释然）。"""
    d = label(text)
    if d["occ"] in ("失望", "释然"):
        return {"violated": True, "direction": d["direction"], "occ": d["occ"],
                "confidence": d["confidence"]}
    return {"violated": False, "direction": "", "occ": d["occ"],
            "confidence": d["confidence"]}


def render(d: dict) -> str:
    if not d.get("occ"):
        return "（没识别出 OCC 类情绪）"
    arrow = {"pos": "正向", "neg": "负向"}.get(d.get("direction", ""), "")
    return f"OCC：{d['occ']}{('（' + arrow + '预期违背）') if d['occ'] in ('失望', '释然') else ''}" \
           f"  置信度 {d['confidence']}  线索 {d['cues']}"


def run(args) -> int:
    action = getattr(args, "occ_action", None) or "label"
    text = getattr(args, "text", "") or ""
    if action == "apply":
        for line in render_apply(apply_emotion(
                text, importance=float(getattr(args, "importance", 0.6) or 0.6),
                dry_run=bool(getattr(args, "dry_run", False)))):
            print(line)
        return 0
    if action == "violation":
        print(render(expected_violation(text)) if expected_violation(text)["occ"]
              else "（没有预期违背）")
        return 0
    print(render(label(text)))
    return 0

# ---------------------------------------------------------------- 联动七情六欲

# OCC → 灵枢七情（组 + 具体情绪）；polarity 给 emotion_evaluate 用
EMOTION_MAP = {
    "失望": ("哀", "失落", "negative"),
    "释然": ("静", "平静", "positive"),
    "满意": ("喜", "满足", "positive"),
    "感激": ("爱", "感动", "positive"),
    "愤怒": ("怒", "生气", "negative"),
    "焦虑": ("惧", "焦虑", "negative"),
}

# OCC → 六欲增减（正=满足/上调，负=受挫/下调）
DESIRE_DELTA = {
    "失望": {"成就欲": -8.0, "连接欲": -2.0},
    "释然": {"安全欲": 10.0},
    "满意": {"成就欲": 10.0},
    "感激": {"连接欲": 12.0},
    "愤怒": {"连接欲": -6.0, "掌控欲": -3.0},
    "焦虑": {"安全欲": -10.0},
}


def to_emotion(occ_name: str) -> dict:
    """OCC 类 → 七情三元组（组/具体情绪/极性）。"""
    g = EMOTION_MAP.get(str(occ_name or ""))
    if not g:
        return {"group": "", "emotion": "", "polarity": ""}
    return {"group": g[0], "emotion": g[1], "polarity": g[2]}


def to_desires(occ_name: str) -> dict:
    """OCC 类 → 六欲增减。"""
    return dict(DESIRE_DELTA.get(str(occ_name or ""), {}))


def apply_emotion(text: str, importance: float = 0.6, dry_run: bool = False) -> dict:
    """识别 OCC 并落到灵枢的情绪/欲望上（这就是"联动"）。

    - 情绪：走 `emotion_evaluate(event, polarity, importance, why)`，why 里带 OCC 标签便于追溯；
    - 欲望：走 `desire_nudge(changes)` 增减六欲。
    dry_run 只算不改。识别不出 OCC 时不动任何状态（不瞎记情绪）。
    """
    import brain
    d = label(text)
    occ_name = d.get("occ") or ""
    if not occ_name:
        return {"ok": False, "reason": "没识别出 OCC 情绪，不改状态", "occ": d}
    emo = to_emotion(occ_name)
    delta = to_desires(occ_name)
    out = {"ok": True, "occ": occ_name, "direction": d.get("direction"),
           "emotion": emo, "desires": delta, "dry_run": dry_run}
    if dry_run:
        return out
    try:
        out["emotion_result"] = brain.emotion_evaluate(
            text, polarity=emo["polarity"], importance=float(importance),
            why=f"OCC:{occ_name}")
    except Exception as exc:  # noqa: BLE001
        out["emotion_error"] = str(exc)[:120]
    if delta:
        try:
            out["desire_result"] = brain.desire_nudge(delta)
        except Exception as exc:  # noqa: BLE001
            out["desire_error"] = str(exc)[:120]
    return out


def render_apply(r: dict) -> list:
    if not r.get("ok"):
        return [f"跳过：{r.get('reason')}（OCC={r.get('occ', {}).get('occ') or '无'}）"]
    emo = r.get("emotion") or {}
    lines = [f"OCC {r['occ']}（{r.get('direction') or '—'}）→ 七情「{emo.get('group')}·{emo.get('emotion')}」"]
    if r.get("desires"):
        lines.append("  六欲：" + "、".join(f"{k}{v:+.0f}" for k, v in r["desires"].items()))
    if r.get("dry_run"):
        lines.append("  （干跑，未改动状态）")
    for k in ("emotion_error", "desire_error"):
        if r.get(k):
            lines.append(f"  ⚠ {k}: {r[k]}")
    return lines
