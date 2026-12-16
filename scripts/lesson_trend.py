#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""教训的趋势聚合（LS3-238）：找出「同一类故障反复出现」。

## 要解决的

可检索复盘库指出第二种失败模式——**趋势盲区**：
任何单条都像孤例，横看才发现「6/11 起事故同源」。

`shape_audit` 的 64 格趋势（v6.39.1）已能看分布变化，但**教训的 category
没有跨时间聚合**——同一类（如 network）反复出现时，看不出它是系统性问题。

## 判据

- 按 category 统计**近 N 天新增**（用 lessons 的 created）
- 某类占比 ≥ 阈值（默认 30%）且条数 ≥ 3 → 提示「这一类反复出现」
- 与 shape_audit 一致：**样本不足时明说"还看不出"**，不给假信号

## 用法

    python scripts/lesson_trend.py            # 近 30 天
    python scripts/lesson_trend.py --days 14
    python scripts/lesson_trend.py --json
"""
from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 最小样本：少于这么多条教训就不下结论（避免把 2 条当"趋势"）
MIN_SAMPLE = 5
# 某类占比超过此值视为"集中"
SHARE_ALERT = 0.30
# 某类至少这么多条才算"反复"
MIN_COUNT_ALERT = 3


def trend(days: int = 30) -> dict:
    """近 N 天教训的 category 聚合。纯只读。"""
    try:
        import mem_lesson
        rows = mem_lesson.load_lessons()
    except Exception as exc:  # noqa: BLE001
        return {"error": "读取教训失败：%s" % exc, "total": 0,
                "categories": [], "alerts": [], "note": ""}

    now = datetime.now().timestamp()
    cut = now - max(1, int(days)) * 86400
    recent = [r for r in rows if float(r.get("created") or 0) >= cut]
    total = len(recent)

    cats = Counter(str(r.get("category") or "(未分类)") for r in recent)
    listed = [{"category": k, "count": v,
               "share": round(v / total, 3) if total else 0.0}
              for k, v in cats.most_common()]

    alerts = [c for c in listed
              if c["category"] != "(未分类)"
              and c["count"] >= MIN_COUNT_ALERT
              and c["share"] >= SHARE_ALERT]

    if total < MIN_SAMPLE:
        note = ("近 %d 天只有 %d 条教训（需 ≥%d 才有统计意义）——现在看不出趋势。"
                % (days, total, MIN_SAMPLE))
        alerts = []     # 样本不足不出告警（与 shape_audit 的教训一致：宁可说不知道）
    elif alerts:
        note = "近 %d 天有 %d 条教训，其中 %s 反复出现——别当孤例看，查是不是同源。" % (
            days, total, "、".join("%s×%d" % (a["category"], a["count"]) for a in alerts))
    else:
        note = "近 %d 天 %d 条教训，分布分散，没有明显集中的类别。" % (days, total)

    return {"days": int(days), "total": total, "categories": listed,
            "alerts": alerts, "note": note}


def render(rep: dict) -> str:
    if rep.get("error"):
        return "[错误] " + rep["error"]
    lines = ["教训趋势（近 %d 天，共 %d 条）" % (rep.get("days", 0), rep.get("total", 0))]
    cats = rep.get("categories") or []
    if cats:
        lines.append("  类别分布：")
        for c in cats:
            flag = "  ⚠" if c["category"] in [a["category"] for a in rep.get("alerts") or []] else ""
            lines.append("    %-16s %2d 条（%.0f%%）%s"
                         % (c["category"], c["count"], c["share"] * 100, flag))
    if rep.get("note"):
        lines.append("  " + rep["note"])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="教训的趋势聚合（找重复同类故障）")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = trend(a.days)
    print(json.dumps(r, ensure_ascii=False, indent=2) if a.json else render(r))
