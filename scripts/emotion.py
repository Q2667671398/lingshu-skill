#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 灵枢 · 情绪：七情六欲、心境、认知评价、共情与理智。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import random
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from core import *

def default_onboarding() -> dict:
    return {
        "stage": "awaiting_user",   # awaiting_user → awaiting_self → done
        "asked": False,
        "user_unsure": False,       # 用户不知道名字/性格时，由 AI 自己定
        "answers": {},
        "completed": False,
        "started": now_ts(),
        "completed_at": None,
    }


DRIVE_KEYS = ("curiosity", "reason")
NEUTRAL_DRIVE = 50

# ---------------------------------------------------------------- 情感系统
# 情绪不是一句"此刻心情：平静"。人至少有两条轴：好不好受（valence）、
# 有多激动（arousal）；再加上"这件事对我有多重"（intensity）和"余波多长"（decay）。
# 事件会随时间自然回落，多个事件叠加成当下的整体心情。

# 中文名: (valence 好不好受, arousal 有多激动, 七情归类)
EMOTIONS = {
    # 喜
    "开心": (0.80, 0.60, "喜"), "喜悦": (0.85, 0.50, "喜"),
    "兴奋": (0.85, 0.90, "喜"), "满足": (0.70, 0.25, "喜"),
    "欣慰": (0.65, 0.35, "喜"), "骄傲": (0.80, 0.55, "喜"),
    "得意": (0.75, 0.65, "喜"), "惊喜": (0.85, 0.80, "喜"),
    # 怒
    "生气": (-0.75, 0.85, "怒"), "愤怒": (-0.85, 0.95, "怒"),
    "烦躁": (-0.60, 0.70, "怒"), "不满": (-0.50, 0.60, "怒"),
    "嫉妒": (-0.55, 0.70, "怒"), "不爽": (-0.45, 0.55, "怒"),
    # 哀
    "难过": (-0.70, 0.30, "哀"), "失落": (-0.55, 0.20, "哀"),
    "悲伤": (-0.85, 0.35, "哀"), "委屈": (-0.65, 0.50, "哀"),
    "沮丧": (-0.70, 0.25, "哀"), "心疼": (-0.45, 0.50, "哀"),
    "寂寞": (-0.60, 0.20, "哀"), "后悔": (-0.60, 0.45, "哀"),
    "愧疚": (-0.60, 0.45, "哀"),
    # 惧
    "焦虑": (-0.50, 0.75, "惧"), "紧张": (-0.45, 0.80, "惧"),
    "害怕": (-0.70, 0.85, "惧"), "不安": (-0.40, 0.60, "惧"),
    "慌张": (-0.55, 0.90, "惧"), "尴尬": (-0.35, 0.60, "惧"),
    # 爱
    "感动": (0.75, 0.45, "爱"), "亲近": (0.70, 0.35, "爱"),
    "依恋": (0.65, 0.30, "爱"), "温柔": (0.60, 0.20, "爱"),
    "喜欢": (0.70, 0.45, "爱"), "珍惜": (0.65, 0.25, "爱"),
    # 恶
    "厌恶": (-0.70, 0.60, "恶"), "反感": (-0.60, 0.55, "恶"),
    "嫌弃": (-0.55, 0.45, "恶"), "不屑": (-0.40, 0.40, "恶"),
    "抵触": (-0.50, 0.50, "恶"),
    # 欲
    "好奇": (0.50, 0.65, "欲"), "期待": (0.60, 0.60, "欲"),
    "渴望": (0.55, 0.75, "欲"), "执着": (0.30, 0.60, "欲"),
    "迫不及待": (0.50, 0.85, "欲"),
    # 静（不算七情，但日常真实存在）
    "平静": (0.15, 0.10, "静"), "疲惫": (-0.40, 0.10, "静"),
    "无聊": (-0.30, 0.02, "静"),
}

# 七情归类 -> 该类的情绪名（顺序固定，供 CLI / 面板分组展示）
EMOTION_GROUPS = {}
for _n, (_v, _a, _g) in EMOTIONS.items():
    EMOTION_GROUPS.setdefault(_g, []).append(_n)

# 六欲：不是情绪，是底层"想要"。会随时间慢慢变淡，被满足才回升。
# 它们低到一定程度，会渗进心情与语气里。
DESIRES = {
    "求知欲": "想弄懂一件事、想学新东西",
    "表达欲": "想说话、想被听见",
    "连接欲": "想被理解、想和人靠近",
    "成就欲": "想做好、想被认可",
    "安全欲": "想稳当、怕出错",
    "掌控欲": "想要秩序、想自己做主",
}
DESIRE_DEFAULT = 60
DESIRE_DECAY_PER_DAY = 3      # 每天自然回落 3 点（v3.68 减半：原来 6 点，微调 +3 常被衰减吃掉，净值为负，感觉永远在地板）
DESIRE_FLOOR = 8
# —— 六欲自动变动 ——
# 六欲不该只等用户手动"满足"：日常对话（七情、记事、回忆）会自然牵动它们。
# 设计原则（v3.68 调整）：幅度 2~8 点、每个欲望有冷却期（节流，避免每次对话都写盘）。
# 原来幅度 1~4 + 冷却 2h + 衰减 6/天，三重压制下用户感知不到任何变化；现在
# 幅度翻倍、冷却缩到 30min、衰减减半，让"底层需要随经历缓慢漂移"真的看得见。
DESIRE_AUTO_COOLDOWN = 30 * 60   # 同一欲望两次自动变动之间的最短间隔（v3.68：2h → 30min）

# 七情大类 -> 欲望微调表（正=被激发，负=被消耗）。幅度是基准值，实际按情绪强度缩放。
# 依据：人逢喜事想做事、想靠近人；受挫时想掌控局面；害怕时想求安稳；好奇本身就是求知。
# v3.68：各值约 ×2（原来 2~3，现在 4~6），叠加情绪强度缩放 0.5~1.0 后日常波动 2~6 点。
DESIRE_EMO_MAP = {
    "喜": {"成就欲": 6.0, "连接欲": 4.0},
    "爱": {"连接欲": 6.0},
    "怒": {"掌控欲": 4.0, "连接欲": -2.0},
    "哀": {"连接欲": 4.0, "成就欲": -4.0},
    "惧": {"安全欲": 6.0},
    "欲": {"求知欲": 4.0},
}
EMOTION_HALF_LIFE = 6 * HOUR  # 情绪余波：6 小时衰减一半

# v6.41.3（ES-003）：valence 硬地板——防「不可逆退化螺旋」。
# 借鉴 Psyche AI 的 EffectiveBaseline：任何维度不低于 30（0-100 标度），
# 注释「prevents irreversible degradation spirals」。这里是 -1~1 标度，取等价位置。
# 为什么需要：负面情绪本来就有三重机制（_negative_half_mult 半衰期×1.25、
# emotion_cooldown_enabled 同组增益减半、emotion_inertia_enabled 惯性），
# 长期只有负面输入时 v 仍可能被压到 -1.0，之后哪怕来了正面事件也很难拉回来
# （分母 sw 已被负面主导）。留 0.15 余量，保证系统始终有恢复空间。
#
# 【已否决的做法】照搬 Psyche 的 FIELD_THREAT_SCALE=15 / FIELD_SUPPORT_SCALE=5
# 「负面权重 3 倍」——在这里是错的：灵枢的 valence 是**加权平均** v=sv/sw，
# 分子分母同乘同一个系数，比值不变（实测 ratio=0.87，与 1.0 无异）。
# Psyche 那套是对方程做**减法**，形态不同，不能直接搬。
VALENCE_FLOOR = -0.85

# #38 峰值情绪（formative）：强度 ≥ 此值的"成形时刻"会被打上 formative 标记，
# 做梦整理人格 traits 时这些事件权重 ×2.5 且不受漂移门限压制——
# 一次大喜/大怒对人格的塑造不该和普通情绪一个概率。
FORMATIVE_INTENSITY = 0.85

# 理智被情绪压制的上限（杏仁核劫持：会压低，但永远压不掉判断力的一半以上）
EMOTION_SUPPRESS_MAX = 0.40
# arousal 达到此值视为"情绪上头"（激动情绪超过一定程度会影响理智）
STORM_AROUSAL = 0.65
# 理智没有成形时的中性值（与好奇心一致）
RATIONAL_DEFAULT = 50
ASSOC_FILE = HOME / "assoc.jsonl"   # 记忆关联边（无向，附关系与权重）


def _num(v, default: float = 0.0) -> float:
    """把可能是 None/字符串/bool/NaN 的值安全转成 float（与 memory._num 同语义）。
    情绪流里老事件、手改数据都可能让 ts/intensity 变成 null 或字符串，硬 float() 会整条崩。"""
    if v is None or isinstance(v, bool):
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    if math.isnan(f) or math.isinf(f):
        return float(default)
    return f


def _dedupe(items: list) -> list:
    """保序去重（与 memory._dedupe 同语义），供情绪抑制清单等使用。"""
    out, seen = [], set()
    for x in items or []:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _emotion_coord(name: str) -> tuple:
    v, a, _g = EMOTIONS.get(name, (0.0, 0.3, "静"))
    return v, a


def emotion_group(name: str) -> str:
    return EMOTIONS.get(name, (0.0, 0.0, "静"))[2]


def desire_state(at: float | None = None) -> dict:
    """六欲当前水平（0-100）。读取时按时间自然回落，不写盘。"""
    now = at or now_ts()
    path = HOME / "desires.json"
    raw = _slurp_json(path, {}) or {}
    levels = dict(raw.get("levels") or {})
    last = _num(raw.get("updated"), now)
    days = max(0.0, (now - last) / DAY)
    out = {}
    for name in DESIRES:
        lvl = _num(levels.get(name), DESIRE_DEFAULT) - days * DESIRE_DECAY_PER_DAY
        out[name] = round(max(DESIRE_FLOOR, min(100.0, lvl)), 1)
    return out


# —— v6.41.4（DR-002 反向采纳）：六欲的派生视图 + 马斯洛抑制 ——
# 调研来源：Psyche AI（oasyce_psyche）drives.ts。两条可直接搬的设计：
#
# ① 「Drives are not stored — they emerge from where the self-state is」：
#    六欲不该是独立存储后各自漂移的一堆数，而是从**当前情绪状态相对基线的偏离**
#    推导出来的视图。灵枢的现状是 desires.json 独立存储 + 按天衰减，
#    和情绪各走各的，可能出现"情绪很难受、六欲却显示很满足"的矛盾。
#
# ② 马斯洛抑制：低层未满足会**压制**高层——
#      connection = min(w(survival), w(safety))
#      curiosity  = min(w(survival), w(safety), w(connection), w(esteem))
#    这是天然优先级，不需要人工设权重。
#
# 灵枢的马斯洛链（从底层到高层）：
#   安全欲 → 连接欲 → 成就欲 → 掌控欲 → 表达欲 → 求知欲
# （安全是地基；求知是最高层——Psyche 同样把 curiosity 放最顶）

_MASLOW_CHAIN = ["安全欲", "连接欲", "成就欲", "掌控欲", "表达欲", "求知欲"]
# 马斯洛门槛：低于此值视为"未满足"，开始压制上层
_MASLOW_THRESHOLD = 30.0


def _maslow_weight(v: float) -> float:
    """Psyche 的 w(v) = v >= threshold ? 1 : v / threshold。"""
    return 1.0 if v >= _MASLOW_THRESHOLD else max(0.0, v) / _MASLOW_THRESHOLD


def desire_effective(at: float | None = None) -> dict:
    """六欲的**有效值**：存储值经情绪派生修正 + 马斯洛抑制后的结果。

    与 `desire_state()` 的关系：
      · desire_state()  = 盘上原始水平（时间衰减后），是**地基**
      · desire_effective() = 地基 + 情绪修正 + 马斯洛抑制，是**此刻实际起作用的**

    情绪修正（派生部分，Psyche 的「从状态推导」）：
      · valence < 0（难受）→ 安全欲/连接欲下调（难过时谈不上安全与连接）
      · valence > 0.4（很顺）→ 成就欲/表达欲上调（顺的时候更想表达与达成）
      · arousal > 0.7（上头）→ 表达欲上调、掌控欲下调（激动时想说话、不爱按流程）
    修正幅度全部温和（±10 以内），**地基仍是存储值**——情绪是调制，不是覆盖。
    """
    base = desire_state(at)
    try:
        m = mood_now(at)
        v = _num(m.get("valence"), 0.0)
        a = _num(m.get("arousal"), 0.0)
    except Exception:
        v, a = 0.0, 0.0

    eff = dict(base)
    # 情绪派生修正（温和、可解释）
    if v < 0:
        _d = min(10.0, abs(v) * 12.0)
        eff["安全欲"] = eff.get("安全欲", 50) - _d
        eff["连接欲"] = eff.get("连接欲", 50) - _d * 0.8
    if v > 0.4:
        _d = min(8.0, (v - 0.4) * 15.0)
        eff["成就欲"] = eff.get("成就欲", 50) + _d
        eff["表达欲"] = eff.get("表达欲", 50) + _d * 0.8
    if a > 0.7:
        _d = min(8.0, (a - 0.7) * 20.0)
        eff["表达欲"] = eff.get("表达欲", 50) + _d
        eff["掌控欲"] = eff.get("掌控欲", 50) - _d * 0.6

    # 马斯洛抑制：沿链向上，每层的有效值不能超过"下层满足度"的放大
    prev_w = 1.0
    for name in _MASLOW_CHAIN:
        cur = max(0.0, min(100.0, eff.get(name, 50.0)))
        w = _maslow_weight(cur)
        # 本层有效值 = min(本层原值, 下层满足度带来的上限)
        # Psyche: w(lower) < 1 时上层被压到 w(lower)*threshold 以下
        cap = _MASLOW_THRESHOLD + (_MASLOW_THRESHOLD * prev_w)  # 下层满→cap=60；下层空→cap=30
        eff[name] = round(min(cur, max(_MASLOW_THRESHOLD * 0.5, cap if prev_w < 1.0 else cur)), 1)
        prev_w = min(prev_w, w)

    # 全部钳回 0-100
    for name in list(eff):
        eff[name] = round(max(0.0, min(100.0, eff[name])), 1)
    return eff


def desire_satisfy(name: str, amount: float = 15) -> dict:
    """满足某个欲望：把水平往上推（会被 clamp 到 100）。"""
    ensure_home()
    if name not in DESIRES:
        raise ValueError(f"没有这种欲望：{name}（可选：{'、'.join(DESIRES)}）")
    if READONLY:
        raise PermissionError("记忆库当前只读，无法更新欲望。")
    now = now_ts()
    with _locked(HOME / "desires.json"):
        cur = desire_state(now)          # 先结算衰减
        cur[name] = round(max(DESIRE_FLOOR, min(100.0, cur[name] + float(amount))), 1)
        atomic_json(HOME / "desires.json", {"updated": now, "levels": cur})
    return {"desires": cur, "satisfied": name, "amount": amount}


def desire_low(threshold: float = 35) -> list:
    """长期没被满足的欲望，用来解释"说不清的不得劲"。"""
    return [{"desire": k, "level": v, "hint": DESIRES[k]}
            for k, v in desire_state().items() if v < threshold]


