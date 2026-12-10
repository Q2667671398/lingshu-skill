#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量分层摘要（do-later「L」，§2）。

问题：做梦每次重放最近 N 条 → 全部重压 → 同一段历史被反复抽象，**漂移逐轮累积**
（第三版摘要可能已经不是第一版在说的事）。

做法：分层账本 + **按覆盖范围幂等**。
    summaries/L1.jsonl  每轮对话一条摘要（covers = 该轮的消息 id）
    summaries/L2.jsonl  每 10 条 L1 合成一条（covers = 10 条 L1 的 id）
    summaries/L3.jsonl  每 10 条 L2 合成一条
同一 covers 集合只生成一次；再跑就跳过，不重压、不漂移。

护栏（宁可旧不可烂）：新摘要先过 `anchor_retention.compare(源文本, 摘要)`，
保留率 < 0.5 就**拒绝写入**、保留旧摘要，并在结果里记 rejected。

用法：
    brain.py hsum build --level 1 --max-units 8 [--dry-run]
    brain.py hsum show --level 1
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import app_context
import brain
import core
from core import now_ts

LEVELS = (1, 2, 3)
GROUP = 10                 # 上一层每 10 条合成一条
RETAIN_FLOOR = 0.5         # 保留率下限（低于它不覆盖）
MAX_CHARS = 400


def _dir() -> Path:
    d = Path(core.HOME) / "summaries"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(level: int) -> Path:
    return _dir() / f"L{int(level)}.jsonl"


def load_rows(level: int) -> list:
    p = _path(level)
    out = []
    try:
        if not p.is_file():
            return out
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("covers"):
                out.append(row)
    except OSError:
        pass
    return out


def covers_key(covers) -> str:
    basis = "|".join(sorted(str(c) for c in covers))
    return hashlib.sha1(basis.encode("utf-8", "replace")).hexdigest()[:16]


def summarize_text(text: str, max_chars: int = MAX_CHARS) -> str:
    """只用离线抽取式（不联网、不烧 token）；失败就截前 N 字。"""
    t = " ".join(str(text or "").split())
    if not t:
        return ""
    try:
        import summarizer
        return summarizer.extractive_fallback(
            [{"role": "user", "text": t}], max_chars=max_chars) or t[:max_chars]
    except Exception:
        return t[:max_chars]


def _units_from_session() -> list:
    """L1 的原料：会话里已结束的每一轮。"""
    path = app_context.find_session()
    if not path:
        return []
    try:
        events = app_context.read_events(path)
        msgs = app_context.reconstruct_messages(events)
    except Exception:
        return []
    groups: dict = {}
    for m in msgs:
        t = m.get("turn")
        if not isinstance(t, int):
            continue
        groups.setdefault(t, []).append(m)
    out = []
    for turn in sorted(groups):
        g = groups[turn]
        text = " ".join(str(x.get("preview") or "") for x in g if x.get("preview"))
        if not text.strip():
            continue
        out.append({"covers": [f"turn{turn}"],
                    "text": text[:6000],
                    "chars": sum(int(x.get("chars") or 0) for x in g)})
    return out


def _units_from_level(level: int) -> list:
    """L2/L3 的原料：上一层摘要按 GROUP 分组。"""
    rows = load_rows(level - 1)
    out = []
    for i in range(0, len(rows), GROUP):
        chunk = rows[i:i + GROUP]
        if len(chunk) < GROUP:
            break          # 不足一组先不压，等下一批补齐（避免半组摘要）
        out.append({"covers": [r.get("id") for r in chunk],
                    "text": " ".join(str(r.get("text") or "") for r in chunk)[:6000],
                    "chars": sum(int(r.get("chars") or 0) for r in chunk)})
    return out


def build(level: int = 1, max_units: int = 8, dry_run: bool = False) -> dict:
    level = int(level)
    if level not in LEVELS:
        return {"ok": False, "reason": f"level 只能是 {LEVELS}"}
    units = _units_from_session() if level == 1 else _units_from_level(level)
    existing = {covers_key(r["covers"]) for r in load_rows(level)}
    created, skipped, rejected = [], 0, []
    new_rows = []
    for u in units:
        if len(created) >= max(1, int(max_units)):
            break
        key = covers_key(u["covers"])
        if key in existing:
            skipped += 1
            continue
        summary = summarize_text(u["text"])
        if not summary:
            continue
        # 保留率闸门：宁可旧不可烂
        try:
            import anchor_retention
            # 注意：不能用 ... or 1.0——保留率 0.0 是"全丢"，会被 or 当成假值放行。
            # （同 rerank 的 fail_cooldown_sec=0 被吞，是同一类 bug，本项目已踩两次。）
            _cmp = anchor_retention.compare(u["text"], summary)
            _r = _cmp.get("rate")
            rate = float(_r) if _r is not None else 1.0
        except Exception:
            rate = 1.0
        if rate < RETAIN_FLOOR:
            rejected.append({"covers": u["covers"], "rate": round(rate, 3)})
            continue
        row = {"id": f"L{level}_{key}", "level": level, "covers": u["covers"],
               "text": summary[:MAX_CHARS * 2], "chars": int(u.get("chars") or 0),
               "retention": round(rate, 3), "ts": now_ts()}
        created.append(row)
        existing.add(key)
        new_rows.append(row)
    if new_rows and not dry_run:
        p = _path(level)
        with core._locked(p):
            with open(p, "a", encoding="utf-8") as fh:
                for r in new_rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return {"ok": True, "level": level, "units": len(units), "created": len(created),
            "skipped_same_covers": skipped, "rejected": rejected,
            "dry_run": dry_run, "rows": created}


def render(r: dict) -> list:
    if not r.get("ok"):
        return [f"失败：{r.get('reason')}"]
    lines = [f"L{r['level']}：原料 {r['units']} 组，新建 {r['created']} 条，"
             f"覆盖范围已存在跳过 {r['skipped_same_covers']} 组"
             + ("（干跑）" if r["dry_run"] else "")]
    for x in r.get("rows") or []:
        lines.append(f"   {x['id']}  covers={','.join(x['covers'][:3])}"
                     f"{'…' if len(x['covers']) > 3 else ''}  保留率 {x['retention']}")
    for x in r.get("rejected") or []:
        lines.append(f"   ⚠ 拒绝（保留率 {x['rate']} < {RETAIN_FLOOR}）：{x['covers'][:2]}")
    return lines


def run(args) -> int:
    action = getattr(args, "hsum_action", None) or "build"
    level = int(getattr(args, "level", 1) or 1)
    if action == "show":
        rows = load_rows(level)
        if not rows:
            print(f"L{level} 还没有摘要。")
            return 0
        for r in rows[-20:]:
            print(f"{r.get('id')}  {r.get('ts')}  {str(r.get('text') or '')[:80]}")
        return 0
    r = build(level=level, max_units=int(getattr(args, "max_units", 8) or 8),
              dry_run=bool(getattr(args, "dry_run", False)))
    for line in render(r):
        print(line)
    return 0 if r.get("ok") else 1