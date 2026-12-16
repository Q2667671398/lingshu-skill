#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""元认知闭环（LS3-239）：不只给建议，还要**回看建议是否真的起了作用**。

## 问题

灵枢现在会给出各种建议（"该压缩了""该收尾了""情绪太激动先冷静"），
但**给完就结束了**——没有任何机制检查：
- 用户/AI 真的照做了吗？
- 没照做的话，是建议不对，还是提醒不够响？

## 借鉴 Psyche 的 metacognition.ts

它把「给出调节动作」升级为闭环：

    调节动作 → **生效窗口** → 下一轮回看：converging / holding / diverging

- `converging`：行为在朝建议方向变 → 建议有效，保持
- `holding`：没变化 → 可能还不够响，或时机不对
- `diverging`：反向变化 → 建议可能是错的，该撤回

**关键价值**：让系统能自己发现"我这条建议一直在说但从来没被采纳"，
而不是无限重复一条没用的提醒。

## 设计（保持零依赖、纯本地）

1. `advise(key, text, window_hours=24, check=...)` 登记一条建议
   - `key`：建议类型（如 "compress"、"wrapup"），同 key 只保留最新一条
   - `check`：怎么判断有没有生效——用「指标名 + 方向」描述，不存闭包（要能持久化）
2. `review()` 在下一次调用时回看：取登记时的指标快照 vs 当前值，判 converging/holding/diverging
3. `stats()` 汇总：哪些建议长期无效（`stale`），该降频或换说法

## 判据从哪来

复用已有的可测量指标，不新增埋点：
- `water`：水位百分比（该压缩时应该下降）
- `pending`：待审核条数（该处理时应该减少）
- `unresolved`：未完成 intent 数（该收尾时应该减少）
- `mood_intensity`：情绪强度（该冷静时应该下降）

用法：
    python scripts/metacog.py advise compress "该压缩上下文了" --metric water --expect down
    python scripts/metacog.py review          # 回看上一条及所有未结建议
    python scripts/metacog.py stats
    python scripts/metacog.py list
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 建议状态文件（放在 HOME 下，跟其它状态文件同级）
STATE_NAME = "metacog.json"
# 同 key 的建议最多保留几轮历史（防无限增长）
MAX_HISTORY = 60
# 超过这么久还没生效，就判定为 stale（该换策略了）
STALE_HOURS = 72.0

# 可测量的指标（全部复用已有能力，不新增埋点）
_METRICS = {
    "water": "上下文水位百分比",
    "pending": "待审核条数",
    "unresolved": "未完成目标数",
    "mood_intensity": "情绪强度(0-1)",
}


def _home() -> Path:
    try:
        import core
        return Path(core.HOME)
    except Exception:
        return Path.home() / ".brain-memory"


def _state_path() -> Path:
    return _home() / STATE_NAME


def _load() -> dict:
    p = _state_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"items": []}
    except Exception:
        return {"items": []}


def _save(d: dict) -> None:
    d["items"] = (d.get("items") or [])[-MAX_HISTORY:]
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass    # 状态写失败不该影响主流程


def measure(metric: str) -> float | None:
    """读一个指标的当前值。取不到返回 None（调用方据此弃权）。"""
    try:
        if metric == "water":
            # 注意：`_water_level` 定义在 memory.py（不是 core）——
            # 它在 core 里只被 globals().update 合并过，`hasattr(core, ...)` 为 False。
            # 第一版写成 core._water_level 导致基线永远是 None（静默失效）。
            import memory
            w = memory._water_level() if hasattr(memory, "_water_level") else None
            if isinstance(w, dict):
                v = w.get("pct")
                return float(v) if v is not None else None
            return None
        if metric == "pending":
            import memory
            rows = memory.load_all()
            return float(sum(1 for m in rows
                             if isinstance(m, dict) and m.get("review") == "pending"))
        if metric == "unresolved":
            import memory
            rows = memory.load_all()
            return float(sum(1 for m in rows
                             if isinstance(m, dict) and m.get("kind") == "intent"
                             and m.get("status") != "done"))
        if metric == "mood_intensity":
            import emotion
            m = emotion.mood_now() or {}
            return float(m.get("intensity") or 0)
    except Exception:
        return None
    return None