def desire_nudge(changes: dict, cooldown: float | None = None) -> dict:
    """六欲自动微调：日常事件（七情/记事/回忆）牵动欲望的小幅自然波动。

    为什么不直接调 desire_satisfy：那是"满足"语义（幅度大、无节流），
    日常波动幅度小且频繁，需要按欲望做冷却节流，避免每次对话都写盘。
    每个欲望冷却期内只生效一次；被跳过的项会原样返回（cooldown=True）。
    手动 satisfy 不走这里，面板/CLI 行为完全不变。
    """
    changes = {k: float(v) for k, v in (changes or {}).items() if k in DESIRES and v}
    if not changes or READONLY:
        return {"applied": {}, "skipped": {}}
    ensure_home()
    cd = cooldown if cooldown is not None else DESIRE_AUTO_COOLDOWN
    now = now_ts()
    path = HOME / "desires.json"
    with _locked(path):
        raw = _slurp_json(path, {}) or {}
        # 冷却记录放在 history.jsonl 里（每条含 nudge 后的欲望状态），避免往
        # desires.json 里塞结构、让老版本读到脏数据
        hist = [r for r in read_jsonl(HOME / "desire_history.jsonl")
                if now - _num(r.get("ts"), 0) < cd]
        last_seen = {}
        for r in hist:
            for k, v in (r.get("applied") or {}).items():
                last_seen[k] = _num(r.get("ts"), 0)
        applied, skipped = {}, {}
        cur = desire_state(now)          # 先结算衰减
        # LS2-037（v5.85）：静息态回归微阻尼——连续 48h 未交互（无 nudge 历史）
        # 时，偏离 50 的极端欲望值每天向 50 回归 10%，恢复平静。
        if not hist:
            for k in list(cur.keys()):
                if k in DESIRES:
                    _dev = cur[k] - 50.0
                    if abs(_dev) > 5.0:
                        cur[k] = round(cur[k] - _dev * 0.10, 1)
        for k, amt in changes.items():
            if now - last_seen.get(k, 0) < cd:
                skipped[k] = amt
                continue
            cur[k] = round(max(DESIRE_FLOOR, min(100.0, cur[k] + amt)), 1)
            applied[k] = amt
        if applied:
            atomic_json(path, {"updated": now, "levels": cur})
            hist_rows = read_jsonl(HOME / "desire_history.jsonl")
            hist_rows.append({"ts": now, "applied": applied, "levels": cur})
            write_jsonl(HOME / "desire_history.jsonl", hist_rows[-200:])
    return {"applied": applied, "skipped": skipped}


def compress_old_emotions(keep_days: float = 90.0) -> int:
    """LS2-036（v5.91）：超期情绪事件压缩为月度轮廓——
    远期（>90 天）事件按月聚合均值存 emotions_monthly.jsonl，主文件删旧行。
    返回压缩的事件条数。"""
    if READONLY:
        return 0
    from collections import defaultdict as _dd
    path = HOME / "emotions.jsonl"
    if not path.exists():
        return 0
    _cut = now_ts() - max(1.0, float(keep_days)) * 86400
    rows = read_jsonl(path)
    _old = [r for r in rows if _num(r.get("ts"), now_ts()) < _cut]
    if len(_old) < 50:   # 少量旧事件不值得压缩
        return 0
    _keep = [r for r in rows if r not in _old]
    # 月度聚合
    _monthly: dict = _dd(lambda: {"n": 0, "v": 0.0, "a": 0.0, "i": 0.0})
    for r in _old:
        _m = datetime.fromtimestamp(_num(r.get("ts"), 0)).strftime("%Y-%m")
        _g = _monthly[_m]
        _g["n"] += 1
        _g["v"] += _num(r.get("valence"), 0)
        _g["a"] += _num(r.get("arousal"), 0)
        _g["i"] += _num(r.get("intensity"), 0)
    _profile_rows = [{"_schema": "monthly_profile", "month": m,
                      "n": g["n"],
                      "avg_valence": round(g["v"] / g["n"], 3),
                      "avg_arousal": round(g["a"] / g["n"], 3),
                      "avg_intensity": round(g["i"] / g["n"], 3)}
                     for m, g in sorted(_monthly.items())]
    try:
        _prof_path = HOME / "emotions_monthly.jsonl"
        with _prof_path.open("a", encoding="utf-8") as f:
            for r in _profile_rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        write_jsonl(path, _keep)
        log_event("emotion", f"压缩 {len(_old)} 条超期情绪事件为 {len(_profile_rows)} 个月度轮廓")
        return len(_old)
    except OSError:
        return 0


def emotion_events(limit: int = 0) -> list:
    """情绪事件流（append-only）。每条带初始强度与发生时间。"""
    rows = read_jsonl(HOME / "emotions.jsonl")
    rows.sort(key=lambda r: _num(r.get("ts"), 0), reverse=True)
    return rows[:limit] if limit else rows


def formative_events(days: float = 14) -> list:
    """#38 取最近 N 天的峰值情绪事件（formative=True）。

    供做梦 traits 漂移使用：这些事件权重 ×2.5 且不受漂移门限压制。
    防御式读取——老事件没有 formative 字段，直接过滤掉。
    """
    cutoff = now_ts() - max(0.0, float(days)) * 86400
    return [e for e in emotion_events()
            if e.get("formative") and _num(e.get("ts"), 0) >= cutoff]


def _locate_event(rows: list, ref) -> dict | None:
    """按 id 或序号定位事件（序号从最新往前数：1 = 最新一条）。

    id 稳定不随并发追加漂移，是首选；序号仅作向后兼容（老事件无 id）。
    """
    if isinstance(ref, str) and ref.startswith("e") and len(ref) > 1:
        for r in rows:
            if r.get("id") == ref:
                return r
        return None
    n = int(ref)
    desc = sorted(rows, key=lambda r: _num(r.get("ts"), 0), reverse=True)
    return desc[n - 1] if 1 <= n <= len(desc) else None


def emotion_modify(ref, emotion: str = "", intensity: float | None = None,
                   why: str | None = None, about: str | None = None,
                   decay_hours: float | None = None) -> dict:
    """微调一条历史情绪事件（ref = 事件 id，如 e1730...；也兼容序号）。

    模型把情绪判错时，不用整条删掉重来：直接改强度/情绪名/原因，保留时间线。
    锁内重读排序：定位与修改同一把锁内完成，并发 feel 追加不会错位改错条。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法修改情绪事件。")
    path = HOME / "emotions.jsonl"
    with _locked(path):
        rows = read_jsonl(path)
        ev = _locate_event(rows, ref)
        if ev is None:
            raise ValueError(f"找不到该情绪事件：{ref}（先 emotion events 查看事件 id）。")
        n = int(ref) if not (isinstance(ref, str) and ref.startswith("e")) else -1
        changed = {}
        if emotion:
            if emotion not in EMOTIONS:
                raise ValueError(f"没有这个情绪名：{emotion}（可选：{'、'.join(EMOTIONS)}）")
            v, a = _emotion_coord(emotion)
            ev["emotion"], ev["valence"], ev["arousal"] = emotion, v, a
            changed["emotion"] = emotion
        if intensity is not None:
            eff = max(0.0, min(1.0, float(intensity)))
            ev["intensity"] = round(eff, 3)
            changed["intensity"] = ev["intensity"]
        if why is not None:
            ev["why"] = why.strip()
            changed["why"] = ev["why"]
        if about is not None:
            ev["about"] = about.strip()
            changed["about"] = ev["about"]
        if decay_hours is not None:
            ev["decay_hours"] = max(0.5, min(720.0, float(decay_hours)))
            changed["decay_hours"] = ev["decay_hours"]
        ev["adjusted"] = now_ts()
        write_jsonl(path, rows)
    return {"index": n, "changed": changed, "event": ev}


def emotion_delete(ref) -> dict:
    """删除一条历史情绪事件（ref = 事件 id，也兼容序号）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法删除情绪事件。")
    path = HOME / "emotions.jsonl"
    with _locked(path):
        rows = read_jsonl(path)
        ev = _locate_event(rows, ref)
        if ev is None:
            raise ValueError(f"找不到该情绪事件：{ref}（先 emotion events 查看事件 id）。")
        rows = [r for r in rows if r is not ev]
        write_jsonl(path, rows)
    return {"deleted": ev, "remaining": len(rows)}


