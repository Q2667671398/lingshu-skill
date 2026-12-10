#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Big Five 数值化（do-later「M」，§14.1 决定版）。

问题：traits 是自由命名（好奇/温和/理智…），**改名或加轴，历史就不可比**；
drift 散度需要固定维度。

做法：固定 5 维，把现有 traits 按关键词归并（未列出的**不计分**，避免瞎归）：
    开放性   ← 好奇/求知/探索/创造/审美
    尽责性   ← 严谨/理智/秩序/尽责/条理
    外向性   ← 表达/社交/热烈/主动
    宜人性   ← 温和/共情/包容/体贴
    神经质   ← 敏感/焦虑/波动/脆弱（**低=情绪稳定**）

用法：
    brain.py bigfive            # 看当前 5 维
    brain.py bigfive --save     # 写进 persona.json 的 big_five（供 drift 比较）
"""
from __future__ import annotations

import brain
import core
from core import _num

DIMENSIONS = ("开放性", "尽责性", "外向性", "宜人性", "神经质")

MAP = {
    "开放性": ("好奇", "求知", "探索", "创造", "审美", "开放", "想象"),
    "尽责性": ("严谨", "理智", "秩序", "尽责", "条理", "自律", "克制"),
    "外向性": ("表达", "社交", "热烈", "主动", "外向", "健谈", "热情"),
    "宜人性": ("温和", "共情", "包容", "体贴", "善意", "耐心", "友好"),
    "神经质": ("敏感", "焦虑", "波动", "脆弱", "易感", "紧张", "情绪化"),
}


def compute(persona: dict | None = None) -> dict:
    """把自由命名的 traits 归并成 5 维（0~100）。未命中任何维度的 trait 不计分。"""
    p = persona if isinstance(persona, dict) else (brain.load_persona() or {})
    traits = p.get("traits") or {}
    acc: dict = {d: [] for d in DIMENSIONS}
    unmapped = []
    for name, val in traits.items():
        key = str(name)
        # traits 是嵌套结构 {value, why, evidence}，不是裸数字——直接 _num(dict) 会得 0。
        _raw = val.get("value") if isinstance(val, dict) else val
        v = _num(_raw, 0.0)
        hit = None
        for dim, words in MAP.items():
            if any(w in key for w in words):
                hit = dim
                break
        if hit:
            acc[hit].append(v)
        else:
            unmapped.append(key)
    out = {d: (round(sum(vs) / len(vs), 1) if vs else None) for d, vs in acc.items()}
    out["_unmapped"] = unmapped
    out["_n"] = sum(len(v) for v in acc.values())
    return out


def save(values: dict | None = None) -> dict:
    vals = values or compute()
    clean = {k: v for k, v in vals.items() if k in DIMENSIONS}
    with core._locked(core.HOME / "persona.json"):
        p = brain.load_persona() or {}
        p["big_five"] = clean
        brain.save_persona(p)
    return clean


def render(v: dict) -> list:
    lines = []
    for d in DIMENSIONS:
        x = v.get(d)
        lines.append(f"  {d:<4} {'—' if x is None else str(x):>5}")
    if v.get("_unmapped"):
        lines.append(f"  （未映射的 traits：{'、'.join(v['_unmapped'][:8])}——按决定不计分）")
    return lines


def run(args) -> int:
    v = compute()
    print("Big Five（由 traits 归并，未映射不计分）：")
    for line in render(v):
        print(line)
    if getattr(args, "save", False):
        saved = save(v)
        print("已写入 persona.json 的 big_five：", saved)
    return 0