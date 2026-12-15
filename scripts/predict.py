#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下一句推测（predict）：不猜原话，猜**意图类别**，并分层。

## 为什么不猜原话

自由生成「下一句会说什么」几乎必错，而且错了没有价值。
改成猜「意图类别 + 依据」：猜中能提前准备（预取记忆、调注入优先级），
猜错只是没准备，不产生副作用。

## 三层结构（借鉴 Google StreamVibe，2026-10）

调研结论（360 引擎检索，Bing/DuckDuckGo 当时不可用）：

- **对话状态跟踪（DST）**是学术界标准框架：不生成整句，只推断「意图+约束」的
  概率分布（ToD-BERT 把对话行为预测做成**多标签分类**而非生成）——印证了本模块
  的取舍。
- **StreamVibe**（Google 等）把意图分成三类，这正是本模块的三层：

| 层 | 含义 | 灵枢里怎么判 |
|---|---|---|
| 显式 | 用户明说要做的 | 最近记忆里出现明确的动作词 |
| 隐式 | 没说但需要的（"我累了"→该收尾） | 情绪/疲惫类线索，不是请求 |
| 动态 | **刚变过的**（改口/换方向） | 近 2 天有 `valid_to`/`slot_change` 的记录 |

**动态层优先**：StreamVibe 的核心洞察是「用户临时变更时自动标记旧任务失效」，
意图刚变过时，旧候选就不该再排前面。

## 三条原则

1. **给候选，不给断言**：N 个候选各带置信度，由调用方决定用不用。
2. **纯规则，不调 LLM**：灵枢零依赖、小模型也能跑。
3. **没有线索就弃权**：不硬凑一个猜测。

## 用法

    python scripts/brain.py predict [--json] [--top N]
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 层名 → 中文
_LAYER_CN = {"explicit": "显式", "implicit": "隐式", "dynamic": "动态"}
# 排序权重：动态 > 显式 > 隐式（动态是"刚变过"，最该优先响应）
_LAYER_RANK = {"dynamic": 0, "explicit": 1, "implicit": 2}

# 意图类别 → (层, 触发关键词)
# 关键词命中最近记忆/标签就加权。类别刻意少而稳定：
# 太多会退化成"什么都可能"，等于没预测。
_INTENTS: list[tuple[str, str, tuple[str, ...]]] = [
    # —— 显式：用户明说要做的 ——
    ("让我修 bug", "explicit",
     ("bug", "错误", "报错", "失败", "崩溃", "异常", "修复", "修一下",
      "挂了", "不工作", "regression", "error", "traceback")),
    ("让我调研/查资料", "explicit",
     ("调研", "查一下", "搜索", "资料", "参考", "对比", "有没有类似",
      "研究", "看看别人", "论文")),
    ("让我写代码/改功能", "explicit",
     ("加一个", "增加", "实现", "功能", "支持", "改成", "重构",
      "拆分", "优化", "加个")),
    ("发布/部署", "explicit",
     ("发布", "推送", "publish", "部署", "上线", "打包", "版本")),
    ("问进展/要结论", "explicit",
     ("进展", "怎么样", "好了吗", "结果", "有没有", "完成", "状态",
      "你说说", "结论")),
    # —— 隐式：没说但需要的 ——
    ("该收尾/歇一歇", "implicit",
     ("累", "困", "睡", "休息", "不弄了", "先这样", "算了",
      "累了", "太晚", "明天再说")),
    ("需要安慰/情绪支持", "implicit",
     ("烦", "难受", "崩了", "气死", "郁闷", "压力", "焦虑", "心情")),
    ("在闲聊/试探", "implicit",
     ("哈哈", "随便聊聊", "你怎么看", "有意思", "好玩", "谢谢")),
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
                   "hour": datetime.now().hour, "bucket": "",
                   "recent_changes": [], "errors": []}
    clues["bucket"] = _hour_bucket(clues["hour"])

    # ① 话题栈
    try:
        import mem_topic
        for t in mem_topic.load_topics() or []:
            name = str(t.get("name") or "").strip()
            if name:
                clues["topics"].append({"name": name,
                                        "weight": float(t.get("weight") or 0)})
        clues["topics"].sort(key=lambda x: -x["weight"])
    except Exception as exc:  # noqa: BLE001
        clues["errors"].append("topics:%s" % type(exc).__name__)

    # ② 最近记忆 + ③ 近期的"改口"痕迹（动态层的依据）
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
            k = str(m.get("kind") or "?")
            clues["kinds"][k] = clues["kinds"].get(k, 0) + 1
            for tg in (m.get("tags") or []):
                key = str(tg).strip()
                if key:
                    clues["tags"][key] = clues["tags"].get(key, 0) + 1
            # 改口痕迹：被取代（superseded_by）或写了失效时间（valid_to）
            # —— 这就是 StreamVibe 说的"用户变更需求"，说明意图刚变过
            if m.get("superseded_by") or m.get("valid_to") or m.get("slot_change"):
                sc = m.get("slot_change") or {}
                clues["recent_changes"].append({
                    "slot": str(sc.get("slot") or ""),
                    "from": str(sc.get("from") or "")[:20],
                    "to": str(sc.get("to") or "")[:20],
                    "text": str(m.get("text") or "")[:60],
                })
    except Exception as exc:  # noqa: BLE001
        clues["errors"].append("recent:%s" % type(exc).__name__)

    return clues