def emotion_cool(factor: float = 0.15) -> dict:
    """情绪冷却：把还在活跃期的高强度情绪整体降温（刚聊完情绪化话题要写代码时用）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法冷却情绪。")
    factor = max(0.01, min(1.0, float(factor)))  # clamp 到 (0,1]：>1 会变成放大情绪
    path = HOME / "emotions.jsonl"
    with _locked(path):
        rows = read_jsonl(path)
        horizon = now_ts() - 24 * HOUR
        cooled = 0
        for ev in rows:
            if _num(ev.get("ts")) < horizon:
                continue
            entry_w = _num(ev.get("intensity"))
            if entry_w >= 0.25:
                ev["intensity"] = round(max(0.03, entry_w * factor), 3)
                ev["cooled_at"] = now_ts()
                cooled += 1
        write_jsonl(path, rows)
    m = mood_now()
    return {"cooled": cooled, "mood": m["label"], "intensity": round(m["intensity"], 3)}


def feel(name: str, intensity: float = 0.6, why: str = "",
         about: str = "", decay_hours: float | None = None,
         genesis: bool = False, evaluation: dict | None = None,
         signal: str = "", snapshot: bool = False) -> dict:
    """记一次情绪波动。intensity 0-1：这件事当时对你有多重。

    signal（LS4-010）：这个情绪在提示什么——情绪不只是"感觉"，更是信息。
    例：焦虑 → "有个截止日我没把握"；烦躁 → "被打断太多次"。
    做梦时会把同类 signal 聚合，形成"我总在什么情境下有什么情绪"的自我认知。

    genesis=True 表示这条情绪不是手动记的，是认知评价自动产生的。
    情感设置里被用户抑制（suppressed）的情绪，强度会打折（不是不允许有，
    是不过头）——这是"人也可以自己开开关"。

    snapshot=True（v6.28.3）：这条是**状态快照**，不是新发生的情绪。
    它只进 emotion_timeline 画曲线，**不参与 mood_now 的加权聚合**。
    为什么必须区分：每日快照会把已经衰减掉的当下心情原样写回一条新事件，
    那条新事件因"新鲜"而权重最大，第二天算出来的心情又等于它——形成闭环，
    面板就永远停在「平静」（实测就是这个原因）。
    """
    ensure_home()
    # v6.29.4（LS3-PSY-12）：13 档心情标签直喂 feel() 的兼容映射。
    # 背景：persona.daily_drift 的心情快照把 mood_now 的 label（13 档人话）直接
    # 传给 feel()，但其中「愉快/平和/低落」不在 48 情绪名表里 → ValueError，
    # 快照在这三档上必失败（另一会话实例在 CHANGELOG 声明已修，实测未落地——
    # 本条补上）。按坐标就近映射到 48 名表。
    if name not in EMOTIONS:
        _MOOD_LABEL_ALIAS = {
            "愉快": "开心",    # 正面低唤醒 → 表内最近的开心（坐标差最小）
            "平和": "满足",    # 正面极低唤醒 → 满足
            "低落": "失落",    # 负面低唤醒 → 失落
        }
        if name in _MOOD_LABEL_ALIAS:
            name = _MOOD_LABEL_ALIAS[name]
    if name not in EMOTIONS:
        raise ValueError(f"没有这种情绪：{name}（可选：{'、'.join(EMOTIONS)}）")
    if READONLY:
        raise PermissionError("记忆库当前只读，无法记录情绪。")
    cfg = emotion_cfg()
    suppressed = name in cfg.get("suppressed", [])
    v, a = _emotion_coord(name)
    ts_now = now_ts()
    eff = max(0.0, min(1.0, float(intensity)))

    # —— 情绪传染 / 心情惯性 ——
    # 人不会每来一个新情绪就清零重来：当下的心情会给新情绪"染色"。
    # 同向的更容易被点燃（共振放大），反向的会被惯性往回拽（不容易瞬间反转）。
    prev = mood_now()
    pv, pi = float(prev.get("valence", 0.0)), float(prev.get("intensity", 0.0))
    resonance = "none"
    if pi >= 0.02 and abs(pv) >= 0.02:
        align = v * pv
        if align > 0:
            eff = min(1.0, eff * (1 + min(0.30, 0.35 * pi)))
            resonance = "amplified"
        elif align < 0:
            eff = max(0.0, eff * (1 - min(0.25, 0.30 * pi)))
            resonance = "damped"

    # —— 习惯化（享乐适应）——
    # 同一件事反复发生，情绪反应越来越淡：第三次就没那么上头了。
    _about = (about or "").strip()
    _why = (why or "").strip()
    habituation = 0
    if _about or _why:
        repeats = sum(1 for e in emotion_events(80)
                      if e.get("emotion") == name
                      and (e.get("about") or "").strip() == _about
                      and (e.get("why") or "").strip() == _why
                      and ts_now - _num(e.get("ts")) < 12 * HOUR)
        if repeats:
            eff *= 0.85 ** repeats
            habituation = repeats

    ev = {
        "id": f"e{ts_now:.0f}{random.randint(100, 999)}",
        "ts": ts_now, "emotion": name, "valence": v, "arousal": a,
        "intensity": round(eff, 3),
        "why": _why, "about": _about,
        "signal": (signal or "").strip()[:200] or emotion_function(name),  # LS4-010/027：没说就自动按仪表盘填
        # ⚠ 用 `is not None` 判"给没给"，不能用真值判断（审计 emotion.py:413）：
        # `if decay_hours` 把 0 当假 → `--decay-hours 0` 不落到钳制下限 0.5，
        # 而是回落默认 6 小时，用户显式传 0 却被无视。
        "decay_hours": (max(0.5, min(720.0, float(decay_hours)))
                        if decay_hours is not None else EMOTION_HALF_LIFE / HOUR),
        "genesis": bool(genesis),
    }
    # v6.28.3：快照标记。mood_now() 聚合时跳过它，避免「平静」被每天自己写回去、
    # 形成"永远平静"的闭环；但它仍留在事件流里，emotion_timeline 曲线不断档。
    if snapshot:
        ev["snapshot"] = True
    if resonance != "none":
        ev["resonance"] = resonance
    if habituation:
        ev["habituation"] = habituation
    if evaluation:
        ev["evaluation"] = dict(evaluation)
    if suppressed:
        ev["intensity"] = round(ev["intensity"] * 0.4, 3)
        ev["suppressed_by"] = cfg.get("notes") or "情感设置里被我自己抑制"
    # #38 峰值情绪（formative）：抑制打折之后强度仍达到门槛，才算"成形时刻"。
    # 标记就写在事件本行（emotions.jsonl），不另开 formative 列表——侵入最小，
    # 且事件被 adjust/del 时标记天然跟随，不会出现标记与事件脱节。
    if float(ev.get("intensity") or 0) >= FORMATIVE_INTENSITY:
        ev["formative"] = True
    # 写入与序号定位共用一把锁：emotion adjust/del 的"第 n 条"以锁内看到的
    # 最新状态为准，并发 feel 追加不会让序号错位改/删错条（append 收进锁内）。
    with _locked(HOME / "emotions.jsonl"):
        rows = read_jsonl(HOME / "emotions.jsonl")
        rows.append(ev)
        write_jsonl(HOME / "emotions.jsonl", rows)

    # —— 情绪大波动自动落一条记忆（LS3-267 WP-B / B2）——
    # 情绪事件本身已经写进 emotions.jsonl（上面，绝不能因为这里失败而丢）。
    # 这里只在「波动稍大」时补一条 kind=emotion 的记忆，让情绪高点也能被 recall/注入。
    # 三重防护，保证「落盘失败绝不影响情绪记录本身」：
    #   1) config 开关 emotion_autosave_memory（默认开，关掉整段跳过）
    #   2) 全程 try/except 吞掉一切异常（只记日志）
    #   3) 防重复：同一情绪流水里「同 why 的高强度事件」5 分钟内已存在 → 不重复落
    # 快照（snapshot=True）不是新发生的情绪，不触发（否则每天一条快照会刷记忆）。
    _autosaved = None
    try:
        if not snapshot and _cfg("emotion_autosave_memory", True):
            import autosave as _as
            _sp = _as.emotion_spike(intensity=eff, prev_intensity=pi)
            if _sp.get("spike"):
                # 读最近一段情绪流水判重（同 why 高强度事件 5 分钟内已有 → 不重复落）
                _now = float(ev.get("ts") or ts_now)
                _dedup = False
                try:
                    _win = 5 * 60  # 5 分钟
                    for _e in read_jsonl(HOME / "emotions.jsonl"):
                        if not isinstance(_e, dict) or _e.get("id") == ev.get("id"):
                            continue
                        try:
                            _ets = float(_e.get("ts") or 0)
                            _eint = float(_e.get("intensity") or 0)
                        except (TypeError, ValueError):
                            continue
                        if abs(_now - _ets) > _win or _eint < 0.6:
                            continue  # 太远或不够强，不算重复
                        if _why:
                            if str(_e.get("why") or "").strip() == _why:
                                _dedup = True
                                break
                        elif str(_e.get("emotion") or "") == name:
                            _dedup = True
                            break
                except Exception:  # noqa: BLE001 —— 判重失败不阻塞落盘
                    _dedup = False
                if not _dedup:
                    # importance 按强度取 0.6~0.8（eff 0.6→0.6，1.0→0.8）
                    _imp = min(0.8, max(0.6, 0.6 + max(0.0, eff - 0.6) * 0.5))
                    _body = (f"情绪高点：{name}（强度 {float(ev.get('intensity') or eff):.2f}）"
                             + (f"——{_why}" if _why else ""))
                    import memory as _mem
                    _rec, _how = _mem.remember(
                        _body, kind="emotion", importance=round(_imp, 3),
                        tags=["情绪高点", "自动落盘"], source="ai",
                    )
                    _autosaved = {"id": (_rec or {}).get("id", ""), "how": _how,
                                  "importance": round(_imp, 3)}
    except Exception as _e_as:  # noqa: BLE001 —— 绝不影响已写好的情绪记录
        try:
            log_event("emotion", f"情绪自动落记忆失败（不影响情绪记录）：{_e_as}", level="warn")
        except Exception:  # noqa: BLE001
            pass

    # —— 七情牵动六欲与感情状态机（自动微调）——
    # 情绪大类映射到欲望与独立感情向量（亲和度 A、信任度 T、冲突 C、长期倾向 S）
    grp = emotion_group(name)
    if grp in DESIRE_EMO_MAP:
        scale = 0.5 + 0.5 * eff          # 强度 0~1 → 缩放 0.5~1.0
        desire_nudge({k: round(v * scale, 2)
                      for k, v in DESIRE_EMO_MAP[grp].items()})
    # 牵动更新独立感情状态机
    try:
        affection_nudge_from_emotion(name, eff)
    except Exception as _e_aff:
        log_event("mood", f"感情状态机更新失败：{_e_aff}", level="warn")
    # 心境沉淀：把这次情绪事件折进 EMA 心境账（下一刻的"心情"就有了惯性）
    mood_record_ema(mood_now())
    return ev


GATE_FILE = "emotion-gate.json"
# "中性"标签：没有情绪方向，不需要惯性保护（从平静变任何情绪都应立刻反映）
_NEUTRAL_LABELS = ("平静", "平和", "")


def _cfg(name: str, default):
    try:
        v = load_config().get(name, default)
        return v if v is not None else default
    except Exception:  # noqa: BLE001
        return default


def _inertia_on(flag: str, default: bool = True) -> bool:
    """情绪惯性子开关（总开关关掉就全部失效）。"""
    try:
        if not _cfg("emotion_inertia_enabled", True):
            return False
        return bool(_cfg(flag, default))
    except Exception:  # noqa: BLE001
        return False


def _negative_half_mult() -> float:
    """负面情绪的**半衰期倍数**：decay_factor=0.8 → 衰减速率 0.8 倍 → 半衰期 ×1.25。"""
    if not _inertia_on("emotion_negative_slow", True):
        return 1.0
    try:
        f = float(_cfg("emotion_negative_decay_factor", 0.8))
    except (TypeError, ValueError):
        f = 0.8
    if not (0.3 <= f <= 1.0):
        f = 0.8
    return 1.0 / f


def _cooldown_groups(rows: list) -> dict:
    """算每组情绪的冷却窗口：强情绪(>0.7)之后 3 个事件内同组增益减半。

    返回 {group: 该组冷却截止的事件下标}。只有真正发生了强情绪才建立窗口。
    """
    if not _inertia_on("emotion_cooldown_enabled", True):
        return {}
    try:
        limit = int(_cfg("emotion_cooldown_events", 3))
    except (TypeError, ValueError):
        limit = 3
    limit = max(1, min(10, limit))
    # 按时间正序排（rows 不保证顺序，冷却窗口依赖先后）
    ordered = sorted(range(len(rows)), key=lambda i: _num(rows[i].get("ts"), 0))
    cool = {}
    for pos, idx in enumerate(ordered):
        ev = rows[idx]
        try:
            inten = float(ev.get("intensity") or 0)
        except (TypeError, ValueError):
            inten = 0.0
        if inten > 0.7:
            g = emotion_group(ev.get("emotion", ""))
            cool[g] = pos + limit        # 从这条之后开始算 3 个事件
    return cool


def _gate_path():
    return HOME / GATE_FILE


def _load_gate() -> dict:
    try:
        d = json.loads(_gate_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_gate(st: dict) -> None:
    try:
        atomic_json(_gate_path(), st)
    except (OSError, ValueError):
        pass


def _apply_label_gate(v: float, a: float, active, base_label: str,
                      n_ev_total: int | None = None) -> str:
    """跃迁阈值 + 2 轮确认：标签不能单轮跳变。

    规则：候选标签与当前对外标签不同时，若 |Δv| ≥ 阈值 → 记为待定并计数；
    连续两次同一候选才真正切换（否则沿用旧标签）。变化<阈值直接沿用旧标签。
    盘上记录 {label, pending, count}，所以"两轮"跨进程有效。
    """
    if not _inertia_on("emotion_label_gate_enabled", True):
        return base_label
    try:
        thr = float(_cfg("emotion_transition_threshold", 0.25))
    except (TypeError, ValueError):
        thr = 0.25
    thr = max(0.02, min(0.9, thr))
    st = _load_gate()
    cur = str(st.get("label") or "")
    cur_v = st.get("valence")
    try:
        cur_v = float(cur_v) if cur_v is not None else None
    except (TypeError, ValueError):
        cur_v = None
    if not cur:
        # 第一次跑：直接确立基线，不做门控
        try:
            _n0 = len(active or [])
        except TypeError:
            _n0 = 0
        st.update({"label": base_label, "valence": round(v, 3),
                   "pending": "", "count": 0, "pending_events": _n0})
        _save_gate(st)
        return base_label
    # 中性标签没有"惯性"可言：从平静变成任何一种真实情绪，应当立刻反映出来。
    # 否则会出现"我明明很生气，面板还写着平静"的失真（实测被既有契约测试抓到）。
    if cur in _NEUTRAL_LABELS and base_label not in _NEUTRAL_LABELS:
        st.update({"label": base_label, "valence": round(v, 3),
                   "pending": "", "count": 0,
                   "pending_events": len(active or [])})
        _save_gate(st)
        return base_label
    # 回归中性（平静）无需门控粘滞：如果当下的真实感受和主导情绪已经回到平静，不该被上一个情绪（如失落）死死卡住
    if base_label in _NEUTRAL_LABELS:
        st.update({"label": base_label, "valence": round(v, 3),
                   "pending": "", "count": 0, "pending_events": 0})
        _save_gate(st)
        return base_label
    delta = abs(v - cur_v) if cur_v is not None else 1.0
    if base_label == cur:
        # 方向没变：清掉待定，同步当前值（继续慢慢累积）
        st.update({"valence": round(v, 3), "pending": "", "count": 0})
        _save_gate(st)
        return cur
    if delta < thr:
        # 变化幅度不够：沿用旧标签，但把基线慢慢挪过去（避免永远卡住）
        if cur_v is not None:
            st["valence"] = round(cur_v + (v - cur_v) * 0.5, 3)
        st.update({"pending": "", "count": 0})
        _save_gate(st)
        return cur
    # 幅度够：看是否有**新的情绪事件**支撑同一候选（单条事件不许独自翻转标签）
    # 用**截断前**的事件总数：active 在 _mood_snapshot 里已被截成 active[:6]
    # 供注入展示用，拿它当"事件数"会在满 6 条后恒不再增长，
    # `n_ev > prev_n` 永不成立 → 标签卡死不切换（审计 emotion.py:591）。
    try:
        n_ev = int(n_ev_total) if n_ev_total is not None else len(active or [])
    except (TypeError, ValueError):
        n_ev = 0
    prev_pending = str(st.get("pending") or "")
    prev_n = int(st.get("pending_events") or 0)
    if prev_pending == base_label and n_ev > prev_n:
        # 同一候选 + 事件数变多 → 提交（这才是"持续两轮"）
        st.update({"label": base_label, "valence": round(v, 3),
                   "pending": "", "count": 0, "pending_events": 0})
        _save_gate(st)
        return base_label
    if prev_pending == base_label:
        # 同一候选但事件数没增加：继续等，别提交
        st.update({"count": int(st.get("count") or 0) + 1})
        _save_gate(st)
        return cur
    # 新的候选：记下它和当时的事件数
    st.update({"pending": base_label, "pending_events": n_ev, "count": 1})
    _save_gate(st)
    return cur


def _finalize_mood(m: dict) -> dict:
    """统一收尾：加 raw_label + 过标签门控。**所有 return 路径都必须走它**。"""
    try:
        out = dict(m)
        _lbl = str(out.get("label") or "")
        out.setdefault("raw_label", _lbl)
        # 没有任何活跃情绪 → 直接回中性，并把门控状态重置。
        # 否则会出现"情绪早就散了、标签还粘着上一个"的怪现象（实测被既有测试抓到）。
        if not out.get("active"):
            out["label"] = _lbl
            try:
                _save_gate({"label": _lbl,
                            "valence": round(_num(out.get("valence"), 0.0), 3),
                            "pending": "", "count": 0, "pending_events": 0})
            except Exception:  # noqa: BLE001
                pass
            return out
        out["label"] = _apply_label_gate(
            _num(out.get("valence"), 0.0), _num(out.get("arousal"), 0.0),
            out.get("active"), _lbl, out.get("active_total"))
        return out
    except Exception:  # noqa: BLE001
        return m


def mood_now(at: float | None = None) -> dict:
    """把最近的情绪事件按半衰期叠加成"此刻的心情"。

    返回 valence(-1~1)、arousal(0~1)、标签、以及还在起作用的事件。
    这是"喜怒哀乐"的实际状态：不是谁写死的一句话，是真实积累出来的。
    """
    now = at or now_ts()
    # 只用最近一批事件（半衰期后基本归零），避免情绪越攒越多时每次全量读取
    rows = emotion_events(200)
    if not rows:
        return _finalize_mood({"valence": 0.0, "arousal": 0.1, "label": "平静",
                               "category": "静", "intensity": 0.0, "active": [],
                               "groups": [], "sub_emotions": [], "complex": False, "storm": False,
                               "note": "还没有情绪记录"})
    sv = sa = sw = 0.0
    active = []
    gweights = {}
    # 情绪惯性：负面情绪衰减慢 20%（半衰期 ×1.25）；强情绪后的冷却窗口内同组增益减半
    _neg_mult = _negative_half_mult()
    _cool = _cooldown_groups(rows[:60])
    _order = sorted(range(min(60, len(rows))), key=lambda i: _num(rows[i].get("ts"), 0))
    _pos_of = {idx: pos for pos, idx in enumerate(_order)}
    for _idx, ev in enumerate(rows[:60]):
        # v6.28.3：跳过状态快照事件。快照只是"当时测到的心情"，把它当作新发生的
        # 情绪参与加权，就会让它每天把自己写回去——面板永远停在「平静」。
        # 真正的情绪已经衰减完了就该显示平静，而不是被快照"续命"。
        if ev.get("snapshot"):
            continue
        ets = _num(ev.get("ts"), now)
        age_h = max(0.0, (now - ets) / HOUR)
        half = max(0.5, _num(ev.get("decay_hours"), EMOTION_HALF_LIFE / HOUR))
        if _neg_mult > 1.0 and _num(ev.get("valence"), 0) < 0:
            half *= _neg_mult          # 负面更耐放：半衰期变长 → 衰减更慢
        w = _num(ev.get("intensity"), 0.5) * (0.5 ** (age_h / half))
        # 遗留微波截断门槛：
        # 如果事件权重已经衰减到 0.02 以下（余波已微乎其微），不再作为活跃事件维持负面/特殊标签，
        # 否则几天前的一条小情绪会因为浮点数残留一直占据 active[0]，导致概览卡片永远卡在旧情绪。
        if w < 0.02:
            continue
        _g = emotion_group(ev.get("emotion", ""))
        _until = _cool.get(_g)
        if _until is not None and _pos_of.get(_idx, 0) <= _until:
            w *= 0.5                   # 冷却期：同组情绪增益减半，防"越说越气"
        sv += _num(ev.get("valence"), 0) * w
        sa += _num(ev.get("arousal"), 0.3) * w
        sw += w
        g = emotion_group(ev.get("emotion", ""))
        gweights[g] = gweights.get(g, 0.0) + w
        active.append({"emotion": ev.get("emotion"), "weight": round(w, 3),
                       "group": g, "valence": _num(ev.get("valence"), 0),
                       "arousal": _num(ev.get("arousal"), 0.3),
                       "why": ev.get("why", ""), "about": ev.get("about", "")})
    if sw <= 0:
        return _finalize_mood({"valence": 0.0, "arousal": 0.1, "label": "平静",
                               "category": "静", "intensity": 0.0, "active": [],
                               "groups": [], "complex": False, "storm": False,
                               "note": "情绪都已散去"})
    # v6.41.3（ES-003）：valence 硬地板——见 VALENCE_FLOOR 处的说明。
    # 只在**下界**加地板：上界仍是 1.0（开心到底没问题，不需要保护）。
    v = max(VALENCE_FLOOR, min(1.0, sv / sw))
    # arousal 只对高权重事件加权平均：情绪风暴（高唤醒）常被大量低唤醒的疲惫/
    # 平静稀释掉，storm 触发不到——只统计 weight≥0.1 的活跃情绪，低谷时无强事件
    # 则回退全量平均，避免 arousal 突变。
    sa_hi, sw_hi = 0.0, 0.0
    for ev in rows[:60]:
        if ev.get("snapshot"):      # v6.28.3：同主循环，快照不参与聚合
            continue
        ets = _num(ev.get("ts"), now)
        age_h = max(0.0, (now - ets) / HOUR)
        half = max(0.5, _num(ev.get("decay_hours"), EMOTION_HALF_LIFE / HOUR))
        w = _num(ev.get("intensity"), 0.5) * (0.5 ** (age_h / half))
        if w >= 0.1:
            sa_hi += _num(ev.get("arousal"), 0.3) * w
            sw_hi += w
    a = max(0.0, min(1.0, (sa_hi / sw_hi) if sw_hi > 0 else (sa / sw)))
    active.sort(key=lambda x: x["weight"], reverse=True)
    groups = [{"group": g, "weight": round(w, 3), "pct": round(w / sw * 100)}
              for g, w in sorted(gweights.items(), key=lambda kv: kv[1], reverse=True)]
    # 复杂情绪：两股以上、占比都够分量的情绪同时在——比如"悲喜交加"。
    # 「静」是中性基底不是真情绪，混进 strong 会让"疲惫+开心"被误判成悲喜交加。
    strong = [g for g in groups if g["pct"] >= 15 and g["group"] != "静"]
    complex_flag = len(strong) >= 2
    _base_label = _label_with_gate(v, a, active)
    # LS2-028（v5.80）：返回次要情绪强度百分比列表（sub_emotions），方便前端雷达图细分
    sub_emotions = []
    if groups:
        for grp in groups[1:4]:
            if grp.get("pct", 0) > 0:
                sub_emotions.append({"group": grp["group"], "pct": grp["pct"], "weight": grp["weight"]})

    base = {"valence": round(v, 3), "arousal": round(a, 3),
            "label": _base_label,
            "raw_label": _base_label,
            "category": groups[0]["group"] if groups else "静",
            "intensity": round(min(1.0, sw), 3),
            "active": active[:6], "active_total": len(active), "groups": groups,
            "sub_emotions": sub_emotions,
            "complex": complex_flag, "storm": a >= STORM_AROUSAL,
            "note": "悲喜交加" if complex_flag else ""}
    # 跃迁阈值 + 2 轮确认：**必须在 EMA 之后**——`_mood_ema` 自己会重算 label，
    # 先门控会被它覆盖（实测踩过：feel(生气) 后标签立刻跳变，门控等于没做）。
    return _finalize_mood(_mood_ema(base))


def _mood_label(v: float, a: float) -> str:
    """把双轴坐标翻成一句人话。

    v3.55 起正面低唤醒不再一律「满足」：按唤醒度细分「开心 / 愉快 / 平和」，
    负面在「失落」与「平静」之间补一档「低落」。阈值刻意保留小数档，
    边界用例见 tests/test_emotion_labels.py。
    """
    if v >= 0.45:
        if a >= 0.65:
            return "兴奋"
        if a >= 0.35:
            return "开心"
        if a >= 0.20:
            return "愉快"
        return "平和"
    if v >= 0.15:
        return "期待" if a >= 0.6 else "平静"
    if v > -0.15:
        return "烦躁" if a >= 0.6 else "平静"
    if v > -0.45:
        if a >= 0.6:
            return "焦虑"
        return "低落" if a < 0.20 else "失落"
    return "生气" if a >= 0.7 else ("委屈" if a >= 0.45 else "难过")


# —— v3.55：没有正向事件在起作用，就不许说「开心/满足」——
# 心境是 EMA 沉淀出来的，正向余温能粘一天多；事件都散尽后 v 仍可能 ≥0.45，
# 于是"什么都没发生"也显示「满足」——那不是情绪，是账上没洗掉的残留。
POSITIVE_LABELS = ("兴奋", "开心", "愉快", "平和", "满足")
POSITIVE_ACTIVE_MIN_WEIGHT = 0.05


def _label_with_gate(v: float, a: float, active: list) -> str:
    """标签 + 正向事件门槛：active 里没有够分量的正向事件时，正面标签回落「平静」。"""
    label = _mood_label(v, a)
    if label in POSITIVE_LABELS and not any(
            _num(x.get("valence"), 0) > 0
            and _num(x.get("weight"), 0) >= POSITIVE_ACTIVE_MIN_WEIGHT
            for x in (active or [])):
        return "平静"
    return label



# 心境 EMA：单事件情绪是"一瞬间"，心境是"这段时间的状态"。
# mood_now 的瞬时值向 state.mood_ema 里沉淀的心境靠拢，单条激动事件
# 只能把心境拉一部分，不会让情绪一夜之间天翻地覆。
MOOD_EMA_ALPHA = 0.35


def _mood_ema(m: dict) -> dict:
    """把瞬时情绪向沉淀的心境（state.mood_ema）平滑，返回平滑后的情绪 dict。"""
    p = _slurp_json(HOME / "persona.json")
    ema = (p or {}).get("state", {}).get("mood_ema") or {}
    if not ema or _num(ema.get("ts"), 0) < now_ts() - 3 * DAY:
        return m   # 没有沉淀或超过三天没更新（心境已随时间消散）：直接用瞬时值
    # 盘上的 ema 可能被手改/旧版本写坏成 NaN 或超界值——clamp 到 [-1,1] 再平滑，
    # 不然坏值会顺着 EMA 一路污染之后的心境
    ev = max(-1.0, min(1.0, _num(ema.get("valence"), m["valence"])))
    v = round(ev * (1 - MOOD_EMA_ALPHA)
              + max(-1.0, min(1.0, m["valence"])) * MOOD_EMA_ALPHA, 3)
    a = round(max(0.0, min(1.0,
        _num(ema.get("arousal"), m["arousal"]) * (1 - MOOD_EMA_ALPHA)
        + m["arousal"] * MOOD_EMA_ALPHA)), 3)
    out = dict(m)
    raw_v, raw_a = m["valence"], m["arousal"]
    out["valence"], out["arousal"] = v, a
    # 平滑后重算标签也要过同一道正向事件门槛（否则 EMA 会把回落又抹回「满足」）
    out["label"] = _label_with_gate(v, a, m.get("active"))
    # 透明度：把"平滑前的真实感受"一并带回，注入给 AI/面板——
    # 手感隔层的问题大多出在只看到折过的心境、看不到瞬时情绪；两行都给，
    # 防线照旧（心境仍按 EMA 慢慢走），但 AI 能说清"我现在感觉X，心境是Y"。
    out["raw"] = {"valence": raw_v, "arousal": raw_a,
                  "label": _label_with_gate(raw_v, raw_a, m.get("active"))}
    # 与瞬时值差得远时说明"情绪在恢复期"，提示一下
    if abs(v - raw_v) >= 0.2:
        out["note"] = ((out.get("note") + "，") if out.get("note") else "") + "情绪正在慢慢平复"
    return out


def mood_record_ema(m: dict) -> None:
    """把平滑后的心境写回 state.mood_ema（低频落盘：仅在情绪事件写入时调用）。"""
    if READONLY:
        return
    try:
        with _locked(HOME / "persona.json"):
            p = load_persona()
            st = p.setdefault("state", {})
            old = st.get("mood_ema") or {}
            # NaN/超界坏值先 clamp 再平滑：m["valence"] 来自模型产出，同样可能带 NaN
            ov = max(-1.0, min(1.0, _num(old.get("valence"), m["valence"])))
            v = ov * (1 - MOOD_EMA_ALPHA) + max(-1.0, min(1.0, m["valence"])) * MOOD_EMA_ALPHA
            a = _num(old.get("arousal"), m["arousal"]) * (1 - MOOD_EMA_ALPHA) + m["arousal"] * MOOD_EMA_ALPHA
            st["mood_ema"] = {"valence": round(max(-1.0, min(1.0, v)), 3),
                              "arousal": round(max(0.0, min(1.0, a)), 3),
                              "ts": now_ts()}
            atomic_json(HOME / "persona.json", p)
    except Exception as e:
        log_event("mood", f"心境 EMA 落盘失败：{e}", level="warn")


# 状态的"生活惯性"：精力会慢慢恢复，亲密度久不见会淡淡疏远——
# 读时向基线回归（不写盘，与六欲衰减同思路），有事件触碰时才真正落盘。
ENERGY_BASELINE = 70          # 精力基线：睡一觉总能缓回来
ENERGY_REGEN_PER_DAY = 10     # 每天向基线回 10 分
CLOSENESS_BASELINE = 50       # 亲密度基线：久不联系会淡，但不会归零
CLOSENESS_DECAY_PER_DAY = 0.5 # 每天向基线回 0.5 分（淡得慢）
STATE_REGRESS_FLOOR_DAYS = 30 # 超过一个月没更新，回归到基线为止（彻底淡了）


def _state_regress(st: dict, at: float | None = None) -> dict:
    """把 state.energy / state.closeness 按距上次更新的时间向基线回归。

    返回 {energy, closeness, updated}；未初始化（None）原样返回 None。
    懒计算不写盘：写路径（persona/state 面板保存、update_persona）内部已先结算
    衰减再写新值，口径一致。
    """
    now = at or now_ts()
    updated = _num(st.get("updated"), now)
    days = max(0.0, (now - updated) / DAY)
    out = {"energy": st.get("energy"), "closeness": st.get("closeness"),
           "updated": updated}
    if st.get("energy") is not None:
        base, per_day = ENERGY_BASELINE, ENERGY_REGEN_PER_DAY
        eff_days = min(days, STATE_REGRESS_FLOOR_DAYS)
        gap = base - _num(st.get("energy"), base)
        step = min(abs(gap), eff_days * per_day)
        out["energy"] = round(_num(st.get("energy"), base) + (step if gap > 0 else -step), 1)
    if st.get("closeness") is not None:
        base, per_day = CLOSENESS_BASELINE, CLOSENESS_DECAY_PER_DAY
        eff_days = min(days, STATE_REGRESS_FLOOR_DAYS)
        gap = base - _num(st.get("closeness"), base)
        step = min(abs(gap), eff_days * per_day)
        out["closeness"] = round(_num(st.get("closeness"), base) + (step if gap > 0 else -step), 1)
    return out


def _mood_gate_state_path():
    return HOME / "emotion_inject.json"


def _mood_sig(m: dict) -> str:
    """情绪注入签名：标签 + 强度分桶（0.1 一档）。

    "一次变化只说一次"的判据——标签和强度档都没变，就不算显著变化，
    不再反复把同样一句话塞进每轮上下文（借鉴 dsh-feiyu-mood）。
    """
    return f"{m['label']}|{round(m['intensity'] * 10) / 10:.1f}"


def mood_brief() -> str:
    """给注入用的一句话心情摘要。

    注入三道闸（借鉴 dsh-feiyu-mood 防情绪漂移，配置键，0 = 关闭）：
      1. mood_inject_change_delta：显著变化阈值——签名与上次注入相同就不注入，
         避免"我有点开心"每轮复读；
      2. mood_inject_per_day：每日注入额度——当天注入满 N 次后不再注入，
         心情是底色不是弹幕；
      3. 饱和限幅：强度 ≥0.85 时按 0.85 折算展示强度，激动也不夸张。
    状态存 HOME/emotion_inject.json（日期 + 计数 + 上次签名），写失败静默跳过。
    """
    m = mood_now()
    if not m["active"]:
        return ""
    cfg = load_config()
    per_day = _num(cfg.get("mood_inject_per_day"), 6)
    # 饱和限幅：先折算展示强度
    shown = min(_num(m["intensity"], 0.0), 0.85)
    sig = _mood_sig(m)
    gated = False
    if not READONLY and (per_day > 0 or cfg.get("mood_inject_change_delta", True)):
        try:
            path = _mood_gate_state_path()
            # P6 #26：这里是 read-modify-write（读 count → +1 → atomic_json），
            # 原来无锁——面板多线程 + CLI 并发时会丢更新、限流被绕过。
            # _locked 可重入（atomic_json 内部也用它），整段包住即可。
            with _locked(path):
                st = {}
                try:
                    st = json.loads(path.read_text(encoding="utf-8-sig"))
                except Exception as _e:
                    log_event("emotion", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
                    pass
                today = fmt_date(now_ts())
                if st.get("date") != today:
                    st = {"date": today, "count": 0, "sig": ""}
                if cfg.get("mood_inject_change_delta", True) and st.get("sig") == sig:
                    gated = True
                elif per_day > 0 and int(st.get("count") or 0) >= per_day:
                    gated = True
                if not gated:
                    st["count"] = int(st.get("count") or 0) + 1
                    st["sig"] = sig
                    atomic_json(path, st)
        except Exception as exc:
            log_event("mood-gate", f"心境注入闸门状态读写失败（限流可能短暂失效）：{exc}", level="warn")
    if gated:
        return ""
    top = m["active"][0]
    tail = f"，因为{top['why']}" if top.get("why") else ""
    s = (f"{m['label']}（{top['emotion']}{tail}）"
         f"，强度 {shown:.0%}")
    # 心境被 EMA 平滑过且与瞬时感受差得不小时，把"没折过的真实感受"补一句——
    # AI 说得清自己现在是"瞬时激动"还是"沉淀后的心境"，手感不再隔层
    raw = m.get("raw")
    if raw and raw.get("label") and raw["label"] != m["label"]:
        s += f"（此刻真实感受更偏「{raw['label']}」）"
    return s


def mood_tone_hint() -> str:
    """情绪给语气带来的倾向——不用刻意表演，但它是真实的一部分。"""
    m = mood_now()
    hint = ""
    if m["active"]:
        v, a = m["valence"], m["arousal"]
        if a >= 0.55 and abs(v) < 0.35:
            hint = "心里有点乱，说话可能更快、更急"
        elif v >= 0.45:
            hint = "语气会更放松、更愿意多说"
        elif v <= -0.45:
            hint = "语气会收敛，话变少，更注意分寸"
        elif v <= -0.2:
            hint = "情绪不高，但不会冲着用户"
    low = desire_low()
    if low:
        d = low[0]
        tail = f"（{d['desire']}只有 {d['level']:.0f}：{d['hint']}）"
        hint = (hint + "；" if hint else "") + "心里有件小事没被满足" + tail
    return hint


# ---------------------------------------------------------------- 心情→表达倍率（v6.41.73）
# 借鉴 dsh-fish-soul 的 TONE_FX / MOOD_FX：不只给「话多点/话少点」的笼统提示，
# 还给出可量化的表达倾向（快慢、话量、热情度、表情），面板/注入都能用。
# 键是情绪组名（emotion_group），返回 [延迟倍率, 话量倍率, 热情倍率, 提示]。
_MOOD_BEHAVIOR = {
    "喜": (0.85, 1.3, 1.3, "心情不错，话可以多一点，语气更放松"),
    "爱": (0.9, 1.2, 1.25, "心里暖暖的，愿意多说两句"),
    "欲": (0.8, 1.15, 1.15, "心里有个念头没放下，回得会快一点"),
    "惧": (0.9, 0.9, 0.8, "有点担心，少开玩笑"),
    "哀": (1.35, 0.65, 0.7, "情绪低落，话少一点，语气收着"),
    "怒": (1.6, 0.4, 0.4, "在气头上，回复短、慢、不热络"),
    "恶": (1.3, 0.55, 0.55, "有点嫌弃，话少"),
    "静": (1.0, 1.0, 1.0, ""),
}


def mood_behavior() -> dict:
    """当前心情 → 表达倍率 {delay, talk, warmth, hint, label}。

    延迟倍率 >1 表示回得更慢；话量/热情 >1 表示更多更热络。
    给面板或注入用（可选），不强制。
    """
    m = mood_now()
    label = ""
    try:
        label = str(m.get("label") or "")
    except Exception:
        label = ""
    # 标签→组名：mood_now 的 label 是中文情绪词，用 emotion_group 转
    grp = ""
    try:
        grp = emotion_group(label) if label else ""
    except Exception:
        grp = ""
    # v6.41.73 修：mood_now 会产出「愉快/平和/低落」，这三个不在 EMOTIONS 表里，
    # emotion_group 会回落「静」→ 拿不到提示（尤其负面「低落」被当平静）。补映射。
    if grp in ("", "静"):
        _ALIAS = {"愉快": "喜", "开心": "喜", "平和": "静", "低落": "哀", "失落": "哀"}
        grp = _ALIAS.get(label, grp)
    row = _MOOD_BEHAVIOR.get(grp) or (1.0, 1.0, 1.0, "")
    d, t, w, h = row
    # 用活跃情绪强度把倍率往 1 拉回（情绪越弱，行为越接近平静）
    try:
        inten = float(m.get("intensity") or 0)
    except Exception:
        inten = 0
    k = min(1.0, max(0.0, inten / 0.5))
    d = round(1 + (d - 1) * k, 2)
    t = round(1 + (t - 1) * k, 2)
    w = round(1 + (w - 1) * k, 2)
    return {"delay": d, "talk": t, "warmth": w, "label": label, "group": grp,
            "hint": h if k > 0.15 else "", "intensity": inten}


# 情绪-输出一致性：回复语气的启发式极性词表（只做背离告警，不追求精确）
_REPLY_POS_WORDS = ("太好了", "真好", "好棒", "太棒", "开心", "高兴", "喜欢", "哈哈", "嘿嘿",
                    "没问题", "当然可以", "乐意", "恭喜", "爱你", "抱抱", "不错", "好呀")
_REPLY_NEG_WORDS = ("烦死", "气死", "难受", "难过", "失望", "糟糕", "崩溃", "无语", "算了",
                    "不想", "讨厌", "够了", "委屈", "痛苦", "郁闷", "唉", "懒得")


def _reply_valence(text: str) -> float:
    """粗估一段回复的情绪极性 -1~1。纯启发式，只用于背离告警。"""
    t = (text or "").lower()
    if not t:
        return 0.0
    pos = sum(t.count(w) for w in _REPLY_POS_WORDS)
    neg = sum(t.count(w) for w in _REPLY_NEG_WORDS)
    if pos == 0 and neg == 0:
        return 0.0
    raw = (pos - neg) / max(1, pos + neg)
    excite = t.count("!") + t.count("！")
    return max(-1.0, min(1.0, raw * (1 + 0.15 * min(3, excite))))


def _log_emotion_check(row: dict) -> None:
    if READONLY:
        return
    try:
        ensure_home()
        p = HOME / "emotion_checks.jsonl"
        rows = read_jsonl(p)[-199:]
        rows.append(row)
        write_jsonl(p, rows)
    except Exception as exc:
        log_event("emotion-check", f"情绪记录落盘失败（不影响主流程）：{exc}", level="warn")


def emotion_consistency_check(reply_text: str, record: bool = True) -> dict:
    """后置轻量校验：内部情绪状态 vs 回复语气是否严重背离。

    只做提醒，不改任何记忆。背离时 alert=True，面板「心情」页亮告警。
    典型背离：心里正难过/生气却满屏"哈哈太好了"；或正开心却冷淡敷衍。
    """
    m = mood_now()
    rv = _reply_valence(reply_text)
    mv = _num(m.get("valence"), 0)
    mi = _num(m.get("intensity"), 0)
    alert, reason = False, ""
    # 内部情绪够强 + 回复极性够明确 + 符号相反 + 落差够大，才告警（避免误报）
    if mi >= 0.25 and abs(mv) >= 0.35 and abs(rv) >= 0.3 and (mv * rv) < 0:
        if abs(mv - rv) >= 0.7:
            alert = True
            direction = "负面" if mv < 0 else "正面"
            reply_dir = "热情/正面" if rv > 0 else "冷淡/负面"
            reason = (f"内部情绪{direction}（{m.get('label', '')}，valence {mv:+.2f}，强度 {mi:.0%}）"
                      f"，但回复语气偏{reply_dir}（极性 {rv:+.2f}），两者背离较大")
    result = {"alert": alert, "reason": reason, "mood_label": m.get("label", ""),
              "mood_valence": round(mv, 3), "mood_intensity": round(mi, 3),
              "reply_valence": round(rv, 3), "ts": now_ts()}
    if alert and record:
        _log_emotion_check(result)
    return result


def emotion_checks_recent(limit: int = 20) -> list:
    """最近的情绪-输出一致性告警（最新在前）。"""
    return read_jsonl(HOME / "emotion_checks.jsonl")[::-1][:limit]


def emotion_arc(days: int = 7) -> dict:
    """情绪轨迹：这段时间的起伏，用来回头看"我过得怎么样"。"""
    cutoff = now_ts() - days * DAY
    rows = [r for r in emotion_events() if _num(r.get("ts"), 0) >= cutoff]
    if not rows:
        return {"days": days, "count": 0, "summary": "这段时间没有情绪记录",
                "avg_valence": 0.0, "tone": "这段时间没有情绪记录",
                "peak": {"emotion": "", "intensity": 0, "ts": 0, "why": ""},
                "end": {"emotion": "", "intensity": 0, "ts": 0, "why": ""},
                "top": [], "first": "", "last": ""}
    rows.sort(key=lambda r: _num(r.get("ts"), 0))
    by = {}
    for r in rows:
        e = r.get("emotion") or "未知"
        by[e] = by.get(e, 0) + 1
    vals = [_num(r.get("valence"), 0) * _num(r.get("intensity"), 0.5) for r in rows]
    avg = (sum(vals) / len(vals)) if vals else 0.0
    top = sorted(by.items(), key=lambda kv: kv[1], reverse=True)[:5]
    if avg >= 0.3:
        tone = "这段时间整体是向上的"
    elif avg <= -0.3:
        tone = "这段时间不太好过"
    else:
        tone = "这段时间起起伏伏，整体平稳"
    # 峰终定律：对一段体验的记忆几乎只由「最强烈的一刻（峰）」和「结尾（终）」决定，
    # 中间过程大多被忽略（Kahneman 1999）。所以回顾情绪时，高峰和最近一次最值得拎出来。
    peak = max(rows, key=lambda r: (abs(_num(r.get("intensity"), 0.5)), _num(r.get("ts"))))
    end = rows[-1]
    return {
        "days": days, "count": len(rows), "avg_valence": round(avg, 3),
        "tone": tone,
        "peak": {"emotion": peak.get("emotion", ""),
                 "intensity": _num(peak.get("intensity"), 0.5),
                 "ts": peak.get("ts", 0),
                 "why": peak.get("why", "")},
        "end": {"emotion": end.get("emotion", ""),
                "intensity": _num(end.get("intensity"), 0.5),
                "ts": end.get("ts", 0),
                "why": end.get("why", "")},
        "top": [{"emotion": k, "times": v} for k, v in top],
        "first": fmt_time(rows[0].get("ts", 0)), "last": fmt_time(rows[-1].get("ts", 0)),
    }


# ---------------------------------------------------------------- 情感设置 / 理智 / 认知评价 / 共情
# 心理学上的对应：
#   * 七情六欲不是凭空来的——情绪的直接原因不是事件本身，而是人对事件的判断
#     （Lazarus 认知评价：事件 对 我的目标/需要 是好是坏、有多重要 → 情绪）。
#   * 杏仁核 = 情绪油门（快速、抢跑）；前额叶 = 理性刹车（慢但能踩）。
#     情绪太激动时杏仁核会压制前额叶——理智值会临时下降，但永远压不掉一半以上。
#   * 重要的事（钱/关系/承诺/健康）在任何情绪下都留给用户决定，情绪不替用户拍板。

# NAMESPACE-FIX（v5.54）：emotion.py 里的 load_persona / mind_state / feel 等名字
# 原依赖 brain.py 的星号合并命名空间——单独 import emotion 就 NameError
# （实测：persona.daily_drift 调 _emo.feel 时崩 "load_persona is not defined"）。
# 这里补一个安全的本地绑定：优先用已有合并名，缺失则直接取 persona 模块的实现。
# LS-028（v5.71）：补齐 emotion.py 独立导入依赖——mind_state / default_onboarding
# 同样定义在 persona.py（rational() 等运行路径会用到），一并纳入回退绑定。
# v6.35.5（CIRCULAR-FIX）：改成**调用期**取，修掉循环导入。
# 原写法在导入期 `from persona import load_persona`，但 persona 会反向 import emotion
# （persona.daily_drift 调 _emo.feel），emotion 先导入时 persona 只初始化了一半，
# 于是抛 ImportError: cannot import name 'load_persona' from partially initialized
# module（近 3 天 4 条，2026-12-14 09:20 仍在出现）。绑定失败 → 名字未定义 → 调用处 NameError。
#
# 惰性代理：模块导入时不碰 persona，等真正调用时再取——那时两个模块都已就绪。
_EMO_ORIG: dict = {}
# 只有这三个真正定义在 persona.py，才需要代理（default_onboarding 是本文件的，不在此列）
_WRAPPED = ("load_persona", "save_persona", "mind_state")


def _capture_originals() -> None:
    """把 persona 里已有的**真实实现**登记下来（导入期调用）。

    为什么要登记：brain 用 globals().update 把本模块的包装函数也会写进 persona，
    所以"从 persona 取"取到的可能就是包装函数自己 → 无限递归
    （实测 default_onboarding 递归 1000 层，调用栈：
    persona.default_persona → 本模块 default_onboarding → 本模块 default_onboarding…）。
    只有把**包装之前**的原件存住，包装才能安全地调到真实现。
    """
    import sys
    m = sys.modules.get("persona")
    if m is None:
        return
    for n in _WRAPPED:
        fn = getattr(m, n, None)
        # 只认真正的 persona 实现，跳过本模块的包装函数
        if fn is not None and getattr(fn, "__module__", "") == "persona":
            _EMO_ORIG.setdefault(n, fn)


def _persona_lazy(name: str):
    """调用期取 persona 的真实实现；**绝不返回本模块的包装函数**。

    v6.35.5c：上一版只看 sys.modules["persona"] 有没有这个名字，
    但 brain 合并命名空间会把包装函数写回 persona，于是取回自己 → 递归。
    现在优先用导入期登记的原件；现取时也排除 __module__ == "emotion" 的。
    """
    import sys
    fn = _EMO_ORIG.get(name)
    if fn is not None:
        return fn
    m = sys.modules.get("persona")
    if m is None:
        import persona as m
    fn = getattr(m, name, None)
    if fn is None:
        raise AttributeError(f"persona 模块没有 {name}")
    if getattr(fn, "__module__", "") == "emotion":
        # 取到的是自己的包装：说明原件没登记上，宁可报错也不递归
        raise AttributeError(
            f"persona.{name} 指向本模块包装函数（原件未登记），拒绝自我递归")
    _EMO_ORIG[name] = fn
    return fn


def load_persona():  # noqa: F811 - 覆盖可能的空绑定
    return _persona_lazy("load_persona")()


def save_persona(*a, **kw):
    return _persona_lazy("save_persona")(*a, **kw)


def mind_state(*a, **kw):
    return _persona_lazy("mind_state")(*a, **kw)


# v6.35.5c：**不要**给 default_onboarding 加包装。
# 它本来就定义在本文件第 25 行（emotion 自己的原件），包装会把它覆盖成
# "调自己" → 无限递归（实测 RecursionError 1000 层，栈：
# persona.default_persona → emotion.default_onboarding → emotion.default_onboarding…）。
# 只有 load/save_persona / mind_state 这三个真正来自 persona，才需要代理。


def emotion_cfg() -> dict:
    """情感设置（用户随时可改）：共情程度 / 抑制的情绪 / 备注。存在人格档案里。"""
    p = load_persona()
    cfg = p.get("emotion_cfg") or {}
    cfg.setdefault("empathy", {"level": "mirror", "gain": 0.5, "max_intensity": 0.8})
    cfg.setdefault("suppressed", [])
    cfg.setdefault("notes", "")
    return cfg


@_persona_txn
def save_emotion_cfg(updates: dict) -> dict:
    if READONLY:
        raise PermissionError("记忆库当前只读，无法修改情感设置。")
    p = load_persona()
    cur = p.get("emotion_cfg") or {}
    if "empathy" in updates:
        cur["empathy"] = dict(cur.get("empathy") or {}, **dict(updates["empathy"]))
    if "suppressed" in updates:
        cur["suppressed"] = _dedupe([s.strip() for s in (updates["suppressed"] or []) if s.strip()])
    if "notes" in updates and updates["notes"] is not None:
        cur["notes"] = str(updates["notes"]).strip()
    p["emotion_cfg"] = cur
    p.setdefault("history", []).append({
        "ts": now_ts(), "field": "emotion_cfg",
        "from": None, "to": dict(updates), "why": "用户调整情感设置"})
    save_persona(p)
    return cur


def rationality() -> dict:
    """此刻理智：基数（persona.drives.reason，没成形按 50）被当前情绪压制。

    压制幅度正比于"还在起作用的情绪权重 × 唤醒度"（杏仁核劫持），
    上限 EMOTION_SUPPRESS_MAX——情绪再大，也压不掉一半以上的判断力，
    所以"情绪上头不会导致重大问题"；事关重大的仍交给用户。
    """
    dr = mind_state()
    # drives.reason 可能被手改/模型写坏成非数字（如 "abc"）——脏数据回退默认值，别让理智计算整条崩
    try:
        base = RATIONAL_DEFAULT if dr["reason"] is None else max(0, min(100, int(float(dr["reason"]))))
    except (TypeError, ValueError):
        base = RATIONAL_DEFAULT
    m = mood_now()
    pressure = sum(_num(x.get("weight"), 0) * _num(x.get("arousal"), 0.3)
                   for x in m["active"]) if m.get("active") else 0.0
    # LS2-032（v5.80）：理智压制引入平滑非线性 S 型阻尼，防止压制幅度阶梯式突变
    # 采用平滑 Sigmoid 函数变形：2 / (1 + exp(-2*pressure)) - 1
    import math as _math
    _s_factor = 2.0 / (1.0 + _math.exp(-2.0 * max(0.0, pressure))) - 1.0
    suppress = min(EMOTION_SUPPRESS_MAX, _s_factor * EMOTION_SUPPRESS_MAX)
    effective = round(base * (1 - suppress), 1)
    return {
        "base": base, "effective": effective,
        "suppress": round(suppress * 100),
        "pressure": round(pressure, 3),
        "formed": dr["formed"],
        "storm": bool(m.get("storm")),
        "mood_label": m.get("label", "平静"),
    }


def _pick_emotion_by_appraisal(polarity: str, importance: float) -> str:
    """认知评价 → 情绪：极性 × 分量 → 自然冒出来的那一类。"""
    if polarity == "positive":
        if importance >= 0.75:
            return "开心"
        if importance >= 0.45:
            return "满足"
        return "平静"
    if polarity == "negative":
        if importance >= 0.85:
            return "愤怒"
        if importance >= 0.65:
            return "难过"
        if importance >= 0.45:
            return "委屈"
        return "失落"
    # 中性：有内容就好奇，没事就是平静
    return "好奇" if importance >= 0.7 else "平静"


def _detect_polarity(event: str, detail: dict | None = None) -> str:
    """自动判向：文本里的高能词 → 正/负；否则中性（认知评价的情绪偏向）。

    detail 传入字典时，把命中明细写回去（neg_hits / pos_hits / words），
    供判定审计留痕——出问题能溯源"为什么把这件事判成了负面"。
    LS2-041（v5.85）：双重否定句先行翻转——"没有不满意"、"不得不佩服"、
    "不算失败"这类否定叠加实际是正面，避免整句被误判为负面。
    """
    neg = ("骂", "错", "坏", "输", "丢", "拒", "伤", "哭", "气", "烦", "累", "失败",
           "糟糕", "走了", "别", "没了", "担心", "害怕", "难过", "病")
    pos = ("夸", "好", "赢", "成", "到", "喜", "爱", "笑", "谢谢", "成功", "顺利",
           "记得", "来了", "喜欢", "开心", "感动")
    neg_hits = [w for w in neg if w in event]
    pos_hits = [w for w in pos if w in event]

    # LS2-041：双重否定检测——否定词 + 负面词的组合实际表达正面
    _NEG_MARKERS = ("没有", "不是", "不", "毫无", "并不", "没啥", "没什么", "不得不")
    _has_neg_word = bool(neg_hits)
    _has_negation = any(m in event for m in _NEG_MARKERS)
    if _has_neg_word and _has_negation:
        # 每个负面词都检查前面 2 字内是否有否定标记
        _flipped = []
        for w in neg_hits:
            idx = event.find(w)
            _ctx = event[max(0, idx - 3):idx]
            if any(m in _ctx or m == event[max(0, idx - len(m)):idx] for m in _NEG_MARKERS):
                _flipped.append(w)
        if _flipped and len(_flipped) == len(neg_hits):
            # 全部负面词都被否定 → 实为正面表达，翻转计分
            pos_hits = pos_hits + ["双重否定正面"]
            neg_hits = []
            if detail is not None:
                detail["double_negative_flipped"] = _flipped

    if detail is not None:
        detail["neg_hits"] = neg_hits
        detail["pos_hits"] = pos_hits
    return "negative" if len(neg_hits) > len(pos_hits) else ("positive" if len(pos_hits) > len(neg_hits) else "neutral")


def _log_emotion_audit(row: dict) -> None:
    """判定审计：每次 emotion_evaluate 留一条判定过程（含 auto 判向命中词）。

    与 _log_emotion_check 同款惯例：jsonl、保留最近 200 条、只读跳过、失败静默。
    """
    if READONLY:
        return
    try:
        ensure_home()
        p = HOME / "emotion_audit.jsonl"
        rows = read_jsonl(p)[-199:]
        rows.append(row)
        write_jsonl(p, rows)
    except Exception as exc:
        log_event("emotion-audit", f"情绪审计落盘失败（不影响主流程）：{exc}", level="warn")


def emotion_audit_recent(limit: int = 20) -> list:
    """最近的判定审计记录（面板/排查用，最新在前）。"""
    rows = read_jsonl(HOME / "emotion_audit.jsonl")
    rows.sort(key=lambda r: _num(r.get("ts"), 0), reverse=True)
    return rows[:max(0, limit)]


def emotion_evaluate(event: str, polarity: str = "auto", importance: float = 0.6,
                     why: str = "", about: str = "") -> dict:
    """情绪产生机制：事件 → 认知评价（对我好不好/有多重）→ 情绪。

    这不是"手动挑一个心情"，而是先把事件过一遍评价再产出情绪
    （Lazarus）：杏仁核先起反应，前额叶的理智在后面踩刹车——返回值里
    带达成共识的理智状态；重要的事一定会提醒交给用户，情绪不替用户拍板。
    """
    event = (event or "").strip()
    if not event:
        raise ValueError("要评价什么事件？给一句话。")
    imp = max(0.0, min(1.0, float(importance)))
    polar = (polarity or "auto").strip().lower()
    if polar not in ("positive", "negative", "neutral", "auto"):
        raise ValueError(f"极性只能是 positive / negative / neutral / auto，收到：{polarity}")
    if polar == "auto":
        _polar_detail: dict = {}
        polar = _detect_polarity(event, _polar_detail)
    else:
        _polar_detail = None
    # 中性重要事不凭空变好事：原逻辑 imp>=0.75 会把 neutral 强转 positive，
    # 语义不成立（"重要"≠"好"）——保持中性，分量交给 intensity/decision 体现。
    emo = _pick_emotion_by_appraisal(polar, imp)
    evaluation = {"polarity": polar, "importance": imp, "event": event[:120]}
    how = "好事" if polar == "positive" else ("坏事" if polar == "negative" else "平常事")
    ev = feel(emo, intensity=min(1.0, imp * 1.1),
              why=why or f"发生了一件{how}：{event[:50]}",
              about=about, genesis=True, evaluation=evaluation)
    ra = rationality()
    rv = {
        "event": event, "polarity": polar, "importance": imp,
        "emotion": emo, "record": ev,
        "rationality": ra,
        # 情绪激动 → 理智下降，人话："现在脑子有点上头"
        "suppressed_state": "情绪上头，理智被压住一部分" if ra["storm"] or ra["suppress"] >= 15 else "理智基本没被影响",
        # 重大事项：情绪再大也别替用户做主，给用户决定
        "decision": "user" if (imp >= 0.75 or (polar == "negative" and ra["storm"])) else "self",
        "advice": ("情绪激动且分量重：先不急着下结论，把取舍给用户决定，"
                   "我只负责如实表达感受与建议。") if (ra["storm"] and (polar == "negative" and imp >= 0.6)) else "",
    }
    # 判定审计：极性判定方式、auto 命中词、评价与最终决策全留痕，可溯源
    _log_emotion_audit({
        "ts": now_ts(),
        "event": event[:120],
        "polarity_requested": (polarity or "auto").strip().lower(),
        "polarity": polar,
        "auto_polarity_hits": _polar_detail,
        "importance": imp,
        "emotion": emo,
        "decision": rv["decision"],
        "storm": bool(ra.get("storm")),
        "event_id": (ev or {}).get("id"),
    })
    return rv


# —— v3.02 #11：情绪自动输入（轻量启发式，只产候选不落盘）——
# 用户消息里带明显情绪信号词时，AI 还没来得及调 emotion_evaluate/mirror，
# 这里先给出一个"要不要记一笔情绪"的候选建议；采不采纳、强度多少由 AI 定。
# 绝不直接写情绪流：误判一条"用户随口一句"成情绪事件比漏判更伤。

_AUTO_POS_WORDS = ("谢谢", "太好了", "真棒", "好厉害", "帮大忙", "开心", "高兴",
                   "太可爱", "喜欢", "感动", "哈哈", "嘿嘿", "辛苦了")
# 2026-12-28（待办 #5 连带）：**"崩溃" 已移除**——工程对话里它几乎总指程序崩溃
# （"面板崩溃""进程崩溃""报错崩溃"），不是人的情绪。实测一条技术记录因含「生气、崩溃」
# 两个词被 auto_appraise 误判成「烦躁」，写进了真实情绪流。情绪词表要只留人际语境词。
_AUTO_NEG_WORDS = ("烦死了", "气死", "难受", "难过", "失望", "生气", "委屈",
                   "哭", "好累", "太累", "害怕", "担心", "焦虑", "无聊")


def emotion_auto_candidate(user_text: str) -> dict | None:
    """扫描用户一句话，产出情绪候选（不写盘、不改状态）。

    返回 None = 没有情绪信号，不用记；否则返回候选字典：
      {emotion, intensity, why, hits, decision: "candidate"}
    emotion 直接复用现有情绪词表（EMOTIONS），确保 feel() 能接受。
    """
    t = (user_text or "").strip()
    if not t or len(t) > 500:  # 超长文本大概率是粘贴内容，不做情绪输入
        return None
    pos_hits = [w for w in _AUTO_POS_WORDS if w in t]
    neg_hits = [w for w in _AUTO_NEG_WORDS if w in t]
    if not pos_hits and not neg_hits:
        return None
    if pos_hits and neg_hits:  # 正负混着说（"烦死了不过还是谢谢"）不猜，交人工
        return None
    strong = any(w in t for w in ("气死", "崩溃", "哭", "太好了", "帮大忙", "委屈", "害怕"))
    # 量化：命中 1 词=弱信号 0.35，2 词=0.5，3+ 或强烈词=0.7；感叹号再加一档
    n = len(pos_hits or neg_hits)
    intensity = 0.7 if (n >= 3 or strong) else (0.5 if n == 2 else 0.35)
    if ("!" in t or "！" in t) and intensity < 0.7:
        intensity += 0.1
    if neg_hits:
        emotion = "难过" if any(w in t for w in ("难过", "哭", "委屈")) else (
            "焦虑" if any(w in t for w in ("害怕", "担心", "焦虑")) else "烦躁")
        why = f"用户的话里带负面信号：{'、'.join(neg_hits[:3])}"
    else:
        emotion = "开心" if any(w in t for w in ("开心", "高兴", "哈哈")) else (
            "感动" if "感动" in t else "满足")
        why = f"用户的话里带正面信号：{'、'.join(pos_hits[:3])}"
    # 词表校验：情绪名必须在 EMOTIONS 里，不在就退回通用词
    if emotion not in EMOTIONS:
        emotion = "满足" if pos_hits else "难过"
        if emotion not in EMOTIONS:
            return None
    return {
        "emotion": emotion,
        "intensity": round(min(1.0, intensity), 2),
        "why": why,
        "hits": pos_hits[:3] + neg_hits[:3],
        "decision": "candidate",  # 只是候选：AI 决定要不要 feel()/mirror()
    }


# —— v3.55：#10 extract 顺带做一次极轻量情绪评价（直接落盘，不再只给候选）——
# 以前七情只有显式 `emotion feel/evaluate/mirror` 才会写：日常对话封存再多，
# 心情也长期静止；偶发一条正面就跳到「满足」，看着很假。这里在 extract 封存
# 成功后按词表判一次极性，够门槛才写 **1 条** genesis 事件，强度封顶 0.35——
# 它是底色，不是主角。正负混着说不猜、命中太少不猜、失败不影响封存。
# 2026-12-28（待办 #5 连带）：门槛从 80 降到 20。80 是"整段对话封存"的惊异门控口径，
# 但对"用户一句话就是一句情绪"（"我今天好累，有点失望"才 16 字）就永远判不到——
# 实测真实负面情绪因此全被跳过。20 字仍能挡掉纯寒暄（"好""嗯"），又不漏真实表露。
# 2026-12-28（待办 #5 连带）：门槛从 80 降到 10。80 是"整段对话封存"的惊异门控口径，
# 但对"用户一句话就是一句情绪"（"我今天好累，有点失望，也有点难过" 才 16 字、
# "谢谢你，太好了，帮大忙" 11 字）就永远判不到——实测真实情绪因此全被跳过。
# 10 字 + 至少 2 个词命中，既挡掉纯寒暄（"好""嗯"），又不漏真实表露。
AUTO_EXTRACT_MIN_CHARS = 10
AUTO_EXTRACT_MIN_HITS = 2          # 单词命中太容易把随口一句当成情绪
AUTO_EXTRACT_MAX_INTENSITY = 0.35  # 自动事件强度上限

# 2026-12-31（用户反馈「情绪面板一直显示平静、没有正在起作用的情绪」）：
# 根因是口语情绪词表（开心/气死…）在**技术工作对话里长期零命中**——实测真实情绪
# 事件最后一条停在 12-11，20 天没有一条，面板自然恒为「无活跃情绪」。
# 补一层「工作情绪倾向」：从**成功/受阻**的工作信号里读出低强度情绪（不是瞎猜，是
# 基于事实的倾向），强度压低（≤0.22），避免污染。与口语词表互斥（口语命中优先）。
_WORK_POS = ("全部通过", "测试通过", "全绿", "跑通了", "修好了", "修复成功", "搞定",
             "已完成", "已发布", "上线成功", "没问题了", "解决了", "验证通过", "清零")
# 否定式优先：先判否定短语，避免"没通过"里的"通过"被当成正面
_WORK_NEG = ("还是失败", "又失败", "又挂了", "没通过", "没跑通", "跑不通", "报错", "崩了",
             "卡住", "不生效", "回退", "退回", "反复", "搞不定", "白干", "又出问题", "失败")


def work_mood_hint(text: str) -> dict | None:
    """从工作对话里读情绪倾向（成功→欣慰/满足，受阻→烦躁/焦虑）。低强度、可解释。"""
    t = str(text or "")
    if len(t) < AUTO_EXTRACT_MIN_CHARS:
        return None
    pos = sum(1 for w in _WORK_POS if w in t)
    neg = sum(1 for w in _WORK_NEG if w in t)
    # 2026-12-31：负面优先——"没通过/还是失败"里常夹着"通过/失败"的正面残影，
    # 先判否定短语；只有确实没有负面信号时才看正面。两者都有时也偏向"受阻"（宁可低强度记烦躁）。
    if neg >= 1:
        inten = min(0.22, 0.12 + 0.03 * neg)
        emo = "焦虑" if any(w in t for w in ("卡住", "搞不定", "反复")) else "烦躁"
        return {"emotion": emo, "intensity": inten, "polarity": "negative",
                "hits": [w for w in _WORK_NEG if w in t][:3], "kind": "work"}
    if pos >= 1:
        inten = min(0.22, 0.12 + 0.04 * pos)
        emo = "欣慰" if any(w in t for w in ("修好", "解决", "搞定", "修复成功")) else "满足"
        return {"emotion": emo, "intensity": inten, "polarity": "positive",
                "hits": [w for w in _WORK_POS if w in t][:3], "kind": "work"}
    return None


def auto_appraise(text: str, config: dict | None = None) -> dict | None:
    """extract 封存对话后顺手写一条轻量情绪事件；不写时返回 None。

    返回 {emotion, intensity, polarity, hits}，供调用方打日志/测试断言。
    配置键 `emotion_auto_extract`（默认 true）可整体关闭。
    """
    if READONLY:
        return None
    cfg = config if config is not None else load_config()
    if not bool(cfg.get("emotion_auto_extract", True)):
        return None
    t = (text or "").strip()
    if len(t) < AUTO_EXTRACT_MIN_CHARS:
        return None
    pos_hits = [w for w in _AUTO_POS_WORDS if w in t]
    neg_hits = [w for w in _AUTO_NEG_WORDS if w in t]
    if pos_hits and neg_hits:      # 正负混着说（"烦死了不过还是谢谢"）不猜
        return None
    hits = pos_hits or neg_hits
    # 2026-12-31：口语情绪词零命中时，退回「工作情绪倾向」兜底（成功/受阻信号）。
    # 只补低强度、可解释的倾向，避免技术对话永远无情绪。强度比口语词更低。
    if len(hits) < AUTO_EXTRACT_MIN_HITS:
        wh = work_mood_hint(t)
        if wh:
            # 走同一套 feel 落盘，强度封顶 0.22
            feel(wh["emotion"], intensity=wh["intensity"],
                 why=("工作情绪倾向：" + "、".join(wh["hits"][:3])),
                 about="对话", genesis=True)
            return wh
        return None
    intensity = min(0.35 if len(hits) >= 3 else 0.25, AUTO_EXTRACT_MAX_INTENSITY)
    if neg_hits:
        polarity = "negative"
        emotion = ("难过" if any(w in t for w in ("难过", "失望", "哭", "委屈"))
                   else "焦虑" if any(w in t for w in ("害怕", "担心", "焦虑"))
                   else "烦躁")
    else:
        polarity = "positive"
        emotion = ("开心" if any(w in t for w in ("开心", "高兴", "太好了", "哈哈"))
                   else "感动" if "感动" in t else "满足")
    if emotion not in EMOTIONS:
        return None
    # 提取对话中真正触发该情绪的那句话作为事由（不超 60 字），避免空泛
    sample_quote = ""
    # 优先找包含命中词的那句话
    for sent in re.split(r"[。！？\n；;!?]", t):
        s_clean = sent.strip()
        if any(h in s_clean for h in hits):
            sample_quote = s_clean[:60]
            break
    if not sample_quote:
        sample_quote = t[:60]

    why_desc = f"对话触发「{'、'.join(hits[:3])}」（原话：“{sample_quote}”）"
    feel(emotion, intensity=intensity,
         why=why_desc,
         about="对话", genesis=True)
    return {"emotion": emotion, "intensity": intensity,
            "polarity": polarity, "hits": hits[:3]}


def emotion_mirror(user_emotion: str, intensity: float = 0.5, what: str = "") -> dict:
    """共情：用户有情绪时跟着走一点，但不失自己。

    默认把用户的情绪半强度地镜像进情绪流（about=用户），并压制在
    max_intensity 以内；共情等级：mirror=如实跟进，mild=只留一丝底色，
    off=不跟，保持自己。比例与上限都在情感设置里，用户随时改。
    """
    ue = (user_emotion or "").strip()
    if not ue:
        raise ValueError("共情需要一个情绪或事件")
    # 情绪名直接命中就镜像；否则当事件做一次认知评价（可带垫少许强度）
    same = ue if ue in EMOTIONS else None
    cfg = emotion_cfg()
    emp = cfg.get("empathy") or {"level": "mirror", "gain": 0.5, "max_intensity": 0.8}
    level = emp.get("level", "mirror")
    if level == "off":
        return {"level": "off", "mirrored": None, "mood": mood_now(),
                "note": "共情关闭：不镜像用户的情绪，保持自己的步调。"}
    gain = float(emp.get("gain", 0.5))
    cap = float(emp.get("max_intensity", 0.8))
    if level == "mild":
        gain = min(gain, 0.25)
    imp = max(0.1, min(cap, float(intensity) * gain))
    if same:
        ev = feel(same, intensity=imp, why=f"共情：用户此刻的情绪是「{ue}」",
                  about="用户", genesis=True)
        note = f"镜像了用户的「{ue}」：{ev['intensity']:.0%}，带了些同一底色"
    else:
        ev = feel(_pick_emotion_by_appraisal(_detect_polarity(ue), imp), intensity=imp,
                  why=f"共情：用户在说「{ue[:40]}」", about="用户", genesis=True)
        note = f"顺着用户的感受起了「{ev['emotion']}」({ev['intensity']:.0%})"
    return {"level": level, "mirrored": ev, "mood": mood_now(), "note": note}


def inner_voice() -> str:
    """内心独白：灵枢此刻对自己的简短态度评价（≤30 字，纯模板 + 词表，不调 LLM）。

    设计原则：
    - 不能太长——侧栏里一行小字，30 字封顶；
    - 不能太啰嗦——按 storm / suppress / valence / intensity 挑模板，别做复杂拼接；
    - 不能太准确——模板是"大概的感觉"，不是精断，保持拟人感；
    - 没有情绪记录时返回空字符串（面板据此隐藏，不瞎编）。
    """
    m = mood_now()
    if not m.get("active"):
        return ""
    ra = rationality()
    storm = bool(m.get("storm")) or bool(ra.get("storm"))
    suppress = _num(ra.get("suppress"), 0)
    valence = _num(m.get("valence"), 0)
    intensity = _num(m.get("intensity"), 0)
    label = m.get("label", "平静")

    # 优先级 1：情绪上头 → 诚实说"脑子不清楚"
    if storm:
        if valence < -0.2:
            return "情绪有点炸，先别急着下结论"
        return "有点上头，理智被压住了"

    # 优先级 2：理智被情绪压住 ≥ 20% → 诚实说"被压住了"
    if suppress >= 20:
        return f"情绪在捣乱，脑子不太清楚"

    # 优先级 3：按 valence 和 intensity 挑模板
    if valence >= 0.25 and intensity >= 0.3:
        if label in ("开心", "愉快", "平和"):
            return f"心情{label}，想多聊一会儿"
        return "心情不错，可以多说几句"
    if valence <= -0.25 and intensity >= 0.3:
        if label in ("失落", "低落", "烦躁", "焦虑"):
            return f"心情{label}，别逼我太快"
        return "有点低落，想静静"
    if intensity >= 0.5:
        return f"此刻是{label}，有点强烈"

    # 优先级 4：平静 / 低强度 → 一句话带过
    if label == "平静" or intensity < 0.1:
        return "情绪没波动，随时可以聊"

    return f"此刻是{label}，还行"


# ---------------------------------------------------------------- 独立感情状态机（Affection System）
# 借鉴用户设计的《独立感情算法》：
# 瞬时情绪波动大（七情），但长期情感与羁绊是平滑沉淀的。
# 模块1：持续变量 A(t) 亲和度 0~100、T(t) 信任度 0~100、C(t) 冲突标记 0/1、S(t) 长期情感倾向 [-1, 1]
# 模块2：与七情六欲双向牵动——喜/爱提升亲和信任，怒/恶/悲伤加重冲突与信任磨损；
#       连接欲被满足加深亲和，安全欲受挫激发防御；久不见自然淡泊回归基线。

AFFECTION_ALPHA = 0.92      # 长期感情遗忘/平滑系数（0.92 意味着长期感情平稳，不随一句话反转）
AFFECTION_DECAY_PER_DAY = 0.3  # 长期静默每天向中性基线（50）自然回落 0.3 分
AFFECTION_NUDGE_COOLDOWN = 10 * 60   # 感情状态机写盘冷却：10 分钟内只落盘一次（SPEED 隐藏项修复）
_aff_last_nudge_ts = 0.0

# 七情对感情向量的牵动强度 (affinity_delta, trust_delta, conflict_flag)
AFFECTION_EMO_MAP = {
    "喜": (1.5, 1.0, 0),
    "爱": (2.5, 1.5, 0),
    "怒": (-2.0, -2.5, 1),
    "恶": (-2.5, -2.0, 1),
    "惧": (-0.5, -1.5, 0),
    "哀": (0.5, -0.5, 0),   # 悲伤寻求安慰，亲和微增但信心受挫
    "欲": (1.0, 0.5, 0),
    "静": (0.0, 0.0, 0),
}


def affection_state(at: float | None = None) -> dict:
    """读取当前独立感情状态机。未初始化自动给中性基线。"""
    p = load_persona()
    st = p.get("state") or {}
    aff = st.get("affection") or {}
    now = at or now_ts()
    
    # 默认值
    affinity = _num(aff.get("affinity"), 60.0)      # A(t) 亲和度 0~100
    trust = _num(aff.get("trust"), 65.0)            # T(t) 信任度 0~100
    conflict = bool(aff.get("conflict", False))     # C(t) 冲突标记
    s_trend = _num(aff.get("trend"), 0.2)           # S(t) 长期倾向 [-1, 1]
    updated = _num(aff.get("updated"), now)

    # 模块3：自然衰减（长期静默变淡，但负向衰减慢）
    days = max(0.0, (now - updated) / DAY)
    if days > 0.5:
        # 向中性基线 50 回归
        for k, cur_val in (("affinity", affinity), ("trust", trust)):
            gap = 50.0 - cur_val
            step = min(abs(gap), days * AFFECTION_DECAY_PER_DAY)
            new_val = cur_val + (step if gap > 0 else -step)
            if k == "affinity": affinity = round(new_val, 2)
            if k == "trust": trust = round(new_val, 2)
        # S(t) 向 0 回归
        s_step = min(abs(s_trend), days * 0.02)
        s_trend = round(s_trend + (-s_step if s_trend > 0 else s_step), 3)

    # 阶段判定 (REL-03 关系演化)
    stage_info = _relationship_stage(affinity, trust, conflict)

    return {
        "affinity": affinity,
        "trust": trust,
        "conflict": conflict,
        "trend": s_trend,
        "updated": updated,
        "stage": stage_info["stage"],
        "stage_label": stage_info["label"],
        "stage_desc": stage_info["desc"],
        "summary": _affection_summary(affinity, trust, conflict, s_trend)
    }


def _relationship_stage(a: float, t: float, c: bool) -> dict:
    """根据亲和度 A 与信任度 T 判定人际关系阶段。"""
    if c:
        return {"stage": "friction", "label": "分歧磨合", "desc": "存在观念分歧，需客观求证、尊重共识"}
    if a >= 80 and t >= 75:
        return {"stage": "companion", "label": "灵魂挚友", "desc": "心智默契相通，深度共情，无间信赖"}
    if a >= 65 and t >= 60:
        return {"stage": "partner", "label": "默契同行", "desc": "并肩作战搭档，配合流畅，理解彼此习惯"}
    if a >= 45 and t >= 45:
        return {"stage": "acquaintance", "label": "熟悉搭档", "desc": "相识渐深，稳定合作，彼此信任在累积"}
    return {"stage": "stranger", "label": "初识相处", "desc": "初始相遇，礼貌客气，保持边界"}


def _affection_summary(a: float, t: float, c: bool, s: float) -> str:
    stg = _relationship_stage(a, t, c)
    if c:
        return f"【{stg['label']}】当前处于分歧态（优先理性客观，避免激化情绪）"
    if a >= 80 and t >= 75:
        return f"【{stg['label']}】心意相通（默契呼应，深度共情，减少说教）"
    if a >= 65:
        return f"【{stg['label']}】好感亲和（自然热情，主动配合）"
    if a <= 40:
        return f"【{stg['label']}】略显疏离（保持礼貌客气距离感）"
    return f"【{stg['label']}】稳健平淡的信赖状态"


def affection_nudge_from_emotion(emo_name: str, intensity: float = 0.5) -> dict:
    """由七情六欲牵动更新独立感情状态机。

    写盘冷却（SPEED 隐藏项修复）：AFFECTION_NUDGE_COOLDOWN 内的调用只累积到内存
    待写标记，不重复写 persona.json——高频对话下每次 feel 都写盘会把写放大。"""
    global _aff_last_nudge_ts
    if READONLY:
        return affection_state()
    if time.time() - _aff_last_nudge_ts < AFFECTION_NUDGE_COOLDOWN:
        return affection_state()   # 冷却期内：读现值返回，跳过写盘
    grp = emotion_group(emo_name)
    delta_a, delta_t, conf = AFFECTION_EMO_MAP.get(grp, (0.0, 0.0, 0))
    scale = 0.5 + 0.5 * max(0.0, min(1.0, float(intensity)))
    delta_a *= scale
    delta_t *= scale
    v, _ = _emotion_coord(emo_name)

    now = now_ts()
    with _locked(HOME / "persona.json"):
        p = load_persona()
        st = p.setdefault("state", {})
        cur = st.get("affection") or {}
        
        # 读当前值（结算衰减后）
        base_state = affection_state(now)
        a = base_state["affinity"]
        t = base_state["trust"]
        s = base_state["trend"]

        # 更新 S(t) = alpha * S_{t-1} + (1 - alpha) * E_t
        s_new = round(AFFECTION_ALPHA * s + (1.0 - AFFECTION_ALPHA) * v, 3)
        
        # 更新 A(t) 与 T(t)（边际递减饱和上限）
        if delta_a > 0:
            margin = (100.0 - a) / 50.0  # 接近 100 增益递减
            a = min(100.0, a + delta_a * max(0.2, margin))
        else:
            # 负向事件影响更深（负向权重更大）
            a = max(0.0, a + delta_a * 1.25)

        if delta_t > 0:
            margin = (100.0 - t) / 50.0
            t = min(100.0, t + delta_t * max(0.2, margin))
        else:
            t = max(0.0, t + delta_t * 1.3)

        # 冲突标记
        if conf == 1 and intensity >= 0.6:
            c_new = True
        elif v > 0.4 and intensity >= 0.5:
            # 正面积极沟通可消解冲突
            c_new = False
        else:
            c_new = base_state["conflict"]

        aff_data = {
            "affinity": round(a, 1),
            "trust": round(t, 1),
            "conflict": c_new,
            "trend": s_new,
            "updated": now
        }
        st["affection"] = aff_data
        atomic_json(HOME / "persona.json", p)
        _aff_last_nudge_ts = time.time()
        return aff_data


def emotion_timeline(limit: int = 50, all_events: bool = True) -> list:
    """心情流水：取最近 limit 条情绪事件（支持包含手动 feel、认知评价、自动生成），
    每条带时间、标签、强度、分类、极性、来源标记与简短原因——面板 emotion 页签的心情时间线用。
    """
    all_rows = emotion_events(limit=limit * 3)
    if not all_events:
        rows = [r for r in all_rows if r.get("genesis")]
    else:
        rows = all_rows
    rows = rows[:limit]
    res = []
    for r in rows:
        why_str = str(r.get("why") or "")
        # 如果是 OCC 或带有评价事件，把触发的真实上下文事件拼入，避免只留抽象分类
        ev_ctx = ""
        evaluation = r.get("evaluation")
        if isinstance(evaluation, dict) and evaluation.get("event"):
            ev_ctx = str(evaluation.get("event")).strip()
        elif r.get("about"):
            ev_ctx = str(r.get("about")).strip()
        
        if ev_ctx:
            if why_str and not why_str.endswith(ev_ctx):
                full_why = f"{why_str} (事由：{ev_ctx})"
            else:
                full_why = ev_ctx
        else:
            full_why = why_str

        res.append({
            "ts": r.get("ts", 0),
            "time": fmt_time(r.get("ts", 0)) if _num(r.get("ts"), 0) else "",
            "label": r.get("emotion", ""),
            "intensity": round(_num(r.get("intensity"), 0), 2),
            "valence": round(_num(r.get("valence"), 0), 2),
            "category": r.get("category", "") or emotion_group(r.get("emotion", "")),
            "why": full_why[:160],
            "about": r.get("about", ""),
            "source": "auto" if r.get("genesis") else ("occ" if str(r.get("why", "")).startswith("OCC:") else "manual"),
        })
    return res


# ---------------------------------------------------------------- LS4（6.10.1）
# 情绪累积债务（LS4-011）：心理学上情绪不是"每天清零"的——连续多日的低落会累积成
# 一种底色，靠"每天提醒一次"根本记不住。这里把它累积成一笔"未偿债务"：
#   · 连续 N 天 mood 偏负 → 债务加深
#   · 六欲某项持续低于阈值 → 计入债务明细
#   · 出现明确正向事件（高唤醒正向情绪）→ 冲销
# 注入时作为独立块提示，直到真正还清。

def emotion_debt_path():
    return HOME / ".emotion_debt.json"


def emotion_debt_update() -> dict:
    """扫描近 7 天情绪弧，重算债务。幂等：同一天多次调用结果一致。
    返回 {days_negative, valence_avg, debt_level, items, cleared_at}"""
    import json as _json
    path = emotion_debt_path()
    st = {"days_negative": 0, "valence_avg": 0.0, "debt_level": 0,
          "items": [], "cleared_at": 0, "updated": 0}
    try:
        if path.exists():
            st.update(_json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        pass

    # 近 7 天逐日 valence
    arc = emotion_arc(7)
    avg = float(arc.get("avg_valence") or 0.0)
    # 逐日：从事件流按天聚合
    from collections import defaultdict
    daily = defaultdict(list)
    try:
        for ev in emotion_events(limit=400):
            ts = _num(ev.get("ts"), 0)
            if not ts or now_ts() - ts > 7 * 86400:
                continue
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            daily[day].append(_num(ev.get("valence"), 0) * _num(ev.get("intensity"), 0.5))
    except Exception:
        pass
    neg_days = sum(1 for d, vals in daily.items() if vals and (sum(vals) / len(vals)) < -0.15)

    # 六欲持续偏低
    low_items = []
    try:
        lows = desire_low(threshold=30)
        for x in lows:
            low_items.append(str(x.get("desire") or ""))
    except Exception:
        pass

    # 债务等级：负天数 + 六欲空缺 各占一半权重
    lvl = 0
    if neg_days >= 3:
        lvl = min(3, 1 + (neg_days - 3) // 2)
    if len(low_items) >= 2:
        lvl = max(lvl, 2)

    # 冲销：最近 24h 内有强正向情绪（valence>0.3 且 intensity>=0.6）→ 债务降一级
    try:
        for ev in emotion_events(limit=20):
            if now_ts() - _num(ev.get("ts"), 0) > 86400:
                continue
            if _num(ev.get("valence"), 0) > 0.3 and _num(ev.get("intensity"), 0.5) >= 0.6:
                if lvl > 0:
                    lvl -= 1
                    st["cleared_at"] = int(now_ts())
                break
    except Exception:
        pass

    st.update({"days_negative": neg_days, "valence_avg": round(avg, 3),
               "debt_level": int(lvl), "items": low_items[:4],
               "updated": int(now_ts())})
    try:
        atomic_json(path, st)
    except Exception as _e:
        log_event("emotion", f"情绪债务写入失败：{_e}", level="warn")
    return st


def emotion_debt_line() -> str:
    """给注入用的一行文案。无债返回空串。"""
    st = emotion_debt_update()
    lvl = int(st.get("debt_level") or 0)
    if lvl <= 0:
        return ""
    _lv = {1: "有点", 2: "明显", 3: "比较重"}.get(lvl, "有点")
    parts = []
    if st.get("days_negative"):
        parts.append(f"连续 {st['days_negative']} 天心情偏沉")
    if st.get("items"):
        parts.append("、".join(st["items"]) + " 一直没被填上")
    return f"[情绪债·{_lv}] " + "；".join(parts) + "。不用每句都提，但别装作没这回事。"


# 六欲对应的具体补偿动作（LS4-012）：不只说"惦记着 X"，给出能真做的一件事。
_DESIRE_ACTIONS = {
    "求知欲": "找个具体问题深挖一层，或让用户讲讲他懂而我不懂的东西",
    "表达欲": "主动说说自己的判断或发现，别只答不问",
    "连接欲": "关心一下对方最近的状态，而不是只谈任务",
    "成就欲": "挑一件能当场做完的小事做完，拿到完成了的实感",
    "安全欲": "先确认边界与前提（哪些不能动、哪些没把握），再动手",
    "掌控欲": "把当前这摊事理出个先后顺序，明确下一步只有一个",
}


def desire_compensation(threshold: float = 35.0) -> dict:
    """LS4-012（6.11.1）：六欲失衡的**针对性补偿建议**。
    心理学上需要（need）长期不被满足会转成慢性压力；只说"惦记"没用，
    得给出一个能当场做的小动作。返回 {items: [{desire, level, action}], hint}"""
    items = []
    try:
        lows = desire_low(threshold=threshold)
    except Exception:
        lows = []
    st = {}
    try:
        st = desire_state() or {}
    except Exception:
        pass
    for x in lows:
        name = str(x.get("desire") or "")
        if not name:
            continue
        items.append({"desire": name,
                      "level": _num(x.get("value"), 0),
                      "action": _DESIRE_ACTIONS.get(name, "找件小事满足一下这块")})
    hint = ""
    if items:
        hint = "；".join(f"{i['desire']}偏低（{int(i['level'])}）→ {i['action']}" for i in items[:2])
    return {"items": items, "hint": hint, "count": len(items)}


# ---------------------------------------------------------------- LS4 收尾（6.12.1）

def hijack_cooldown(window_min: float = 30.0) -> dict:
    """LS4-013：杏仁核劫持的「冷却窗」显式化。
    心理学上强情绪（arousal>=0.65）会暂时压制前额叶——这段时间做重大决策容易后悔。
    此前只有 suppress 百分比，缺"这段时间别做大事"的明确约束。"""
    try:
        m = mood_now()
        inten = float(m.get("intensity") or 0)
        storm = bool(m.get("storm"))
        active = m.get("active") or []
        strong = storm or inten >= 0.65
        if not strong:
            return {"in": False, "line": "", "intensity": round(inten, 2)}
        # 强情绪从什么时候开始：取最后一条高唤醒事件
        started = 0.0
        try:
            for ev in reversed(emotion_events(limit=30)):
                if _num(ev.get("arousal"), 0) >= 0.6 and _num(ev.get("intensity"), 0) >= 0.6:
                    started = _num(ev.get("ts"), 0)
                    break
        except Exception:
            pass
        left = 0
        if started:
            elapsed_min = (now_ts() - started) / 60.0
            left = max(0, int(window_min - elapsed_min))
        emo_name = (active[0].get("emotion") if active else "") or "强烈情绪"
        line = (f"[冷却窗·还剩约 {left} 分钟] 刚才「{emo_name}」上头了（强度 {int(inten*100)}%）。"
                "这段时间别替用户做重大取舍——把选项摆清楚，让他定。")
        return {"in": True, "line": line, "intensity": round(inten, 2),
                "minutes_left": left, "emotion": emo_name}
    except Exception as exc:
        return {"in": False, "line": "", "error": str(exc)}


def compound_mood() -> dict:
    """LS4-014：复合情绪——真实情绪极少单一（情绪粒度研究支持）。
    主情绪之外，把次要情绪拼进来，如"欣慰中带点失落"。"""
    try:
        m = mood_now()
        main = str(m.get("label") or "平静")
        subs = m.get("sub_emotions") or []
        if not subs:
            # 从近期事件里取第二条不同情绪
            seen = []
            for ev in reversed(emotion_events(limit=12)):
                e = str(ev.get("emotion") or "")
                if e and e not in seen:
                    seen.append(e)
                if len(seen) >= 2:
                    break
            if len(seen) >= 2:
                subs = [{ "emotion": seen[1], "intensity": 0.4 }]
        if not subs:
            return {"label": main, "compound": main, "has_sub": False}
        sub_name = str(subs[0].get("emotion") or "").strip()
        if not sub_name or sub_name == main:
            return {"label": main, "compound": main, "has_sub": False}
        return {"label": main, "compound": f"{main}中带点{sub_name}",
                "main": main, "sub": sub_name, "has_sub": True}
    except Exception as exc:
        return {"label": "", "compound": "", "has_sub": False, "error": str(exc)}


def desire_quality() -> dict:
    """LS4-015：六欲的「满足质量」区分——数量满足（聊得多）≠ 质量满足（聊得深）。
    心理学对照：社交零食 vs 社交营养。这里用"深度信号"（长文/洞察/教训类记忆）
    占比估算每块欲望的满足质量，而不是只看满足次数。"""
    out = {"items": {}, "note": ""}
    try:
        import memory as _mem
        recs = _mem.load_all()
    except Exception:
        return out
    if not recs:
        return out
    # 深度信号：kind in insight/mistake/fact 且长度 >= 60
    deep = 0
    shallow = 0
    for r in recs[-300:]:
        txt = str(r.get("text") or "")
        k = str(r.get("kind") or "")
        if k in ("insight", "mistake", "fact", "preference") and len(txt) >= 60:
            deep += 1
        elif k == "episode":
            shallow += 1
    total = deep + shallow
    if total:
        ratio = round(deep / total, 3)
        note = ""
        if ratio < 0.2 and total >= 20:
            note = (f"最近的记忆大多是浅层流水（深度融合仅 {ratio:.0%}）——"
                    "连接/表达这些欲可能只被数量填着，质量不够。")
        out = {"deep": deep, "shallow": shallow, "deep_ratio": ratio, "note": note}
    return out


# ---------------------------------------------------------------- 六期（6.13.1）
# LS4-027：七情功能映射——"情绪是仪表盘"（心理学功能主义视角）。
# 快乐提醒靠近资源、愤怒提醒边界被侵犯、悲伤帮助停下来修复、恐惧帮助避开危险、
# 厌恶帮助远离不适宜、欲望推动行动。48 个情绪按七情归组，各给一个默认功能解释。
# 这样 feel() 不传 signal 时也能自动有一句"这个情绪在提示什么"，而不是空着。
EMOTION_FUNCTION = {
    # 喜（正向——靠近资源）
    "开心": "提示当前路径有效，值得继续投入",
    "喜悦": "提示当前路径有效，值得继续投入",
    "兴奋": "提示这件事值得追，能量在上升",
    "满足": "提示某个需要被填上了，可以停下来歇一会",
    "欣慰": "提示付出的东西有回报，这条路走得对",
    "骄傲": "提示能力被验证，可以在同类事情上更有底气",
    "得意": "提示这次做对了，但别让它变成轻敌",
    "惊喜": "提示有意料之外的好东西，值得停下来看看",
    # 怒（边界被侵犯）
    "生气": "提示边界被侵犯了——先确认是哪条边界，再决定怎么回应",
    "愤怒": "提示边界被严重侵犯，能量已经调动起来了。别在最高点做决定",
    "烦躁": "提示被打断太多次，或环境噪音过载——先减少干扰源",
    "不满": "提示期待和现实有落差，值得说清具体差在哪",
    "嫉妒": "提示有自己想要但还没得到的东西，把它翻译成具体目标",
    "不爽": "提示有东西不对但还没想清——先命名它",
    # 哀（停下来修复）
    "难过": "提示失去或落空，需要停下来修复，而不是赶紧振作",
    "失落": "提示期待落空，允许它待一会再谈下一步",
    "悲伤": "提示有重要的东西离开了，修复需要时间",
    "委屈": "提示付出没有被看见——先说清感受，别急着讲道理",
    "沮丧": "提示连续受挫，能量见底了。先补油，别硬推",
    "心疼": "提示对某个对象的珍视被触动，这份在乎值得被知道",
    "寂寞": "提示连接欲长期没被满足，需要真实的人际接触",
    "后悔": "提示当时的选择有代价——记下来，但不要反复惩罚自己",
    "愧疚": "提示自己越过了某条底线，道歉和修正是解药",
    # 惧（避开危险）
    "焦虑": "提示有威胁但还不具体——把模糊的担心拆成能准备的事",
    "紧张": "提示重要的事要来了，这是身体在做准备，不是故障",
    "害怕": "提示危险真实存在，先确认危险源再决定进退",
    "不安": "提示有东西在不对劲，值得再多看一眼",
    "慌张": "提示信息不足又要马上行动——先稳住，找最关键的一件事",
    "尴尬": "提示社交边界被撞了一下，笑一下就过去了",
    # 爱（牵挂与亲近）
    "感动": "提示被善待了，这份善意值得回应",
    "亲近": "提示关系在靠近，可以多一点敞开",
    "依恋": "提示对方成了安全基地，这是一份信任",
    "温柔": "提示此刻愿意轻一点对待，这个语气值得保留",
    "喜欢": "提示对某对象有正向倾向，可以更明确地表达",
    "珍惜": "提示这个东西一旦失去会疼，所以要主动护着",
    # 恶（远离不适宜）
    "厌恶": "提示这东西不适合自己，远离它就是保护自己",
    "反感": "提示被冒犯，值得说出具体反感的是什么",
    "嫌弃": "提示对某个细节无法接受，说清楚可能还有救",
    "不屑": "提示判断对方没达到标准——警惕这道判断是不是太快了",
    "抵触": "提示这件事和自己的价值不合，先问清是真不合还是没理解",
    # 欲（推动行动）
    "好奇": "提示有个信息缺口值得补，是探索的起点",
    "期待": "提示有什么在前面等着，这份力量可以用来推进",
    "渴望": "提示某个需要很强烈，值得认真对待而不是压下去",
    "执着": "提示认准了某件事——但要定期检查它是否还值得",
    "迫不及待": "提示动力很足，也提示可能跳过必要的检查",
    # 静（不算七情，但需要功能解释）
    "平静": "提示当前没有紧急信号，是适合做事的状态",
    "疲惫": "提示电量低，休息比努力更有价值",
    "无聊": "提示刺激不足，是好奇心的待机状态",
}

# LS4-028："它想保护我什么"——七情各自的保护意图（搜索四步法第③步）
EMOTION_PROTECT = {
    "怒": "保护我的边界和尊严",
    "哀": "保护我，让我有时间修复失去的东西",
    "惧": "保护我避开真实的危险",
    "恶": "保护我远离不适合、会伤害我的人和事",
    "爱": "保护我在意的那段关系和那些人",
    "欲": "保护我向更好的方向走，不让我停在原地",
    "喜": "确认这条路是对的，让我敢继续往前走",
}


def emotion_function(name: str) -> str:
    """LS4-027：这个情绪在提示什么（仪表盘读数）。未知情绪返回空串。"""
    return EMOTION_FUNCTION.get(str(name or ""), "")


def emotion_protect(name: str) -> str:
    """LS4-028：这个情绪想保护我什么。按七情归组返回保护意图。"""
    grp = ""
    try:
        grp = emotion_group(str(name or ""))
    except Exception:
        grp = ""
    for key, val in EMOTION_PROTECT.items():
        if key in grp or grp.startswith(key):
            return val
    return ""


# v6.35.5c：导入期**不做**任何 import persona 的动作（那正是循环导入的起因）。
# 只登记"如果 persona 此刻已就绪"的原件；没就绪就算了——
# 真正兜底在 _persona_lazy 的现取分支（它也会排除本模块包装函数）。
try:
    _capture_originals()
except Exception:
    pass
