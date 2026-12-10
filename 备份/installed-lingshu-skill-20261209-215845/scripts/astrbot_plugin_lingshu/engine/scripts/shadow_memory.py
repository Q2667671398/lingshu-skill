#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影子记忆（#49，§11 机制三）。

普通记忆存"当时聊了什么、得出什么结论"；影子存**写下它那一刻的灵枢底色**——
人格 traits / 驱力 / 情绪，**不含任何任务内容**。

用途：日后检测"人格断裂风险"——不是查逻辑对错，而是查"现在的你，是不是在推翻
当年写下这条的那个自己的底层气质"。**只提醒、绝不阻止**变。

设计约束：
  · 影子只是记录，不参与检索、不参与打分、不进注入；
  · 用余弦相似度比 traits/drives 两组合并向量，低于阈值才算"断裂风险"；
  · 没有影子字段的旧记忆直接跳过（不回溯造假数据）。
"""
from __future__ import annotations

import math

import brain   # 必须走 brain（命名空间回灌）
import core
from core import _num, now_ts

SNAP_FIELDS = ("traits", "drives")
DEFAULT_THRESHOLD = 0.55   # 余弦相似度低于它 → 标"人格断裂风险"


def _vector(section_map: dict) -> dict:
    out = {}
    for section in SNAP_FIELDS:
        d = (section_map or {}).get(section) or {}
        if isinstance(d, dict):
            for k, v in d.items():
                try:
                    out[f"{section}.{k}"] = float(v)
                except (TypeError, ValueError):
                    continue
    return out


def _cos(a: dict, b: dict) -> float:
    keys = set(a) & set(b)
    if not keys:
        return 1.0            # 无共同维度 → 不下结论（当作"没变化"）
    dot = sum(a[k] * b[k] for k in keys)
    na = math.sqrt(sum(a[k] ** 2 for k in keys))
    nb = math.sqrt(sum(b[k] ** 2 for k in keys))
    if na == 0 or nb == 0:
        return 1.0
    return dot / (na * nb)


def _similarity(a: dict, b: dict) -> float:
    """人格底色相似度 = 余弦 × 相对一致度。

    为什么不用纯余弦：traits 都是正数小向量，余弦对它不敏感——
    实测「好奇 80/温和 60」vs「好奇 5/温和 95」余弦还有 0.64，根本算不上"断裂"。
    再乘一个**逐维相对一致度**（1 - |Δ|/max）就分得开了：同一对只有 0.22。
    """
    keys = set(a) & set(b)
    if not keys:
        return 1.0
    cos = _cos(a, b)
    agree = 0.0
    for k in keys:
        m = max(abs(a[k]), abs(b[k]), 1.0)
        agree += 1.0 - abs(a[k] - b[k]) / m
    agree /= len(keys)
    return cos * agree


def snapshot_persona() -> dict:
    """当前人格底色（只取稳定特征 + 情绪标签，不含正文）。"""
    p = brain.load_persona() or {}
    mood = {}
    try:
        m = brain.mood_now() or {}
        mood = {"label": m.get("label") or "", "valence": _num(m.get("valence"), 0.0),
                "intensity": _num(m.get("intensity"), 0.0)}
    except Exception:
        mood = {}
    return {"ts": now_ts(), "traits": p.get("traits") or {},
            "drives": p.get("drives") or {}, "mood": mood}


def stamp(memory_id: str) -> bool:
    """给一条记忆补影子（幂等：已有影子不覆盖）。"""
    snap = snapshot_persona()
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = brain.load_all()
        hit = False
        for m in recs:
            if m.get("id") == memory_id and not m.get("shadow"):
                m["shadow"] = snap
                hit = True
                break
        if hit:
            brain.save_all(recs)
    return hit


def stamp_recent(days: int = 1, limit: int = 50) -> dict:
    """给最近 N 天没影子的记忆补影子（批量，供 cron/dream 顺带跑）。"""
    now = now_ts()
    cut = now - max(0, int(days)) * core.DAY   # LS3-088（v6.26.0）：DAY 常量替换魔法数字
    snap = snapshot_persona()
    done = 0
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = brain.load_all()
        for m in recs:
            if done >= max(1, int(limit)):
                break
            if m.get("shadow") or m.get("layer") == "dust":
                continue
            if _num(m.get("created"), 0) < cut:
                continue
            m["shadow"] = dict(snap, ts=_num(m.get("created"), now))
            done += 1
        if done:
            brain.save_all(recs)
    return {"stamped": done, "days": days}


def audit(threshold: float = DEFAULT_THRESHOLD, limit: int = 20) -> dict:
    """扫"人格断裂风险"：现在的人格向量 vs 记忆落下时的影子向量。"""
    cur = _vector(brain.load_persona() or {})
    rows = []
    scanned = 0
    for m in brain.load_all():
        sh = m.get("shadow")
        if not isinstance(sh, dict):
            continue
        scanned += 1
        prev = _vector(sh)
        sim = _similarity(cur, prev)
        if sim < float(threshold):
            rows.append({"id": m.get("id"), "sim": round(sim, 3),
                         "created": m.get("created"),
                         "text": (m.get("text") or "")[:80]})
    rows.sort(key=lambda x: x["sim"])
    return {"scanned": scanned, "threshold": threshold,
            "risks": rows[:max(1, int(limit))],
            "count": len(rows)}


def render_audit(r: dict) -> list:
    if not r["scanned"]:
        return ["还没有带影子的记忆——先跑 `shadow stamp-recent` 给近期记忆补上。"]
    if not r["count"]:
        return [f"扫了 {r['scanned']} 条带影子的记忆：人格底色连贯（阈值 {r['threshold']}）。"]
    lines = [f"扫了 {r['scanned']} 条，{r['count']} 条有『人格断裂风险』"
             f"（相似度 < {r['threshold']}）——只是提醒，不阻止你变："]
    for x in r["risks"]:
        lines.append(f"  {x['id']}  相似度 {x['sim']}  {x['text']}")
    return lines


def run(args) -> int:
    action = getattr(args, "shadow_action", None) or "audit"
    if action == "stamp":
        ok = stamp(args.id)
        print("已补影子" if ok else "没找到这条记忆，或它已经有影子了")
        return 0 if ok else 1
    if action == "stamp-recent":
        r = stamp_recent(days=int(getattr(args, "days", 1) or 1),
                         limit=int(getattr(args, "limit", 50) or 50))
        print(f"给 {r['stamped']} 条最近 {r['days']} 天的记忆补了影子")
        return 0
    r = audit(threshold=float(getattr(args, "threshold", DEFAULT_THRESHOLD) or DEFAULT_THRESHOLD),
              limit=int(getattr(args, "limit", 20) or 20))
    for line in render_audit(r):
        print(line)
    return 0