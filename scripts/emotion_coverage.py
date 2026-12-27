#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""情绪偏斜自检 + 失败事件自动补记（v6.41.15）。

## 要解决的两个问题（2026-12-16 实测）

**① 情绪记录严重偏正面**
翻了这个库的全部 15 条情绪事件：满足×6、平静×4、开心×3、欣慰×2 ——
**零负面**。原因很直白：`emotion feel` 是**手动**调用，而人（和 AI）只在
"做成了"时想起来记一笔，失败了只顾着修，不记情绪。

后果不只是"环模看着怪"：
- Russell 坐标的左半边（愤怒/悲伤/焦虑/恐惧象限）**永远是空的**
- `mood_now()` 永远算不出负面心境
- 之前实现的「负面情绪更耐放」「强情绪冷却」等机制**从未被触发过**

**② 面板没有暴露这个偏差**
面板显示"情绪良好"，但那是**采样偏差**造成的假象——
不是"我真的很开心"，是"我只在开心时记录"。

## 调研依据

情绪记录的心理学共识是「如实捕捉、清晰追溯」——
记录的意义是准确反映状态，不是攒好评。
一个只有正面的情绪日志，和没有日志一样不可用。

## 本模块做三件事

1. `coverage(days)`：算情绪覆盖度——正负比例、象限分布、是否偏斜
2. `backfill_from_failures()`：从近期的 mistake/失败类记忆**补记**对应情绪
3. `check()`：给面板/CLI 用的体检结果，**主动暴露偏差**而不是假装完整

用法：
    python scripts/emotion_coverage.py             # 看覆盖度
    python scripts/emotion_coverage.py --json
    python scripts/emotion_coverage.py --backfill  # 从失败记忆补记情绪（dry-run 默认）
    python scripts/emotion_coverage.py --backfill --apply
