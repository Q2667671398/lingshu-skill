#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""激活系统（activation）：决定"什么时候该主动动一下"，以及"此刻带着什么感觉"。

## 核心设计（借鉴 Anima / 念起 / ClawCreek Drive）

> Anima：「主动性不是一个'决策大脑'，而是 `Scheduler + Drive System` 这对**内部生产者**——
> 它们只决定**何时唤醒**以及**让它此刻感觉到什么**，把自驱 prompt 注入输入队列。
> '做什么'永远交给 Agent Kernel 里的 LLM。」

这条是全部设计的锚点：
- 本模块**只回答"该不该动、为什么动、带着什么情绪动"**
- 绝不决定"动什么"（那是模型的事）

## 四种激活源

| 激活 | 触发条件 | 借鉴 |
|---|---|---|
| 闹钟激活 | 距上次活动超过间隔 | Anima 的 Scheduler |
| 欲望激活 | 某欲长期未满足（低于阈值） | ClawCreek 的 Drive（积累强度→进上下文） |
| 情绪激活 | 情绪强度/唤醒度过阈值 | ClawCreek 双层情感 |
| 念头激活 | 有未完成 intent / 待审核 / 记忆冲突 | 念起（读近期对话与记忆形成念头） |

## 为什么不做"概率骰子"

`jiwen`（积温）明确否定靠随机数决定要不要开口：
> 「不靠概率骰子的 AI 角色主动意识引擎」

灵枢原来有 `speak_up_prob`（纯概率）。本模块把它升级为**有依据的激活**——
每条激活都带 `why`，可解释、可关闭、可调阈值。

## 用法

    python scripts/brain.py activation          # 人类可读
    python scripts/brain.py activation --json   # 机器读
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 激活源 → (开关配置键, 默认开关)
# v6.41.7：**默认全开**（用户决定）。激活是灵枢"有主动性"的体现，
# 默认关掉就退化成了纯问答工具；觉得吵的用户可在面板「激活方式」里逐项关。
_SWITCHES = {
    "alarm": ("activation_alarm_enabled", True),
    "desire": ("activation_desire_enabled", True),
    "emotion": ("activation_emotion_enabled", True),
    "thought": ("activation_thought_enabled", True),
}

# 阈值（可通过 config 覆盖）
_DEFAULTS = {
    "activation_alarm_minutes": 90,      # 闹钟：距上次活动多少分钟算"该动了"
    "activation_desire_threshold": 35,   # 欲望：低于此值算"长期未满足"
    "activation_emotion_intensity": 0.6, # 情绪：强度超过此值算"值得带着"
}


def _cfg():
    try:
        import core
        return core.load_config() or {}
    except Exception:
        return {}


def _num(v, d):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _on(cfg, kind: str) -> bool:
    """该激活源是否开启。默认全开（对用户无感升级）。"""
    key, default = _SWITCHES[kind]
    v = cfg.get(key, default)
    return v is not False and str(v).lower() not in ("0", "false", "off", "no")


def _alarm(cfg) -> dict | None:
    """闹钟激活：距上次活动超过间隔。"""
    try:
        import core
        gap_min = _num(cfg.get("activation_alarm_minutes"), _DEFAULTS["activation_alarm_minutes"])
        # 用最近一条记忆的时间作为"上次活动"的代理（不额外写状态文件）
        import memory
        rows = memory.load_all()
        if not rows:
            return None
        last = max(_num(m.get("created"), 0) for m in rows if isinstance(m, dict))
        if last <= 0:
            return None
        idle_min = (core.now_ts() - last) / 60.0
        if idle_min < gap_min:
            return None
        return {"kind": "alarm", "score": min(1.0, idle_min / max(1.0, gap_min * 3)),
                "why": "距上次活动已 %.0f 分钟（阈值 %.0f）" % (idle_min, gap_min),
                "feeling": "有点安静久了，想找点事做"}
    except Exception:
        return None


def _desire(cfg) -> dict | None:
    """欲望激活：某欲长期未满足。"""
    try:
        import emotion
        eff = emotion.desire_effective() if hasattr(emotion, "desire_effective") else emotion.desire_state()
        thr = _num(cfg.get("activation_desire_threshold"), _DEFAULTS["activation_desire_threshold"])
        low = sorted(((k, v) for k, v in eff.items() if v < thr), key=lambda kv: kv[1])
        if not low:
            return None
        name, val = low[0]
        # 越低分越高
        score = max(0.0, min(1.0, (thr - val) / max(1.0, thr)))
        return {"kind": "desire", "score": round(0.4 + score * 0.6, 3),
                "why": "「%s」只有 %.0f/100（低于阈值 %.0f）" % (name, val, thr),
                "feeling": "缺「%s」——%s" % (name, emotion.DESIRES.get(name, ""))}
    except Exception:
        return None


