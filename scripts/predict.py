#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下一句推测（predict）：不猜用户的原话，猜**意图类别**。

## 为什么不猜原话

「下一句会说什么」的自由生成几乎必错，而且错了没有价值。
改成猜「意图类别 + 依据」：猜中能提前准备（预取记忆、调优先级），
猜错也只是没准备，不产生副作用。这是本项目刻意选择的取舍。

## 三条原则

1. **给候选，不给断言**：输出 N 个候选各带置信度，由调用方决定用不用。
2. **纯规则，不调 LLM**：灵枢零依赖、小模型也能跑，每次推测都联网不现实。
3. **可解释**：每个候选必须带「依据」，否则无法判断它是不是在瞎猜。

## 信号源（都是本地现成的）

- 话题栈（`mem_topic.load_topics`：名称 + 权重）
- 最近记忆（`memory.load_all`：kind / tags / text，取近 N 天）
- 时段（凌晨/上午/下午/深夜，影响「干活」还是「闲聊」）

## 用法

    python scripts/brain.py predict            # 人类可读
    python scripts/brain.py predict --json     # 机器读
    python scripts/brain.py predict --top 3    # 只要前 3 个候选
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 意图类别 → 触发关键词。关键词命中最近记忆/tags 就加权。
# 刻意保持**少而稳定**：类别太多会退化成"什么都可能"，等于没预测。
_INTENTS: list[tuple[str, tuple[str, ...]]] = [
    ("让我修 bug", ("bug", "错误", "报错", "失败", "崩溃", "异常", "修复", "修一下",
                    "挂了", "不工作", "regression", "error", "traceback")),
    ("让我调研/查资料", ("调研", "查一下", "搜索", "资料", "参考", "对比", "有没有类似",
                        "研究", "看看别人", "论文")),
    ("问进展/要结论", ("进展", "怎么样", "好了吗", "结果", "有没有", "完成", "状态",
                      "你说说", "结论")),
    ("让我写代码/改功能", ("加一个", "增加", "实现", "功能", "支持", "改成", "重构",
                          "拆分", "优化", "加个")),
    ("发布/部署", ("发布", "推送", "推送上去", "publish", "部署", "上线", "打包", "版本")),
    ("闲聊/情绪", ("累", "烦", "开心", "心情", "谢谢", "哈哈", "怎么样啊", "聊聊")),
]

_WINDOW_DAYS = 2.0       # 看最近几天的记忆
_MAX_RECENT = 60         # 最多取多少条


def _hour_bucket(hour: int) -> str:
    if hour < 6:
        return "凌晨"
    if hour < 12:
        return "上午"
    if hour < 18:
        return "下午"
    if hour < 23:
        return "晚上"
    return "深夜"


def gather_clues(days: float = _WINDOW_DAYS) -> dict:
    """收集线索。任何一路失败都降级为空，绝不让推测本身崩溃。"""
    clues: dict = {"topics": [], "recent": [], "tags": {}, "kinds": {},
                   "hour": datetime.now().hour, "bucket": "", "errors": []}
    clues["bucket"] = _hour_bucket(clues["hour"])

    # ① 话题栈
    try:
        import mem_topic
        for t in mem_topic.load_topics() or []:
            name = str(t.get("name") or "").strip()
            if not name:
                continue
            clues["topics"].append({"name": name,
                                    "weight": float(t.get("weight") or 0)})
        clues["topics"].sort(key=lambda x: -x["weight"])
    except Exception as exc:  # noqa: BLE001
        clues["errors"].append("topics:%s" % type(exc).__name__)

    # ② 最近记忆
    try:
        import memory
        now = datetime.now().timestamp()
        cut = now - days * 86400
        rows = [m for m in memory.load_all()
                if isinstance(m, dict) and float(m.get("created") or 0) >= cut]
        rows.sort(key=lambda m: float(m.get("created") or 0), reverse=True)
        for m in rows[:_MAX_RECENT]:
            clues["recent"].append({
                "kind": str(m.get("kind") or ""),
                "text": str(m.get("text") or "")[:120],
                "tags": [str(x) for x in (m.get("tags") or [])][:6],
            })
            clues["kinds"][str(m.get("kind") or "?")] = \
                clues["kinds"].get(str(m.get("kind") or "?"), 0) + 1
            for tg in (m.get("tags") or []):
                key = str(tg).strip()
                if key:
                    clues["tags"][key] = clues["tags"].get(key, 0) + 1
    except Exception as exc:  # noqa: BLE001
        clues["errors"].append("recent:%s" % type(exc).__name__)

    return clues