"""
from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 偏斜判定：某一边占比超过此值视为失衡
SKEW_THRESHOLD = 0.85
# 最少样本
MIN_SAMPLE = 8


def _events(days: int = 30) -> list:
    try:
        import emotion
        rows = emotion.emotion_events(500)
    except Exception:
        return []
    now = datetime.now().timestamp()
    cut = now - max(1, int(days)) * 86400
    # 2026-12-27（待办 #5）：**不算 snapshot**。每日自动盘点/每日快照写的「满足/平静」
    # 是自动基线（每天固定一条，snapshot=True 本来就不参与 mood_now 聚合）；
    # 把它们算进正负占比，会让「近 30 天 39 条全正面」变成假象——
    # 实测 39 条里 22 条是每日自动盘点（全是满足）、5 条是每日快照，真实对话才 5 条。
    return [r for r in rows
            if float(r.get("ts") or 0) >= cut and not r.get("snapshot")]


def coverage(days: int = 30) -> dict:
    """算近 N 天的情绪覆盖度与偏斜情况。纯只读。"""
    rows = _events(days)
    total = len(rows)
    if not total:
        return {"days": days, "total": 0, "positive": 0, "negative": 0,
                "neutral": 0, "skewed": False, "quads": {},
                "note": "近 %d 天没有任何情绪记录——先值得记一笔" % days}

    pos = neg = neu = 0
    quads = Counter()
    for r in rows:
        v = float(r.get("valence") or 0)
        a = float(r.get("arousal") or 0)
        if v > 0.05:
            pos += 1
        elif v < -0.05:
            neg += 1
        else:
            neu += 1
        quads[("高愉悦" if v >= 0 else "低愉悦") + "/" +
              ("高唤醒" if a >= 0.5 else "低唤醒")] += 1

    # 偏斜：只有正面或只有负面，且样本够
    skewed = False
    if total >= MIN_SAMPLE:
        if neg == 0 and pos > 0:
            skewed = True
        elif pos == 0 and neg > 0:
            skewed = True
        elif max(pos, neg) / total >= SKEW_THRESHOLD:
            skewed = True

    if skewed:
        if neg == 0:
            note = ("近 %d 天 %d 条情绪**全是正面**——这是采样偏差，不是真的好。"
                    "失败时没记情绪，环模左半边永远空着，负面机制也从不触发。"
                    "`emotion_coverage --backfill` 可列出可能漏记的失败事件。" % (days, total))
        elif pos == 0:
            note = ("近 %d 天 %d 条情绪全是负面——也偏了。"
                    "好事发生时也该记一笔，否则心境会长期偏低。" % (days, total))
        else:
            note = ("近 %d 天 %d 条情绪里 %d 条同向（≥%.0f%%）——分布偏斜，参考价值有限。"
                    % (days, total, max(pos, neg), SKEW_THRESHOLD * 100))
    else:
        note = "近 %d 天 %d 条情绪，正负分布合理（正 %d / 负 %d / 中性 %d）。" % (
            days, total, pos, neg, neu)

    return {"days": days, "total": total, "positive": pos, "negative": neg,
            "neutral": neu, "skewed": skewed,
            "quads": dict(quads), "note": note}


def _failure_candidates(days: int = 30) -> list:
    """找近期「失败类」记忆——它们多半伴生负面情绪但没被记录。

    v6.41.15 实测：**不要指望自动推断情绪**。
    `auto_appraise` 是词表匹配（难过/失望/担心…），而技术复盘文本是
    "npm 发布判据修正""排查顺序错了"这类描述——**一条都判不出来**（实测 5 条全 None）。
    技术复盘不会写"我好难过"。

    所以这里**只报告"这些失败可能没记情绪"**，由人或模型自己去 feel——
    不编造情绪。这比自动补一条假的"烦躁"诚实得多。
    """
    try:
        import memory
        rows = memory.load_all()
    except Exception:
        return []
    now = datetime.now().timestamp()
    cut = now - max(1, int(days)) * 86400
    out = []
    for m in rows:
        if not isinstance(m, dict):
            continue
        if float(m.get("created") or 0) < cut:
            continue
        kind = str(m.get("kind") or "")
        # v6.41.15 收紧：只报 **mistake**（明确记下的失败教训）。
        # 原来把 insight/episode 也纳入 → 40 条"候选"全是普通对话记录
        # （"继续待办""版本改成6.1.1"），根本没几条真的是失败，噪音淹没信号。
        if kind != "mistake":
            continue
        out.append(m)
    return out


def backfill_from_failures(days: int = 30, apply: bool = False) -> dict:
    """报告「哪些失败记忆可能没配情绪」——**不自动编造情绪**。

    为什么不自动：词表推断对技术文本无效（实测 0 命中），
    硬编就是给数据掺假，环模看起来"有负面了"但那是造出来的。
    正确的做法是把候选列出来，让记录的人自己决定记什么情绪。
    """
    try:
        import emotion
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "candidates": [], "note": ""}

    cands = _failure_candidates(days)
    # 已记过情绪的记忆 id（避免重复提示）
    try:
        existing = {str(r.get("about") or "") for r in emotion.emotion_events(500)}
    except Exception:
        existing = set()

    missing = []
    for m in cands[:40]:
        mid = str(m.get("id") or "")
        if mid and mid in existing:
            continue
        txt = str(m.get("text") or "").strip()
        if not txt:
            continue
        missing.append({"memory": mid, "kind": str(m.get("kind") or ""),
                        "text": txt[:60]})

    if missing:
        note = ("有 %d 条失败/教训记忆**没有关联的情绪**。"
                "如果当时确实不舒服，可以 `emotion feel 沮丧 --why \"...\" "
                "--about <记忆id>` 补一笔——**不补也行**，但那样环模的负面象限会一直空着。"
                % len(missing))
    else:
        note = "近期的失败记忆都已有情绪记录，或没有失败记忆。"

    return {"days": days, "candidates": len(cands), "missing": missing,
            "applied": 0, "note": note}


def check(days: int = 30) -> dict:
    """面板/CLI 用的合并体检。"""
    cov = coverage(days)
    return cov


def render(rep: dict) -> str:
    lines = ["情绪覆盖度（近 %s 天）" % rep.get("days")]
    lines.append("  共 %d 条：正 %d / 负 %d / 中性 %d"
                 % (rep.get("total", 0), rep.get("positive", 0),
                    rep.get("negative", 0), rep.get("neutral", 0)))
    quads = rep.get("quads") or {}
    if quads:
        lines.append("  象限分布：")
        for k, n in sorted(quads.items(), key=lambda kv: -kv[1]):
            lines.append("    %-16s %d" % (k, n))
    if rep.get("skewed"):
        lines.append("")
        lines.append("  ⚠ " + str(rep.get("note") or ""))
    elif rep.get("note"):
        lines.append("  " + str(rep["note"]))
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="情绪覆盖度自检 + 失败事件补记")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--backfill", action="store_true", help="从失败记忆补记情绪")
    ap.add_argument("--apply", action="store_true", help="配合 --backfill 真写")
    a = ap.parse_args()
    if a.backfill:
        r = backfill_from_failures(a.days, apply=a.apply)
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            print(r.get("note") or r.get("error") or "")
            for p in (r.get("missing") or [])[:10]:
                print("  [%s] %s" % (p["kind"], p["text"]))
    else:
        rep = coverage(a.days)
        print(json.dumps(rep, ensure_ascii=False, indent=2) if a.json else render(rep))