def advise(key: str, text: str, metric: str = "", expect: str = "down",
           window_hours: float = 24.0) -> dict:
    """登记一条建议，并记录当刻指标快照（用于日后回看是否生效）。

    `expect` 表示期望指标往哪个方向走：`down`（该降）或 `up`（该升）。
    """
    key = str(key or "").strip()
    if not key:
        raise ValueError("建议需要一个 key（同 key 只保留最新一条）")
    if metric and metric not in _METRICS:
        raise ValueError("未知指标 %r，可选：%s" % (metric, "、".join(_METRICS)))
    now = time.time()
    item = {
        "key": key, "text": str(text or "")[:200],
        "metric": metric or "", "expect": expect if expect in ("up", "down") else "down",
        "baseline": measure(metric) if metric else None,
        "created": now,
        "window_sec": max(60.0, float(window_hours) * 3600.0),
        "status": "open",       # open → converging / holding / diverging / stale
        "checked_at": None,
        "current": None,
    }
    d = _load()
    # 同 key 只留最新：旧的那条直接算"被替换"，避免同一个提醒堆积
    d["items"] = [x for x in (d.get("items") or []) if x.get("key") != key]
    d["items"].append(item)
    _save(d)
    return item


def _judge(item: dict, now: float) -> str:
    """给一条未结建议判定状态。"""
    metric = str(item.get("metric") or "")
    base = item.get("baseline")
    if not metric or base is None:
        # 没有可测指标 → 只能等窗口过期，过期后标 stale（无法验证）
        return "stale" if now - float(item.get("created") or 0) > STALE_HOURS * 3600 else "open"
    cur = measure(metric)
    if cur is None:
        return "open"     # 读不到，先不动
    item["current"] = cur
    item["checked_at"] = now
    delta = cur - float(base)
    expect = str(item.get("expect") or "down")
    # 用相对窗口判断：变化超过基线的 5% 或绝对值 1，算"真的在动"
    thresh = max(1.0, abs(float(base)) * 0.05)
    moved = abs(delta) >= thresh
    if not moved:
        # 还没动：窗口内继续等，超时判 holding（说了但没被采纳）
        return "holding" if now - float(item.get("created") or 0) > float(item.get("window_sec") or 0) else "open"
    ok = (delta < 0) if expect == "down" else (delta > 0)
    return "converging" if ok else "diverging"


def review() -> dict:
    """回看所有未结建议，更新状态。返回 {checked, items, note}。"""
    d = _load()
    now = time.time()
    items = d.get("items") or []
    changed = 0
    for it in items:
        if it.get("status") not in ("open",):
            continue
        new = _judge(it, now)
        if new != it.get("status"):
            it["status"] = new
            changed += 1
    if changed:
        _save(d)

    opens = [x for x in items if x.get("status") == "open"]
    conv = [x for x in items if x.get("status") == "converging"]
    hold = [x for x in items if x.get("status") == "holding"]
    div = [x for x in items if x.get("status") == "diverging"]
    stale = [x for x in items if x.get("status") == "stale"]

    if conv:
        note = "%d 条建议在起作用（指标朝期望方向变）" % len(conv)
    elif div:
        note = "%d 条建议出现反向变化——建议本身可能不对，先撤回再想" % len(div)
    elif hold:
        note = "%d 条建议说了但没被采纳（窗口内指标没动）——该换说法或换时机" % len(hold)
    elif stale:
        note = "%d 条建议无法验证（没有可测指标），已过期" % len(stale)
    else:
        note = "没有需要回看的建议"

    return {"checked": changed, "open": len(opens),
            "converging": len(conv), "holding": len(hold),
            "diverging": len(div), "stale": len(stale),
            "items": items[-10:], "note": note}


