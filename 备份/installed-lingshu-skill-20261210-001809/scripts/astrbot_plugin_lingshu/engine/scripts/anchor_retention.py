#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信息保留率度量（§2 do-now #1）。

问题：做梦合并/蒸馏之后**丢了什么完全无法量化**——`dream verify` 只抽 3 组人工看，
还是首/中/尾均匀抽样，不是风险抽样。于是调梦阈值、换摘要器、加层级全是盲调。

做法：抽"硬锚"（数字、版本号、路径、日期、否定/强制词、引号实体），
算 `保留率 = 留在新文本里的锚 / 源文本的锚`，按类别给明细。写进梦报，低于阈值告警。

命令行：
    python scripts/brain.py retention "<源文本>" "<新文本>"
"""
from __future__ import annotations

import re

PATTERNS = {
    "number": r"\d+(?:\.\d+)?",
    "version": r"\bv?\d+\.\d+(?:\.\d+)?\b",
    "path": r"(?:[A-Za-z]:\\[^\s，。；）)\"']+|~/[^\s，。；）)\"']+|/[\w.\-]+/[\w.\-/]+)",
    "date": r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}",
}
KEYWORDS = ("不要", "不能", "不许", "别", "禁止", "务必", "必须", "只能", "绝不", "永远")
QUOTED = re.compile(r"[「『\"“](.{2,40}?)[」』\"”]")


def anchors(text: str) -> dict:
    """把文本里的硬锚按类别抽出来（去掉空白、去重、保序）。"""
    t = str(text or "")
    out: dict = {}
    for name, pat in PATTERNS.items():
        vals = [m.group(0).strip() for m in re.finditer(pat, t)]
        out[name] = list(dict.fromkeys(v for v in vals if v))
    out["keyword"] = [k for k in KEYWORDS if k in t]
    out["quoted"] = list(dict.fromkeys(q.strip() for q in QUOTED.findall(t) if q.strip()))
    return {k: v for k, v in out.items() if v}


def compare(src: str, dst: str) -> dict:
    """源文本的锚有多少留在了新文本里。返回 {by_kind, total, kept, rate, missing}。"""
    a_src, a_dst = anchors(src), anchors(dst)
    dst_text = str(dst or "")
    by_kind, missing = {}, []
    total = kept = 0
    for kind, vals in a_src.items():
        hit = 0
        for v in vals:
            if v in dst_text:
                hit += 1
            else:
                missing.append({"kind": kind, "value": v})
        total += len(vals)
        kept += hit
        by_kind[kind] = {"src": len(vals), "kept": hit,
                         "rate": round(hit / len(vals), 3) if vals else 1.0}
    return {"by_kind": by_kind, "total": total, "kept": kept,
            "rate": round(kept / total, 3) if total else 1.0,
            "missing": missing[:20]}


def render(d: dict) -> list[str]:
    lines = [f"硬锚保留率：{d['kept']}/{d['total']} = {d['rate']:.1%}"]
    for kind, v in (d.get("by_kind") or {}).items():
        lines.append(f"   {kind:<9} {v['kept']}/{v['src']}（{v['rate']:.0%}）")
    if d.get("missing"):
        lines.append("   丢掉的锚：" + "、".join(f"{m['value']}" for m in d["missing"][:8]))
    return lines