def _score_intents(clues: dict) -> list[dict]:
    """给每个意图类别打分。分数来源全部可解释，便于打印依据。"""
    blob = " ".join(
        (r.get("text") or "") + " " + " ".join(r.get("tags") or [])
        for r in clues.get("recent") or []
    ).lower()

    out = []
    for label, layer, kws in _INTENTS:
        hits = [k for k in kws if k.lower() in blob]
        if not hits:
            continue
        # 命中词数归一：1 个词 0.35，越多越高，封顶 0.75
        score = min(0.75, 0.35 + 0.10 * (len(hits) - 1))
        reason = "命中：" + "、".join(hits[:4])
        # 话题权重加成
        for t in (clues.get("topics") or [])[:5]:
            if any(k.lower() in t["name"].lower() for k in kws):
                score = min(0.95, score + 0.15 * min(1.0, t["weight"]))
                reason += "；话题「%s」相关" % t["name"]
                break
        out.append({"intent": label, "layer": layer,
                    "layer_cn": _LAYER_CN[layer],
                    "confidence": round(score, 3), "reason": reason})
    # 层内按置信度降序（层的优先级由 predict() 统一处理）
    out.sort(key=lambda x: -x["confidence"])
    return out


def _dynamic_candidates(clues: dict) -> list[dict]:
    """动态层：近期发生过改口 → 意图可能刚变，给一条明确候选。

    这是 StreamVibe 的核心洞察落地：用户临时变更需求时，
    旧的推测不该继续排第一，应当提示"方向变了"。
    """
    changes = clues.get("recent_changes") or []
    if not changes:
        return []
    c = changes[0]
    if c.get("slot"):
        reason = "近期改口：%s 从「%s」改成「%s」" % (c["slot"], c["from"], c["to"])
    else:
        reason = "近期有 %d 条记忆被取代/失效，方向可能已变" % len(changes)
    # 置信度随改口条数上升，但不超过显式意图的天花板
    score = min(0.85, 0.45 + 0.10 * (len(changes) - 1))
    return [{"intent": "方向可能刚变（先确认再动手）", "layer": "dynamic",
             "layer_cn": _LAYER_CN["dynamic"],
             "confidence": round(score, 3), "reason": reason}]


def predict(top: int = 5) -> dict:
    """返回 {clues, candidates, note}。candidates 已排序（动态优先）。"""
    clues = gather_clues()
    cands = _dynamic_candidates(clues) + _score_intents(clues)
    # v6.41.1：**动态层强制优先**，不能只靠置信度排。
    # 实测踩过：显式 0.65 > 动态 0.45，结果"刚改口"的提示被压到第二位，
    # 而 StreamVibe 的核心洞察恰恰是「用户变更需求时旧的推测不该再排前面」。
    # 所以先按层排（动态 > 显式 > 隐式），层内再按置信度。
    cands.sort(key=lambda x: (_LAYER_RANK.get(x["layer"], 9), -x["confidence"]))
    cands = cands[:max(1, top)]

    note = ""
    if clues["bucket"] in ("深夜", "凌晨"):
        note = "当前是%s，历史上这个时段更偏收尾/闲聊，显式意图可信度可下调" % clues["bucket"]
    if not cands:
        note = note or "最近记忆里没有明显意图线索——此时应当不给推测（弃权也是一种答案）"

    return {"clues": {
                "bucket": clues["bucket"],
                "topics": clues["topics"][:5],
                "recent_count": len(clues["recent"]),
                "top_tags": sorted(clues["tags"].items(), key=lambda kv: -kv[1])[:6],
                "recent_changes": len(clues["recent_changes"]),
                "errors": clues["errors"],
            },
            "candidates": cands,
            "note": note}


def render(rep: dict) -> str:
    c = rep.get("clues") or {}
    lines = ["推测（%s，看最近 %s 条记忆，%s 条改口痕迹）"
             % (c.get("bucket") or "?", c.get("recent_count") or 0,
                c.get("recent_changes") or 0)]
    topics = c.get("topics") or []
    if topics:
        lines.append("  话题栈：" + "、".join(
            "%s(%.2f)" % (t["name"], t["weight"]) for t in topics[:4]))
    tags = c.get("top_tags") or []
    if tags:
        lines.append("  高频标签：" + "、".join("%s×%d" % (k, v) for k, v in tags[:5]))

    cands = rep.get("candidates") or []
    if not cands:
        lines.append("")
        lines.append("  没有够格的候选（弃权）")
    else:
        # 按层分组展示，而不是平铺——让"显式/隐式/动态"一眼可见
        for layer in ("dynamic", "explicit", "implicit"):
            grp = [x for x in cands if x["layer"] == layer]
            if not grp:
                continue
            lines.append("")
            lines.append("【%s】" % _LAYER_CN[layer])
            for x in grp:
                lines.append("  · %-16s %.2f  —— %s"
                             % (x["intent"], x["confidence"], x["reason"]))
    if rep.get("note"):
        lines.append("")
        lines.append("注：" + rep["note"])
    if c.get("errors"):
        lines.append("（降级的信号源：%s）" % "、".join(c["errors"]))
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="下一句推测（三层：显式/隐式/动态）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--top", type=int, default=6)
    a = ap.parse_args()
    r = predict(a.top)
    if a.json:
        import json
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(render(r))