def stats() -> dict:
    """汇总哪些建议长期无效（该降频/换说法）。"""
    d = _load()
    items = d.get("items") or []
    by_key: dict = {}
    for it in items:
        k = str(it.get("key") or "?")
        st = str(it.get("status") or "open")
        row = by_key.setdefault(k, {"key": k, "total": 0,
                                    "converging": 0, "holding": 0,
                                    "diverging": 0, "stale": 0, "open": 0})
        row["total"] += 1
        if st in row:
            row[st] += 1
    rows = sorted(by_key.values(), key=lambda r: -r["total"])
    # 长期无效：holding + diverging 占多数，且总数 ≥2
    ineffective = [r for r in rows
                   if r["total"] >= 2 and (r["holding"] + r["diverging"]) >= r["total"] * 0.5]
    return {"total": len(items), "keys": rows, "ineffective": ineffective,
            "note": ("有 %d 类建议长期无效（%s）——考虑降低频率或换说法"
                     % (len(ineffective), "、".join(r["key"] for r in ineffective))
                     if ineffective else "没有长期无效的建议")}


_KIND_CN = {"open": "待观察", "converging": "在起作用",
            "holding": "说了没采纳", "diverging": "反向变化", "stale": "无法验证"}


def render_review(rep: dict) -> str:
    lines = ["元认知回看：" + str(rep.get("note") or "")]
    items = rep.get("items") or []
    if items:
        lines.append("")
        for it in items[-8:]:
            st = str(it.get("status") or "open")
            mark = {"converging": "✓", "holding": "·", "diverging": "✗",
                    "stale": "?", "open": "…"}.get(st, "·")
            metric = str(it.get("metric") or "-")
            base = it.get("baseline")
            cur = it.get("current")
            delta = ""
            if base is not None and cur is not None:
                delta = "  %.1f→%.1f" % (float(base), float(cur))
            lines.append("  %s [%s] %s%s  %s"
                         % (mark, _KIND_CN.get(st, st), metric, delta,
                            str(it.get("text") or "")[:50]))
    return "\n".join(lines)


def render_stats(rep: dict) -> str:
    lines = ["元认知统计：共 %d 条建议记录" % rep.get("total", 0)]
    for r in (rep.get("keys") or [])[:8]:
        lines.append("  %-14s 共%d  在起作用%d  没采纳%d  反向%d"
                     % (r["key"], r["total"], r["converging"],
                        r["holding"], r["diverging"]))
    if rep.get("note"):
        lines.append("")
        lines.append("  " + rep["note"])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="元认知闭环：建议 → 回看是否生效")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("advise", help="登记一条建议")
    a.add_argument("key")
    a.add_argument("text")
    a.add_argument("--metric", default="", choices=["", *_METRICS])
    a.add_argument("--expect", default="down", choices=["up", "down"])
    a.add_argument("--window-hours", type=float, default=24.0)

    r = sub.add_parser("review", help="回看未结建议")
    r.add_argument("--json", action="store_true")

    s = sub.add_parser("stats", help="哪些建议长期无效")
    s.add_argument("--json", action="store_true")

    l = sub.add_parser("list", help="列出最近建议")
    l.add_argument("--json", action="store_true")

    args = ap.parse_args()
    if args.cmd == "advise":
        it = advise(args.key, args.text, args.metric, args.expect, args.window_hours)
        print("已登记建议「%s」：%s" % (it["key"], it["text"]))
        if it["metric"]:
            print("  指标 %s 基线 %s，期望 %s，窗口 %.0f 小时"
                  % (it["metric"], it["baseline"], it["expect"], args.window_hours))
        else:
            print("  未指定指标——无法验证是否生效（会标 stale）")
    elif args.cmd == "review":
        rep = review()
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json
              else render_review(rep))
    elif args.cmd == "stats":
        rep = stats()
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json
              else render_stats(rep))
    else:
        d = _load()
        items = d.get("items") or []
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
        else:
            print("最近 %d 条建议：" % len(items))
            for it in items[-10:]:
                print("  [%s] %s  %s"
                      % (it.get("status"), it.get("metric") or "-",
                         str(it.get("text") or "")[:60]))
