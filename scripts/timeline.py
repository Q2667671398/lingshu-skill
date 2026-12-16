#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成长时间线（#46，§9 机制"记忆溯源"的可读版）。

回答一个问题：**"我是怎么变成现在这样的？"**

数据其实都在，但散在四处：梦 report、人格快照、教训库、缺口记忆。这里把它们按时间
并成一条线，只读、不改任何东西。

用法：
    brain.py timeline              # 最近 30 天
    brain.py timeline --days 90
"""
from __future__ import annotations

import time

import brain
import core
from core import _num, fmt_time


def _dream_events() -> list:
    out = []
    ddir = brain.HOME / "dreams"
    if not ddir.is_dir():
        return out
    for f in ddir.glob("*.md"):
        try:
            st = f.stat()
            first = ""
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip().lstrip("#").strip()
                if line:
                    first = line[:70]
                    break
            out.append({"ts": int(st.st_mtime), "kind": "梦",
                        "title": first or f.name, "ref": f.name})
        except OSError:
            continue
    return out


def _snapshot_events() -> list:
    out = []
    try:
        for s in brain.persona_snapshots(80):
            out.append({"ts": int(s.get("ts") or 0), "kind": "人格快照",
                        "title": str(s.get("label") or s.get("action") or "快照")[:70],
                        "ref": str(s.get("name") or "")})
    except Exception as _e:
        core.log_event("timeline", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
        pass
    return out


def _lesson_events() -> list:
    out = []
    try:
        for r in brain.load_lessons() or []:
            out.append({"ts": int(_num(r.get("ts"), 0)), "kind": "教训",
                        "title": str(r.get("text") or "")[:70], "ref": r.get("id") or ""})
    except Exception as _e:
        core.log_event("timeline", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return out


def _gap_events() -> list:
    out = []
    try:
        for m in brain.load_all():
            if str(m.get("kind") or "") != "gap":
                continue
            out.append({"ts": int(_num(m.get("created"), 0)), "kind": "缺口",
                        "title": str(m.get("text") or "")[:70], "ref": m.get("id") or ""})
    except Exception as _e:
        core.log_event("timeline", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return out


def _stage_event() -> list:
    try:
        import growth
        st = growth.stage_state() or {}
        if st:
            return [{"ts": int(time.time()), "kind": "阶段",
                     "title": f"{st.get('name') or st.get('stage') or '?'}"
                              f"（doctor {st.get('doctor_runs', st.get('runs', 0))} 次 / "
                              f"failures {st.get('failures', 0)} 条）",
                     "ref": ""}]
    except Exception as _e:
        core.log_event("timeline", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return []


def build(days: int = 30, limit: int = 40) -> list:
    cut = time.time() - max(0, int(days)) * 86400
    rows = _dream_events() + _snapshot_events() + _lesson_events() + _gap_events()
    rows = [r for r in rows if r["ts"] >= cut]
    rows.sort(key=lambda r: -r["ts"])
    return rows[:max(1, int(limit))]


def render(rows: list, days: int) -> list:
    if not rows:
        return [f"最近 {days} 天没有可回溯的事件（梦/人格快照/教训/缺口都没有）。"]
    lines = [f"成长时间线（最近 {days} 天，{len(rows)} 件事，新→旧）："]
    for r in rows:
        when = fmt_time(r["ts"]) if r["ts"] else "??"
        lines.append(f"  {when}  [{r['kind']}] {r['title']}")
    return lines


def run(args) -> int:
    days = int(getattr(args, "days", 30) or 30)
    rows = build(days=days, limit=int(getattr(args, "limit", 40) or 40))
    for line in render(rows, days):
        print(line)
    return 0