def _score_intents(clues: dict) -> list[dict]:
    """给每个意图类别打分。分数来源全部可解释，便于打印依据。"""
    # 把最近记忆正文与标签拼成一个可搜索的大字符串
    blob = " ".join(
        (r.get("text") or "") + " " + " ".join(r.get("tags") or [])
        for r in clues.get("recent") or []
    ).lower()

    out = []
    for label, kws in _INTENTS:
        hits = [k for k in kws if k.lower() in blob]
        if not hits:
            continue
        # 命中词数归一：1 个词 = 0.35，越多越高，封顶 0.75
        score = min(0.75, 0.35 + 0.10 * (len(hits) - 1))
        # 话题权重加成：如果最近话题里出现同类词，再加分
        for t in (clues.get("topics") or [])[:5]:
            if any(k.lower() in t["name"].lower() for k in kws):
                score = min(0.95, score + 0.15 * min(1.0, t["weight"]))
                break
        out.append({"intent": label, "confidence": round(score, 3),
                    "reason": "命中关键词：" + "、".join(hits[:4])})
    out.sort(key=lambda x: -x["confidence"])
    return out


def predict(top: int = 5) -> dict:
    """返回 {clues, candidates, note}。candidates 已按置信度降序。"""
    clues = gather_clues()
    cands = _score_intents(clues)[:max(1, top)]

    # 时段作为弱信号：深夜/凌晨更可能是闲聊或收尾，不硬判，只写在 note 里
    note = ""
    if clues["bucket"] in ("深夜", "凌晨"):
        note = "当前是%s，历史上这个时段更偏收尾/闲聊，可信度可下调" % clues["bucket"]

    if not cands:
        note = note or "最近记忆里没有明显意图线索——此时应当不给推测（弃权也是一种答案）"

    return {"clues": {
                "bucket": clues["bucket"],
                "topics": clues["topics"][:5],
                "recent_count": len(clues["recent"]),
                "top_tags": sorted(clues["tags"].items(), key=lambda kv: -kv[1])[:6],
                "errors": clues["errors"],
            },
            "candidates": cands,
            "note": note}


def render(rep: dict) -> str:
    c = rep.get("clues") or {}
    lines = ["推测（%s，看最近 %s 条记忆）" % (c.get("bucket") or "?",
                                          c.get("recent_count") or 0)]
    topics = c.get("topics") or []
    if topics:
        lines.append("  话题栈：" + "、".join(
            "%s(%.2f)" % (t["name"], t["weight"]) for t in topics[:4]))
    tags = c.get("top_tags") or []
    if tags:
        lines.append("  高频标签：" + "、".join("%s×%d" % (k, v) for k, v in tags[:5]))
    lines.append("")
    cands = rep.get("candidates") or []
    if not cands:
        lines.append("  没有够格的候选（弃权）")
    else:
        lines.append("候选（按置信度）：")
        for i, x in enumerate(cands, 1):
            lines.append("  %d. %-14s %.2f  —— %s"
                         % (i, x["intent"], x["confidence"], x["reason"]))
    if rep.get("note"):
        lines.append("")
        lines.append("注：" + rep["note"])
    if c.get("errors"):
        lines.append("（降级的信号源：%s）" % "、".join(c["errors"]))
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="下一句推测")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--top", type=int, default=5)
    a = ap.parse_args()
    r = predict(a.top)
    if a.json:
        import json
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(render(r))
