#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""失败可见化：把被吞掉的异常记成可数的账。

灵枢大量使用 fail-open（`except: pass`），这是设计——但"吞了多少、都吞了什么"
不可见，就没法判断哪条路径在悄悄坏掉。

本模块只做三件事：
  record(kind, msg, level)  追加一行 JSON（超 512KB 自动轮转 .1）
  summarize(days, top)      按 (kind, 归一化消息) 聚合：次数 / 最近时间 / 样本
  recent(n)                 最近 n 条原始记录

约定：只在"本来就要吞掉"的分支里调用，不改变控制流；本身也绝不抛异常。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

import core

MAX_BYTES = 512 * 1024


def _home() -> Path:
    try:
        import core
        return Path(core.HOME)
    except Exception:
        return Path.home() / ".brain-memory"


def path(home=None) -> Path:
    return Path(home or _home()) / "failures.jsonl"


def record(kind: str, msg: str, *, level: str = "warn", ctx: dict | None = None,
           home=None) -> None:
    """记一次被吞掉的失败；任何 IO 错误都静默（日志本身不能成为故障源）。"""
    try:
        p = path(home)
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            if p.exists() and p.stat().st_size > MAX_BYTES:
                p.replace(p.with_suffix(".jsonl.1"))
        except OSError:
            pass
        row = {"ts": int(time.time()), "kind": str(kind or "other")[:40],
               "level": str(level or "warn")[:10],
               "msg": re.sub(r"\s+", " ", str(msg or ""))[:300]}
        if ctx:
            row["ctx"] = {str(k)[:30]: str(v)[:120] for k, v in list(ctx.items())[:6]}
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as _e:
        core.log_event("failures", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 待办 #4：真实故障（warn/error）顺手记一笔情绪——否则近 30 天 38 条情绪全正面，
    # 环模负面象限永远空着，`emotion cool` 等负面机制从不触发（采样偏差，不是真的好）。
    # 只在 warn/error 记、并按 kind 限频（同类 6 小时最多一次），避免刷屏。
    if str(level or "").lower() in ("warn", "error", "critical"):
        try:
            _feel_on_failure(kind, row.get("msg") or "")
        except Exception:
            pass


_LAST_FEEL: dict = {}


def _feel_on_failure(kind: str, msg: str) -> None:
    """失败时记一笔负面情绪（限频：同类 kind 6 小时内只记一次）。"""
    now = time.time()
    k = str(kind or "other")
    if now - float(_LAST_FEEL.get(k) or 0) < 6 * 3600:
        return
    _LAST_FEEL[k] = now
    import emotion as _emotion
    # 按失败性质选情绪：超时/卡住 → 烦躁；其余报错 → 沮丧。强度压低（0.35），
    # 失败的日常小毛病不该把整个人格拉成灰暗。
    low = (msg or "").lower()
    name = "烦躁" if ("timeout" in low or "超时" in low or "卡" in low) else "沮丧"
    _emotion.feel(name, intensity=0.35,
                  why=f"失败：{k} — {msg[:80]}", signal=f"{k} 出错")


def _norm(msg: str) -> str:
    """归一化：数字/长 hex/路径压成占位符，避免每个 id 各算一类。"""
    s = re.sub(r"\b[0-9a-f]{8,}\b", "<hex>", msg)
    s = re.sub(r"\d+", "<n>", s)
    s = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<path>", s)
    return s[:160]


def _read(home=None) -> list[dict]:
    out = []
    for p in (path(home).with_suffix(".jsonl.1"), path(home)):
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        except OSError:
            continue
    return out


def summarize(days: float = 7, top: int = 10, *, home=None) -> dict:
    now = time.time()
    since = now - max(0.0, float(days)) * 86400
    rows = [r for r in _read(home) if isinstance(r, dict) and float(r.get("ts") or 0) >= since]
    by_kind: dict[str, int] = {}
    groups: dict[tuple, dict] = {}
    for r in rows:
        kind = str(r.get("kind") or "other")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        msg = str(r.get("msg") or "")
        key = (kind, _norm(msg))
        g = groups.setdefault(key, {"kind": kind, "normalized": _norm(msg),
                                    "count": 0, "last_ts": 0, "sample": msg[:200]})
        g["count"] += 1
        g["last_ts"] = max(g["last_ts"], int(r.get("ts") or 0))
    items = sorted(groups.values(), key=lambda g: (-g["count"], -g["last_ts"]))[:max(1, int(top))]
    return {"window_days": float(days), "total": len(rows), "by_kind": by_kind,
            "top": items}


def recent(n: int = 20, *, home=None) -> list[dict]:
    rows = sorted(_read(home), key=lambda r: -int(r.get("ts") or 0))
    return rows[:max(1, int(n))]

def clear(kind: str | None = None, *, home=None) -> int:
    """清掉 failures（可选按 kind 过滤）。返回清掉的条数。

    用途：一个已修复的 bug 可能在修复前刷出几十条同 kind 记录，
    拖着 failures_7d 让成长阶段倒退（v6.35.1 实测：insights.checkpoints
    的 NameError 刷了 37 条，阶段从成年掉回蛋）。修完 bug 就该能清账，
    而不是干等 7 天窗口自然滚出。
    """
    p = path(home)
    try:
        rows = _read(home)
    except Exception:
        return 0
    keep, removed = [], 0
    for r in rows:
        if kind and (r.get("kind") or "") == kind:
            removed += 1
            continue
        keep.append(r)
    if removed:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in keep),
                           encoding="utf-8")
            tmp.replace(p)
        except OSError:
            return 0
    return removed