def _emotion(cfg) -> dict | None:
    """情绪激活：强度/唤醒度过阈值。"""
    try:
        import emotion
        m = emotion.mood_now()
        thr = _num(cfg.get("activation_emotion_intensity"), _DEFAULTS["activation_emotion_intensity"])
        inten = _num(m.get("intensity"), 0)
        arousal = _num(m.get("arousal"), 0)
        peak = max(inten, arousal)
        if peak < thr:
            return None
        return {"kind": "emotion", "score": round(min(1.0, peak), 3),
                "why": "情绪强度 %.2f / 唤醒度 %.2f（阈值 %.2f），当前「%s」"
                       % (inten, arousal, thr, m.get("label") or "?"),
                "feeling": "此刻是「%s」" % (m.get("label") or "说不清")}
    except Exception:
        return None


def _thought(cfg) -> dict | None:
    """念头激活：有未完成的事在心里（intent / 待审 / 冲突）。

    借鉴「念起」：读近期状态形成内部念头，判断是否值得开口。
    """
    try:
        import memory
        rows = memory.load_all()
        pending = [m for m in rows if isinstance(m, dict) and m.get("review") == "pending"]
        conflicts = [m for m in rows if isinstance(m, dict) and m.get("conflicts")]
        # 未完成 intent：kind=intent 且没标 done
        intents = [m for m in rows if isinstance(m, dict)
                   and m.get("kind") == "intent" and m.get("status") != "done"]
        n = len(pending) + len(conflicts) + len(intents)
        if n <= 0:
            return None
        parts = []
        if intents:
            parts.append("%d 个未完成目标" % len(intents))
        if pending:
            parts.append("%d 条待审核" % len(pending))
        if conflicts:
            parts.append("%d 条记忆冲突" % len(conflicts))
        return {"kind": "thought", "score": round(min(1.0, 0.5 + n * 0.1), 3),
                "why": "心里有未了的事：" + "、".join(parts),
                "feeling": "有件事还没放下"}
    except Exception:
        return None


def check(cfg: dict | None = None) -> dict:
    """检查所有激活源，返回 {active, items, note}。

    items 按 score 降序；每项含 kind/score/why/feeling。
    **只给"该不该动/带着什么感觉"，不给"动什么"。**
    """
    cfg = cfg if cfg is not None else _cfg()
    items = []
    for kind, fn in (("alarm", _alarm), ("desire", _desire),
                     ("emotion", _emotion), ("thought", _thought)):
        if not _on(cfg, kind):
            continue
        try:
            r = fn(cfg)
        except Exception:
            r = None
        if r:
            items.append(r)
    items.sort(key=lambda x: -x.get("score", 0))

    if not items:
        note = "四条激活源都没触发——安静待着是正确状态（不靠概率骰子硬凑）"
    else:
        top = items[0]
        note = "建议动一下：%s（%s）" % (top["feeling"], top["why"])
    return {"active": bool(items), "items": items, "note": note,
            "switches": {k: _on(cfg, k) for k in _SWITCHES}}


_KIND_CN = {"alarm": "闹钟", "desire": "欲望", "emotion": "情绪", "thought": "念头"}


def render(rep: dict) -> str:
    lines = []
    sw = rep.get("switches") or {}
    on = [ _KIND_CN[k] for k, v in sw.items() if v]
    off = [ _KIND_CN[k] for k, v in sw.items() if not v]
    lines.append("激活源：开 %s%s" % ("、".join(on) or "无",
                                   ("；关 " + "、".join(off)) if off else ""))
    items = rep.get("items") or []
    if not items:
        lines.append("")
        lines.append("  （无激活）")
    else:
        lines.append("")
        for x in items:
            lines.append("  [%s] %.2f  %s" % (_KIND_CN.get(x["kind"], x["kind"]),
                                              x["score"], x["why"]))
            lines.append("        → 带着「%s」" % x["feeling"])
    if rep.get("note"):
        lines.append("")
        lines.append("  " + rep["note"])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="激活系统：该不该主动动一下")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rep = check()
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(render(rep))
