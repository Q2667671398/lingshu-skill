#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记忆机制补充三件（#43 / #52 / #53）。

#43 abstract：给记忆补一行"模型级摘要"，检索/展示优先用它（原 gist 是启发式截断）。
    没有配模型时**不回退造假**——直接返回空，保持启发式 gist，宁可没有不可瞎编。

#52 代际种子：人格有实质变化时产一条 `kind=seed` 的"演化底色"记忆，
    **不参与日常检索**，只在 `seed list` / 自省时看。刻意做成**命令驱动**而非每梦必产，
    否则每条 dream 都产种子 = 噪音。

#53 时序褶皱：把"同一思维循环"的记忆连边（`same_loop`），让 `related` 能跨很久串起来。
    判据：同 kind（mistake/insight）+ 话题/词面重合，而不是物理时间相邻。
"""
from __future__ import annotations

import json
import time

import brain   # 数据读写都走 brain（命名空间合并后的入口）
import core
from core import _num, now_ts

# ---------------------------------------------------------------- #43 abstract


def abstract_make(text: str, max_chars: int = 120) -> str:
    """用配置好的模型提炼一句摘要；没配模型就返回空串（不造假）。"""
    try:
        import summarizer
        cfg = core.load_config() or {}
        sec = cfg.get("summary") or {}
        if not sec.get("enabled") or not sec.get("url"):
            return ""
        prompt = ("把下面这段记忆压成一句中文摘要，保留数字/版本/路径/否定词，"
                  f"不超过 {max_chars} 字，只输出摘要本身：\n\n{text[:2000]}")
        raw = summarizer.openai_chat(prompt, sec)
        s = " ".join(str(raw or "").split()).strip()
        return s[:max_chars]
    except Exception:
        return ""


def stamp_abstract(limit: int = 30, days: int = 7, dry_run: bool = False) -> dict:
    """给近期没有 abstract 的记忆补摘要（一次一条模型调用，故有 limit）。"""
    now = now_ts()
    cut = now - max(0, int(days)) * core.DAY   # LS3-083（v6.26.0）：DAY 常量替换魔法数字
    done, skipped, errors = 0, 0, []
    if not (core.load_config() or {}).get("summary", {}).get("enabled"):
        return {"done": 0, "skipped": 0,
                "reason": "summary 未配置（config summary.enabled/url），不回退造假",
                "errors": []}
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = brain.load_all()
        for m in recs:
            if done >= max(1, int(limit)):
                break
            if m.get("layer") == "dust" or m.get("abstract"):
                continue
            if _num(m.get("created"), 0) < cut:
                continue
            text = str(m.get("text") or "").strip()
            if len(text) < 40:
                skipped += 1
                continue
            a = abstract_make(text)
            if not a:
                errors.append(m.get("id"))
                continue
            if dry_run:
                done += 1
                continue
            m["abstract"] = a
            done += 1
        if done and not dry_run:
            brain.save_all(recs)
    return {"done": done, "skipped": skipped, "errors": errors[:5], "dry_run": dry_run}


# ---------------------------------------------------------------- #52 代际种子


def make_seed(label: str = "") -> dict | None:
    """把当前人格底色固化成一条种子记忆（不参与日常检索）。"""
    try:
        p = brain.load_persona() or {}
    except Exception:
        p = {}
    traits = p.get("traits") or {}
    drives = p.get("drives") or {}
    if not traits and not drives:
        return None
    top_t = sorted(traits.items(), key=lambda kv: -_num(kv[1], 0))[:4]
    top_d = sorted(drives.items(), key=lambda kv: -_num(kv[1], 0))[:3]
    body = ("[种子] " + (label or time.strftime("%Y-%m-%d")) + " 的演化底色："
            + "、".join(f"{k}{int(_num(v, 0))}" for k, v in top_t)
            + ("；驱动：" + "、".join(f"{k}{int(_num(v, 0))}" for k, v in top_d) if top_d else ""))
    res = brain.remember(body, kind="seed", importance=0.7, source="persona",
                         tags=["seed", "persona"])
    mid = ""
    if isinstance(res, tuple) and res and isinstance(res[0], dict):
        mid = res[0].get("id") or ""
    elif isinstance(res, dict):
        mid = res.get("id") or ""
    if not mid:
        return None
    # kind 会被 remember 归一，落盘时改回 seed（同 gap 记忆踩过的坑）
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = brain.load_all()
        for m in recs:
            if m.get("id") == mid:
                m["kind"] = "seed"
                m["seed_label"] = label or time.strftime("%Y-%m-%d")
                m["seed_ts"] = now_ts()
                break
        brain.save_all(recs)
    return {"id": mid, "text": body}


def list_seeds(limit: int = 20) -> list:
    rows = [m for m in brain.load_all() if str(m.get("kind") or "") == "seed"]
    rows.sort(key=lambda m: -_num(m.get("seed_ts"), 0))
    return rows[:max(1, int(limit))]


# ---------------------------------------------------------------- #53 时序褶皱


def build_loops(min_overlap: int = 4, limit: int = 60) -> dict:
    """给"同一思维循环"的记忆连 `same_loop` 边（写入 links，不新增存储）。"""
    recs = [m for m in brain.load_all()
            if str(m.get("kind") or "") in ("mistake", "insight", "gap")
            and m.get("layer") != "dust"]
    pairs = 0
    changed = 0
    with core._locked(core.HOME / "hippocampus.jsonl"):
        cur = brain.load_all()
        by_id = {m.get("id"): m for m in cur}
        for i in range(len(recs)):
            for j in range(i + 1, len(recs)):
                if pairs >= max(1, int(limit)):
                    break
                a, b = recs[i], recs[j]
                ta = brain.terms(a.get("text", ""))
                tb = brain.terms(b.get("text", ""))
                if len(ta & tb) < int(min_overlap):
                    continue
                pairs += 1
                for src, dst in ((a, b), (b, a)):
                    m = by_id.get(src.get("id"))
                    if not m:
                        continue
                    links = m.setdefault("links", [])
                    tag = f"same_loop:{dst.get('id')}"
                    if tag not in links and dst.get("id") not in links:
                        links.append(dst.get("id"))
                        m.setdefault("loop_with", []).append(dst.get("id"))
                        changed += 1
        if changed:
            brain.save_all(cur)
    return {"pairs": pairs, "edges": changed}


def render_seeds(rows: list) -> list:
    if not rows:
        return ["还没有代际种子（seed make 可手动拍一代）。"]
    out = []
    for m in rows:
        out.append(f"{m.get('id')}  {m.get('seed_label') or '?'}  {(m.get('text') or '')[:80]}")
    return out


def run_abstract(args) -> int:
    r = stamp_abstract(limit=int(getattr(args, "limit", 30) or 30),
                       days=int(getattr(args, "days", 7) or 7),
                       dry_run=bool(getattr(args, "dry_run", False)))
    if r.get("reason"):
        print(f"跳过：{r['reason']}")
        return 0
    print(f"补 abstract {r['done']} 条" + ("（干跑）" if r["dry_run"] else "")
          + (f"，失败 {len(r['errors'])}" if r["errors"] else ""))
    return 0


def run_seed(args) -> int:
    action = getattr(args, "seed_action", None) or "list"
    if action == "make":
        r = make_seed(getattr(args, "label", "") or "")
        print(f"已固化一代种子：{r['id']}" if r else "人格为空，没产出种子")
        return 0 if r else 1
    for line in render_seeds(list_seeds(int(getattr(args, "limit", 20) or 20))):
        print(line)
    return 0


def run_loops(args) -> int:
    r = build_loops(min_overlap=int(getattr(args, "min_overlap", 4) or 4),
                    limit=int(getattr(args, "limit", 60) or 60))
    print(f"连了 {r['pairs']} 组「同一思维循环」，新增 {r['edges']} 条边")
    return 0