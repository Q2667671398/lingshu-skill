#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 · 回复风格体检（B3）

缺口：`persona check` 只验结构（溯源/NaN/越界），`persona drift` 只算特征幅度，
**没有任何度量能回答"我说话的方式有没有跑偏"**。

做法：从宿主实时会话里取灵枢自己的回复（assistant + source=model），算一组
可复现的文本指标，与一份"基线"比对。基线默认取第一次体检时的快照，
存在 config.json 的 `style_baseline`，也可随时 `--save` 重设。

指标（都按千字归一，避免长短句混谈）：
  · avg_chars    每条回复平均字符数
  · avg_sent_len 平均句长（按 。！？!?换行 切）
  · comma / period / question / exclam / semicolon / dash  标点密度（个/千字）
  · bullet_ratio 以 - * · 开头的行占比（"是不是老写成清单"）

只用标准库；读不到会话就返回"无样本"，绝不抛。
"""
from __future__ import annotations

import re
import statistics
import time
from pathlib import Path

import core

MIN_LEN = 20          # 太短的回复不参与统计（"好的""收到"没有风格信息）
MIN_SAMPLES = 20      # 样本太少不下结论
PUNCT = {
    "comma": "，,",
    "period": "。",
    "question": "？?",
    "exclam": "！!",
    "semicolon": "；;",
    "dash": "—",
}
# 容忍度：超过即视为跑偏（保守，宁可漏报不要天天喊）
TOLERANCE = {
    "avg_sent_len": 0.50,
    "avg_chars": 0.60,
    "comma": 0.70,
    "period": 0.70,
    "question": 0.80,
}


def collect(limit: int = 200) -> list[str]:
    """取最近的灵枢回复全文（按时间正序）。失败返回空列表。"""
    try:
        import app_context
        p = app_context.find_session()
        if not p:
            return []
        evs = app_context.read_events(p)
    except Exception:
        return []
    out = []
    for e in evs:
        try:
            m = app_context._msg_of(e)
        except Exception as _e:
            core.log_event("style_check", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        kind = ((m.get("source") or {}).get("kind") or "")
        if kind and kind != "model":
            continue
        try:
            t = app_context._full_text(m).strip()
        except Exception as _e:
            core.log_event("style_check", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
        if len(t) >= MIN_LEN:
            out.append(t)
    return out[-limit:]


def metrics(texts: list[str]) -> dict:
    if not texts:
        return {"n": 0}
    chars = sum(len(t) for t in texts)
    sents = []
    for t in texts:
        for s in re.split(r"[。！？!?\n]+", t):
            s = s.strip()
            if s:
                sents.append(s)
    lines = [ln for t in texts for ln in t.splitlines() if ln.strip()]
    bullets = [ln for ln in lines if ln.strip().startswith(("-", "*", "·"))]
    out = {
        "n": len(texts),
        "chars": chars,
        "avg_chars": round(chars / len(texts), 1),
        "avg_sent_len": round(statistics.mean(len(s) for s in sents), 1) if sents else 0.0,
    }
    for key, marks in PUNCT.items():
        c = sum(t.count(m) for t in texts for m in marks)
        out[key] = round(c / chars * 1000, 1) if chars else 0.0
    out["bullet_ratio"] = round(len(bullets) / len(lines), 3) if lines else 0.0
    return out


def load_baseline() -> dict | None:
    try:
        b = (core.load_config() or {}).get("style_baseline")
        return b if isinstance(b, dict) and b.get("n") else None
    except Exception:
        return None


def save_baseline(m: dict) -> None:
    """把当前指标存成基线。core 没有 save_config——必须走它的锁 + 原子写。"""
    if getattr(core, "READONLY", False):
        raise PermissionError("记忆库当前只读，无法写入风格基线。")
    with core._locked(core.HOME / "config.json"):
        cfg = core.load_config() or {}
        cfg["style_baseline"] = {**m, "ts": int(time.time())}
        core.atomic_json(core.HOME / "config.json", cfg)


def compare(cur: dict, base: dict) -> tuple:
    """返回 (ok, deviations)。deviation = {指标: (当前, 基线, 相对变化%)}。"""
    devs = {}
    if not base or cur.get("n", 0) < MIN_SAMPLES or base.get("n", 0) < MIN_SAMPLES:
        return True, devs
    for key, tol in TOLERANCE.items():
        b = float(base.get(key) or 0)
        c = float(cur.get(key) or 0)
        if b <= 0:
            continue
        rel = (c - b) / b
        if abs(rel) > tol:
            devs[key] = (c, b, round(rel * 100, 1))
    return (len(devs) == 0), devs


def check(limit: int = 200) -> dict:
    texts = collect(limit)
    cur = metrics(texts)
    base = load_baseline()
    if cur.get("n", 0) == 0:
        return {"ok": True, "state": "no_samples", "metrics": cur,
                "baseline": base, "deviations": {},
                "note": "取不到灵枢回复样本（会话文件不可读或还没聊过）"}
    if not base:
        return {"ok": True, "state": "no_baseline", "metrics": cur,
                "baseline": None, "deviations": {},
                "note": "还没有基线；跑 `brain.py style --save` 建一份"}
    ok, devs = compare(cur, base)
    return {"ok": ok, "state": "ok" if ok else "drift", "metrics": cur,
            "baseline": base, "deviations": devs,
            "note": "" if ok else "风格与基线偏离较大（见 deviations）"}


HINT_TTL_SEC = 6 * 3600   # 提示缓存 6 小时（B4：周期性，不是每轮重算）


def hint(ttl: int = HINT_TTL_SEC) -> str:
    """生成一句紧凑的"语气提示"，默认 6 小时缓存（B4）。

    ⚠ 它会被塞进注入包，所以：**默认关闭**（config `style_hint` 为真才用），
    内容压到一行、只讲"该注意什么"，不复述指标全表。
    """
    try:
        cfg = core.load_config() or {}
        cache = cfg.get("style_hint_cache") or {}
        if isinstance(cache, dict) and cache.get("text") and \
                (time.time() - float(cache.get("ts") or 0)) < ttl:
            return str(cache["text"])
    except Exception:
        cfg = {}

    d = check()
    m = d.get("metrics") or {}
    n = m.get("n") or 0
    if n < MIN_SAMPLES:
        return ""
    notes = []
    if (m.get("avg_sent_len") or 0) > 60:
        notes.append("句子偏长，能断就断")
    if (m.get("bullet_ratio") or 0) > 0.45:
        notes.append("清单占比偏高，多写整句少堆条目")
    if (m.get("exclam") or 0) < 0.2 and (m.get("question") or 0) < 0.3:
        notes.append("语气偏平，该有起伏时别怕用问句")
    if not notes:
        notes.append("保持现在的节奏")
    text = (f"【语气】最近 {n} 条回复：平均句长 {m.get('avg_sent_len', 0)} 字、"
            f"列表行 {round((m.get('bullet_ratio') or 0) * 100)}%——" + "；".join(notes) + "。")
    try:
        if not getattr(core, "READONLY", False):
            with core._locked(core.HOME / "config.json"):
                c2 = core.load_config() or {}
                c2["style_hint_cache"] = {"ts": int(time.time()), "text": text}
                core.atomic_json(core.HOME / "config.json", c2)
    except Exception as _e:
        core.log_event("style_check", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return text


def render(d: dict) -> list[str]:
    m = d.get("metrics") or {}
    lines = [f"样本：{m.get('n', 0)} 条回复 / {m.get('chars', 0)} 字符"
             f"（平均 {m.get('avg_chars', 0)} 字/条）"]
    lines.append(f"平均句长 {m.get('avg_sent_len', 0)} 字；"
                 f"逗号 {m.get('comma', 0)}‰、句号 {m.get('period', 0)}‰、"
                 f"问号 {m.get('question', 0)}‰、感叹 {m.get('exclam', 0)}‰")
    lines.append(f"列表行占比 {m.get('bullet_ratio', 0)}"
                 f"（越高越像「清单式」回答）")
    b = d.get("baseline")
    if b:
        lines.append(f"基线：{b.get('n')} 条时 平均句长 {b.get('avg_sent_len')}、"
                     f"平均 {b.get('avg_chars')} 字/条")
    else:
        lines.append("基线：无（`style --save` 建立）")
    for k, (c, bb, rel) in (d.get("deviations") or {}).items():
        lines.append(f"⚠ {k}：{c} vs 基线 {bb}（{rel:+.1f}%）")
    if d.get("note"):
        lines.append(d["note"])
    return lines
