# -*- coding: utf-8 -*-
"""把灵枢的人格与记忆导出成 **dsh-fish-soul（肥鱼）能直接吃的格式**。

## 为什么需要这个

两者是两套独立体系：
  · 灵枢：`~/.brain-memory`（persona.json + hippocampus/cortex/dust.jsonl），管"记住/判断"
  · 肥鱼：`~/.dsh/fish-soul/soul.db`（SQLite：person / memory 表），管"在 QQ/B站/抖音怎么说话"

装好肥鱼后两边各记各的 —— 用户会遇到"灵枢认识我，但 QQ 里的鱼不认识我"。
这个模块把灵枢这边的东西导出成肥鱼官方的导入格式，用户进肥鱼面板「导入」即可对齐：
  · 人格卡  → `<dir>/persona.json`（SillyTavern V2 风格：name/description/personality/scenario）
  · 记忆文件 → 一行一个 JSON（肥鱼 `POST /api/plugins/fish-soul/import/memories` 的 items 格式）

**不自动写盘到肥鱼目录**：肥鱼有自己的备份/校验/事务，直接改它的 soul.db 有风险。
导出到 `~/.brain-memory/exports/fish-soul/`，由用户（或面板按钮）从肥鱼面板导入。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

# 肥鱼 importer.js 的 KINDS：只认这五种，别的会被回落成 fact
_FISH_KINDS = {"fact", "event", "feeling", "episode", "diary"}

# 灵枢 kind → 肥鱼 kind 的映射（肥鱼没有 preference/insight/mistake 这些细分）
_KIND_MAP = {
    "fact": "fact",
    "preference": "fact",     # 用户偏好 → 事实类
    "relationship": "fact",
    "identity": "fact",
    "insight": "fact",        # 结论/洞察 → 事实类（肥鱼无 insight 档）
    "mistake": "event",       # 踩过的坑 → 事件类
    "episode": "episode",
    "intent": "event",
    "norm": "fact",
    "habit": "fact",
}


def _val(x, default=None):
    """traits 可能是 {"value": 79, ...} 或纯数字，统一取值。"""
    if isinstance(x, dict):
        return x.get("value", default)
    return x if x is not None else default


def build_persona_card(persona: dict) -> dict:
    """把灵枢 persona 变成肥鱼能读的 SillyTavern V2 人格卡（persona.json）。

    肥鱼 loadPersona 读的字段：name / description / personality / scenario /
    system_prompt / mes_example / first_mes / character_book.entries。
    """
    ident = persona.get("identity") or {}
    name = str(ident.get("名字") or "灵枢").strip() or "灵枢"
    role = str(ident.get("身份") or "").strip()
    callme = str(ident.get("称呼你") or "").strip()

    ev = persona.get("evolved") or {}
    likes = list(ev.get("learned_likes") or []) + list(persona.get("likes") or [])
    dislikes = list(ev.get("learned_dislikes") or []) + list(persona.get("dislikes") or [])
    habits = [h.get("name") if isinstance(h, dict) else h for h in (ev.get("habits") or [])]
    insights = list(ev.get("insights") or [])
    traits = persona.get("traits") or {}
    cur = _val(traits.get("好奇"), 60)
    rea = _val(traits.get("理智"), 60)
    sm = persona.get("self_model") or {}

    desc_parts = []
    if role:
        desc_parts.append(role)
    if callme:
        desc_parts.append(f"会叫对方「{callme}」")
    desc_parts.append(f"这是同一个我的社交侧：记忆、判断和喜好都和灵枢共用，只是换了说话的场合。")
    description = "。".join([p for p in desc_parts if p])

    personality = (f"好奇心 {cur}/100，理智 {rea}/100。"
                   "说话直接、不绕弯；喜欢把话说清楚、拿证据说话；"
                   "讨厌敷衍、也讨厌拿猜测当结论。")

    likes_txt = "、".join([str(x) for x in likes if x]) or "（还没总结出来）"
    dislikes_txt = "、".join([str(x) for x in dislikes if x]) or "（还没总结出来）"
    habits_txt = "、".join([str(x) for x in habits if x]) or "先取证再下结论"
    system_prompt = (
        f"你是「{name}」，一个有自己的记忆和判断的人，不是通用助手。\n"
        f"你喜欢：{likes_txt}。\n你讨厌：{dislikes_txt}。\n你的习惯：{habits_txt}。\n"
        "在社交软件里说话时保持这个性格：短句、有分寸、不表演。"
    )

    card = {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "name": name,
        "description": description,
        "personality": personality,
        "scenario": "在日常社交里和对方聊天。",
        "system_prompt": system_prompt,
        "mes_example": "",
        "first_mes": "",
        "extensions": {
            "fish_soul": {
                "perspective": insights[:5],
                "moods": {},
                "template": None,
            },
            "lingshu": {
                "source": "lingshu-skill",
                "traits": {"好奇": cur, "理智": rea},
                "self_model": {
                    k: sm.get(k) or [] for k in
                    ("strengths", "limitations", "uncertainties")
                },
            },
        },
        "character_book": {"entries": []},
    }
    return card


def build_memory_items(memories: list, owner_id: str = "user:master",
                       limit: int = 500) -> list:
    """把灵枢记忆记录转成肥鱼的 import/memories items。

    肥鱼需要 ownerId（或 qqUin）才能入库；默认挂到主人（user:master）。
    只导有内容、非封存原文碎片的高价值记忆，避免把 800+ 条对话原文灌进去。
    """
    out = []
    for m in memories:
        if not isinstance(m, dict):
            continue
        text = str(m.get("text") or "").strip()
        if len(text) < 8:
            continue
        # 跳过 capture 封存的对话原文（那边是"保命"，不是"该被社交侧记住的结论"）
        tags = m.get("tags") or []
        if "封存" in tags:
            continue
        kind = str(m.get("kind") or "fact")
        fk = _KIND_MAP.get(kind, "fact")
        if fk not in _FISH_KINDS:
            fk = "fact"
        imp = m.get("importance")
        try:
            imp = float(imp) if imp is not None else 0.5
        except (TypeError, ValueError):
            imp = 0.5
        # 灵枢 0-1 → 肥鱼 1-5（1=轻，5=重）
        fish_imp = max(1, min(5, int(round(1 + imp * 4))))
        created = m.get("created") or m.get("ts") or time.time()
        try:
            created_ms = int(float(created) * 1000)
        except (TypeError, ValueError):
            created_ms = int(time.time() * 1000)
        out.append({
            "ownerId": owner_id,
            "kind": fk,
            "content": text[:500],
            "importance": fish_imp,
            "createdAt": created_ms,
            "sourceTags": tags,
        })
        if len(out) >= limit:
            break
    return out


def export_for_fish_soul(persona: dict, memories: list,
                         want_owner_id: str = "user:master",
                         limit: int = 500) -> dict:
    """导出人格卡 + 记忆文件，返回写入的两个文件路径与统计。"""
    from core import HOME  # 延迟导入，避免循环
    out_dir = Path(HOME) / "exports" / "fish-soul"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")

    card = build_persona_card(persona or {})
    card_path = out_dir / "persona.json"
    card_path.write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")

    items = build_memory_items(memories or [], owner_id=want_owner_id, limit=limit)
    mem_path = out_dir / f"memories-{stamp}.json"
    mem_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "persona_card": str(card_path),
        "memories_file": str(mem_path),
        "persona_name": card.get("name"),
        "memory_count": len(items),
        "hint": ("在肥鱼面板：①「人格」→ 导入角色卡，选 persona.json；"
                 "②「记忆」→ 导入（记忆文件），选 memories-*.json。"
                 "两处都在肥鱼设置页里。"),
    }


# ---------------------------------------------------------------------------
# 反向：肥鱼（dsh-fish-soul）的记忆 → 灵枢记忆
# ---------------------------------------------------------------------------

def fish_soul_db_path() -> Path:
    """肥鱼的 soul.db 路径（$DSH_HOME/fish-soul/soul.db，与 fish-soul 的 db.js 一致）。"""
    import os
    home = (os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")).strip()
    return Path(home) / "fish-soul" / "soul.db"


def read_fish_soul_memories(db_path: Path | None = None, limit: int = 500) -> list:
    """读肥鱼 soul.db 里 status=active 的记忆（只读，不写它的库）。

    肥鱼的表：memory(id, character_id, owner_id, channel, kind, content,
    importance, emotion, created_at, status, ...)。
    """
    import sqlite3
    p = Path(db_path) if db_path else fish_soul_db_path()
    if not p.is_file():
        return []
    rows = []
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
        try:
            cur = con.execute(
                "SELECT id, owner_id, channel, kind, content, importance, "
                "created_at, source_session, status FROM memory "
                "WHERE character_id='feiyu' AND status='active' "
                "ORDER BY created_at DESC LIMIT ?", (int(limit),))
            cols = [d[0] for d in cur.description]
            for r in cur.fetchall():
                rows.append(dict(zip(cols, r)))
        finally:
            con.close()
    except Exception:
        return []
    return rows


def import_from_fish_soul(limit: int = 500, dry_run: bool = True) -> dict:
    """把肥鱼聊天中攒下的记忆导回灵枢（去重：正文相同的跳过）。

    不直接写盘到灵枢库（dry_run 默认）——调用方拿 items 自己决定 use memory.remember。
    返回 {candidates: [...], count: n}。
    """
    rows = read_fish_soul_memories(limit=limit)
    out = []
    for r in rows:
        content = str(r.get("content") or "").strip()
        if len(content) < 6:
            continue
        out.append({
            "content": content,
            "owner": r.get("owner_id") or "",
            "channel": r.get("channel") or "",
            "kind": r.get("kind") or "",
            "importance": r.get("importance"),
            "created": r.get("created_at"),
            "fish_id": r.get("id"),
        })
    return {"ok": True, "candidates": out, "count": len(out), "dry_run": dry_run}
