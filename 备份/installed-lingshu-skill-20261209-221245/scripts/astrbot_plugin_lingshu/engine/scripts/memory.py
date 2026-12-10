#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 灵枢 · 记忆：分层存储、编码/回忆、归档、工作记忆、capture、关联、注入与统计。"""

from __future__ import annotations

_GLOBAL_MEM_WRITE_VER = 0
_load_cache_ver = 0

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from core import *

# LS3-156（v6.20.1）：相似度阈值集中到 config.sim_thresholds。
# 模块级读一次即可——阈值属于配置，不需要每次调用重读。
_SIM_EXACT = sim_threshold("dup_exact", 0.92)
_SIM_TERM = sim_threshold("term_overlap", 0.25)
_SIM_STRONG = sim_threshold("dup_strong", 0.86)
_SIM_MERGE = sim_threshold("dup_merge", 0.55)
_SIM_WEAK = sim_threshold("dup_weak", 0.40)
import core  # noqa: E402
# LS4-FIX（6.7.1）：recall 打分用 actr_base_level（定义在 mem_score）、教训命中用
# bump_lesson_hit（定义在 mem_lesson）——此前只在函数体内裸调用，NameError 被
# except 吞成 warn，线上日志刷了 1886 次（ACT-R 频次加权从未生效）。
from mem_score import actr_base_level  # noqa: E402
from mem_lesson import bump_lesson_hit  # noqa: E402
# 进程内记忆缓存（2026-11-30）：避免单轮会话内重复读盘与重算哈希。
_load_cache = None
_load_cache_ts = 0
_load_cache_files = {}  # 教训库 lessons_file() 动态取 core.HOME，--home 切换后指向新目录

# 冲突检测的实质重叠门槛：交集词数 + jaccard。太低会满屏误报（实测 4/4 全是误报），
# 太高会漏掉真正的改口（同一件事换说法）。
CONFLICT_MIN_OVERLAP = 4
CONFLICT_MIN_JACCARD = 0.18


# ---------------------------------------------------------------- LS3-139（v6.24.1）
# 重要性累计 → 触发反思。机制来自 Generative Agents：单条记忆的重要性累加，
# 超过阈值就做一次 reflection，把碎片抽象成更高层的结论。
_REFLECT_STATE = "reflection-state.json"


def _reflect_state_path():
    return HOME / _REFLECT_STATE


def reflection_state() -> dict:
    """读反思累计状态。缺文件/坏文件都返回零值，不抛。"""
    st = {"cum_importance": 0.0, "count": 0, "last_reflection": 0, "since": 0}
    try:
        p = _reflect_state_path()
        if p.exists():
            import json as _j
            got = _j.loads(p.read_text(encoding="utf-8"))
            if isinstance(got, dict):
                st.update(got)
    except Exception:
        pass
    return st


def reflection_accumulate(importance: float) -> dict:
    """LS3-139：把一条新记忆的重要性累加进状态。返回最新状态。"""
    st = reflection_state()
    try:
        st["cum_importance"] = round(float(st.get("cum_importance") or 0.0)
                                     + max(0.0, float(importance or 0.0)), 4)
    except (TypeError, ValueError):
        pass
    st["count"] = int(st.get("count") or 0) + 1
    if not st.get("since"):
        st["since"] = int(now_ts())
    try:
        atomic_json(_reflect_state_path(), st)
    except Exception:
        pass
    return st


def reflection_due() -> dict:
    """LS3-139：现在该不该反思。返回 {due, cum, threshold, count}"""
    out = {"due": False, "cum": 0.0, "threshold": 0.0, "count": 0}
    try:
        th = float((load_config() or {}).get("reflection_threshold") or 0.0)
    except (TypeError, ValueError):
        th = 20.0
    st = reflection_state()
    cum = float(st.get("cum_importance") or 0.0)
    out.update({"cum": round(cum, 2), "threshold": th, "count": int(st.get("count") or 0)})
    # 阈值 <= 0 表示关闭自动触发
    out["due"] = bool(th > 0 and cum >= th)
    return out


def reflection_reset() -> dict:
    """LS3-139：反思做完了，累计清零重新开始。"""
    st = {"cum_importance": 0.0, "count": 0, "last_reflection": int(now_ts()),
          "since": int(now_ts())}
    try:
        atomic_json(_reflect_state_path(), st)
    except Exception:
        pass
    return st


# ---------------------------------------------------------------- LS3-138（v6.24.1）
# ADD / UPDATE / DELETE / NOOP 四操作显式裁决（对标 Mem0）。
# 原来只有一个 jaccard>=0.86 的合并阈值，把所有情况混在一起；
# 这里显式区分"重复无新意 / 补充了信息 / 该更新旧结论 / 全新内容"。

_OP_CHANGE_CUES = (
    "改用", "换成", "改成", "改为", "不再", "已经不用", "换了", "现在用",
    "戒了", "停了", "放弃", "移除", "删了", "退役", "不对", "不是这样",
)


def adjudicate_op(new_text: str, old_text: str, *,
                  new_terms: set | None = None,
                  old_terms: set | None = None,
                  dup_merge: float = 0.70,
                  dup_exact: float = 0.90) -> dict:
    """LS3-138：判定这次写入该走哪个操作。

    返回 {"op": "ADD|UPDATE|DELETE|NOOP", "sim": float, "reason": str}

    判据顺序（先强后弱）：
      1. DELETE —— 新文本含改口信号，且与旧文本语义相近（在改同一件事）
      2. NOOP   —— 相似度 >= dup_exact 且没带来新信息（旧文本不短于新文本）
      3. UPDATE —— 相似度 >= dup_merge 且新文本带来了新信息（更长 / 有新词）
      4. ADD    —— 其余
    """
    nt = new_terms if new_terms is not None else terms(new_text)
    ot = old_terms if old_terms is not None else terms(old_text)
    try:
        sim = float(jaccard(nt, ot))
    except Exception:
        sim = 0.0

    new_s = str(new_text or "")
    old_s = str(old_text or "")
    has_cue = any(c in new_s for c in _OP_CHANGE_CUES)
    new_terms_extra = {x for x in nt if x not in ot}

    # 判据顺序（阈值针对 bigram 分词实测校准，见函数 docstring）：
    # 1) DELETE：改口信号 + 有一定主题重合。改口往往换掉关键词，sim 天然偏低
    #    （实测 "用 MySQL" vs "不再用 MySQL 改用 PostgreSQL" 只有 0.33），
    #    所以这里门槛只要求 0.25，主要靠改口信号本身。
    if has_cue and sim >= 0.25:
        return {"op": "DELETE", "sim": round(sim, 3),
                "reason": "含改口信号且与旧记忆主题相关，旧结论应被取代"}

    # 2) NOOP：几乎完全重复，且没带来任何新信息
    #    bigram 分词下，完全一致是 1.0，加一个字就会掉到 0.9 以下——
    #    所以 0.90 实际等价于"一字不差"。
    if sim >= 0.90 and len(new_s) <= len(old_s) and not new_terms_extra:
        return {"op": "NOOP", "sim": round(sim, 3),
                "reason": "几乎完全重复且无新信息，只强化旧记忆"}

    # 3) UPDATE：同主题 + 带来新信息（补充后缀实测 sim≈0.77）
    if sim >= 0.70 and (len(new_s) > len(old_s) or new_terms_extra):
        return {"op": "UPDATE", "sim": round(sim, 3),
                "reason": "与旧记忆同主题但补充了新信息，应更新旧记录"}

    # 4) ADD：全新内容
    return {"op": "ADD", "sim": round(sim, 3), "reason": "相似度不足，作为新记忆写入"}


def is_second_order(m: dict) -> bool:
    """LS3-143：这条是不是"二阶记忆"（从别的记忆蒸馏/反思出来的）。

    判据（任一）：
      · 有 evidence_ids —— 做梦合并/蒸馏时记下的证据指针
      · kind == insight 且带 derived / reflection 标记
    为什么单独识别：二阶记忆压了多条一阶记忆的共性，信息密度更高，
    与原文同权会让"想明白的道理"永远排在"具体发生过的事"后面。
    """
    if not isinstance(m, dict):
        return False
    if m.get("evidence_ids"):
        return True
    if str(m.get("kind") or "") == "insight":
        tags = [str(t).lower() for t in (m.get("tags") or [])]
        if any(t in ("derived", "reflection", "反思", "蒸馏", "二阶") for t in tags):
            return True
        if m.get("derived") or m.get("reflection"):
            return True
    return False


def detect_conflicts(limit: int = 50) -> list:
    """启发式扫描"可能矛盾的记忆"（如「我用 Windows」vs「我改用 Linux」）。

    按实体分组，组内两两比较：词面有交集、且一条带改口/否定信号、另一条不带，
    就列为候选。只做提醒、不下结论——到底矛不矛盾由人来判。
    """
    records = load_all()
    by_entity: dict[str, list] = {}
    for m in records:
        # 做梦聚合条目是派生视图（把一批记忆压成一段摘要），与原记忆天然"一正一反"，
        # 那不是矛盾、是同一批数据的两种表示。它们早已被排除在注入/审核之外，
        # 冲突检测这里也要同样跳过，否则会稳定产出一条假 WARN。
        try:
            if _is_dream_aggregate(m.get("text", "")):
                continue
        except Exception:  # noqa: BLE001
            pass
        for ent in (m.get("entities") or []):
            by_entity.setdefault(str(ent), []).append(m)

    change_cues = ("改用", "换成", "改成", "改为", "不再", "已经不用", "换了", "现在用",
                   "现在不用", "不喝", "不吃", "不用", "戒了", "停了", "放弃", "移除", "删了")
    # 否定线索：短语级（去掉单字 "不"/"没"/"别"/"反" 后，"不知道"vs"知道"/"没问题"vs"问题"
    # 这类自然组合就不会再被误判成矛盾候选了）。
    neg_cues = ("不是", "不再", "没有", "没再", "别再", "反而", "不再说", "不再有")
    found, seen = [], set()

    def flag(a, b, reason):
        key = tuple(sorted((a["id"], b["id"])))
        if key in seen:
            return
        seen.add(key)
        found.append({
            "a": {"id": a["id"], "text": a["text"], "ts": a.get("created")},
            "b": {"id": b["id"], "text": b["text"], "ts": b.get("created")},
            "reason": reason,
        })

    for ent, members in by_entity.items():
        if len(members) < 2:
            continue
        # 实体聚合时限定同 (channel, user) 作用域内比较：跨 channel 或陌生人的记忆不会互相比矛盾
        _last_scope = None
        _scope_members = []

        def _in_scope(m1, m2):
            return str(m1.get("channel") or "") == str(m2.get("channel") or "") and str(m1.get("user") or "") == str(m2.get("user") or "")

        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                if a["id"] == b["id"] or not _in_scope(a, b):
                    continue
                ta, tb = terms(a.get("text", "")), terms(b.get("text", ""))
                inter = ta & tb
                if len(inter) < 1:
                    continue
                # 实质重叠门槛（2026-11-30）：原来只要共享 1 个词 + 一边带否定词就报冲突，
                # 实测 4 条全是误报——"laneai 金额显示已修好" vs "laneai provider 现状"
                # 共享的只是实体名，说的根本不是同一件事。
                # 要求：交集 ≥4 个词且 jaccard ≥0.18，才可能是"同一件事的两种说法"。
                _uni = ta | tb
                _jac = (len(inter) / len(_uni)) if _uni else 0.0
                if len(inter) < CONFLICT_MIN_OVERLAP or _jac < CONFLICT_MIN_JACCARD:
                    continue
                ca = any(c in a.get("text", "") for c in change_cues)
                cb = any(c in b.get("text", "") for c in change_cues)
                if ca != cb:
                    flag(a, b, f"关于「{ent}」的两条记忆词面相近，但其中一条带改口信号"
                               "（改用/不再/换成…），可能已经过时或更新了")
                    continue
                na = any(c in a.get("text", "") for c in neg_cues)
                nb = any(c in b.get("text", "") for c in neg_cues)
                if na != nb:
                    flag(a, b, f"关于「{ent}」的两条记忆一条肯定一条否定，可能互相矛盾")

    found.sort(key=lambda x: min(x["a"]["ts"] or 0, x["b"]["ts"] or 0), reverse=True)
    return found[:limit]


# ---------------------------------------------------------------- 审核闸

def pending_memory_reviews(brief: bool = False) -> list:
    """AI（做梦等）整理出来、还没人工确认的记忆。

    brief=True 时 text 只留前 40 个字符（超出加省略号），其余字段不变——
    注入层用它省 token（10 条全文≈+750 token，40 字摘要≈+200 token）；
    review / audit 等给人看的路径保持默认全文。
    """
    # 做梦机械聚合摘要（aggregate / 文本形态）是派生视图，不是需要人审的"新事实"，
    # 不进审核队列——否则每天开局都挂着"待审核1条"却是垃圾（P9 #64）
    out = [m for m in load_all()
           if m.get("review") == "pending" and m.get("layer") != "dust"
           and not m.get("aggregate")
           and not _is_dream_aggregate(m.get("text", ""))]
    if not brief:
        return out
    res = []
    for m in out:
        m = dict(m)          # 派生摘要副本：绝不改原记录（调用方可能拿去落盘）
        text = str(m.get("text") or "")
        if len(text) > 40:   # 按字符截断（中文一字算一字符），不是按字节
            m["text"] = text[:40] + "…"
        res.append(m)
    return res


def mark_auto_review_pending(mem_ids, review_source: str = "auto") -> int:
    """AI 自动整理写出的记忆默认进待审池：没有 review 字段的补 review="pending"。

    只给自动写入路径（work flush / daily 自动做梦沉淀）调用：这是审核闭环的
    "自动写入必待审"兜底。已有 review 的记录一律不覆盖（confirmed/discarded
    不会被降级，用户手动 remember 也不经过这里，完全不受影响）。
    review_source 仅在缺失时补一个来源约定值，已有来源照旧。
    返回本次补标条数。
    """
    if READONLY:
        return 0
    want = {str(x) for x in (mem_ids or []) if x}
    if not want:
        return 0
    marked = 0
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        for m in records:
            if (m.get("id") in want and not m.get("review")
                    and not m.get("aggregate")
                    and not _is_dream_aggregate(m.get("text", ""))):
                m["review"] = "pending"
                if not m.get("review_source"):
                    m["review_source"] = review_source
                marked += 1
        if marked:
            save_all(records)
    return marked


def ai_persona_changes(days: int = 7) -> list:
    """最近 N 天里由 AI（非手动）发起的人格变更，用于溯源与漂移告警。

    只返回用户尚未查看过的改动（ts > persona._ai_changes_viewed_at），
    这样用户点通知查看后通知就会消失，不会挂着烦 7 天。
    注意：做梦 traits 微调没过漂移门限也会写 history（field 带 "(漂移累积)"
    后缀、to 写"未过门限/未变"）——那些行什么都没改，不算 AI 改动，
    否则审核清单和漂移告警会被一堆"没生效的记账"撑得动不动就偏大。
    """
    p = load_persona()
    cutoff = now_ts() - days * 86400
    viewed = float(p.get("_ai_changes_viewed_at") or 0)
    out = []
    for h in p.get("history", []):
        if float(h.get("ts", 0)) < cutoff:
            continue
        if float(h.get("ts", 0)) <= viewed:
            continue   # 已查看过的 AI 改动不再计入通知
        src = str(h.get("source", ""))
        why = str(h.get("why", ""))
        field = str(h.get("field", ""))
        to = h.get("to")
        # 没真正改的记账行：字段带括号注记（如 "traits.幽默(漂移累积)"），
        # 或 to 是"未过门限/未变/撞在边界上"这类说明文字而非实际新值
        if "(" in field:
            continue
        # 运行时状态（state.mood_score / state.energy / state.closeness …）不算"改人格"：
        # 它们是每天按记忆情感倾向自动漂移的数值，有独立的 drift/mood 观测渠道。
        # 记进来只会让 audit 永远挂着一条假 WARN，还稀释真正的人格改动。
        if field.startswith("state."):
            continue
        if isinstance(to, str) and ("未过门限" in to or "未变" in to or "边界" in to):
            continue
        # 优先看 source 字段（比 why 可靠）；用户自己说的（初识回答、手动编辑、
        # 回滚、面板保存）不算 AI 私改
        if src:
            if src in ("面板", "用户", "手动编辑", "回滚", "restore", "persona restore"):
                continue
            if "初识" in src and "我自己" not in src:
                continue
            out.append(h)
            continue
        if ("用户" in why) or why in ("手动编辑", "回滚", "persona restore") or "初识" in why:
            continue
        out.append(h)
    return out


def mark_persona_changes_viewed() -> dict:
    """用户查看了 AI 人格改动通知：记下时间戳，之后这些改动不再计入通知。"""
    if READONLY:
        return {"ok": True}
    # 持 persona.json 写锁内"重新读再写"：load_persona() 返回的可能是旧快照，
    # 直接拿去 save 会把并发期间其他进程写入的人格改动覆盖丢。
    with _locked(HOME / "persona.json"):
        p = load_persona()
        p["_ai_changes_viewed_at"] = now_ts()
        save_persona(p)
    return {"ok": True}


def set_memory_review(mid: str, status: str) -> dict:
    """确认 / 废弃一条 AI 整理的记忆（confirm → 转正；discard → 移入淡忘区）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法审核。")
    status = str(status or "").strip().lower()
    if status not in ("confirm", "discard"):
        raise ValueError(f"非法 review 状态 {status!r}：只支持 confirm / discard")
    # 读-改-写整体放在写锁里：否则并发的 remember/dream 可能在我们读完之后插入新记忆，
    # 被这里的 save_all 用旧快照整库覆盖而丢失。
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == mid), None)
        if not target:
            raise ValueError(f"没有这条记忆：{mid}")
        if status == "confirm":
            target["review"] = "confirmed"
            target["review_at"] = now_ts()
            # 冲突裁决落地：这条转正了，它 conflicts 里指向的旧说法正式被取代
            # （superseded_by → 回忆默认跳过旧说法；同时清掉双方的冲突标记）
            for oid in target.get("conflicts") or []:
                old = next((m for m in records if m.get("id") == oid), None)
                if old is not None:
                    old["superseded_by"] = mid
                    old["conflict_flag"] = False
                    old["conflicts"] = [x for x in old.get("conflicts", []) if x != mid]
                    if not old.get("conflicts"):
                        old.pop("conflicts", None)
            if target.get("conflicts"):
                target.setdefault("links", [])
                target["links"] = list(dict.fromkeys(target["links"] + target["conflicts"]))
            target.pop("conflicts", None)
            target["conflict_flag"] = False
        elif status == "discard":
            # pinned 不许 discard：与 apply_dream 的 forget 同一道防线
            if target.get("pinned"):
                raise ValueError("这条记忆是用户置顶的，不能 discard，请直接 confirm 或手动处理")
            target["layer"] = "dust"
            target["forgotten_at"] = now_ts()
            target["review"] = "discarded"
            # 冲突裁决落地：新说法废弃 → 旧说法继续有效，清掉双方冲突标记
            for oid in target.get("conflicts") or []:
                old = next((m for m in records if m.get("id") == oid), None)
                if old is not None:
                    old["conflict_flag"] = False
                    old["conflicts"] = [x for x in old.get("conflicts", []) if x != mid]
            target.pop("conflicts", None)
        else:
            raise ValueError("状态只能是 confirm / discard")
        save_all(records)
    return target


def resolve_conflict_pair(winner_id: str, loser_id: str) -> dict:
    """人工一键裁决冲突（FEAT-04）：选定一条为胜出准则，另一条被其取代（superseded_by）。

    规则：
      1. loser 打上 superseded_by = winner_id（回忆默认跳过，但保留旧观念可回溯）
      2. 双向清理 conflicts 列表和 conflict_flag 标记
      3. winner 将 loser 加入 links（维持历史证据关联）
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法裁决冲突。")
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        # LS-024（v5.61）：禁止记录与自身进行冲突裁决！
        # 否则会生成 superseded_by=自身 的自环，或自身指向自身的死循环链接并导致记忆从回忆中消失。
        if str(winner_id).strip() == str(loser_id).strip():
            raise ValueError(f"冲突裁决的胜出记忆与被取代记忆不能是同一条记录：{winner_id}")
        w = next((m for m in records if m.get("id") == winner_id), None)
        l = next((m for m in records if m.get("id") == loser_id), None)
        if not w:
            raise ValueError(f"找不到胜出记忆：{winner_id}")
        if not l:
            raise ValueError(f"找不到被取代记忆：{loser_id}")
        l["superseded_by"] = winner_id
        l["conflict_flag"] = False
        if "conflicts" in l:
            l["conflicts"] = [x for x in l.get("conflicts", []) if x != winner_id]
            if not l["conflicts"]:
                l.pop("conflicts", None)
        w["conflict_flag"] = False
        if "conflicts" in w:
            w["conflicts"] = [x for x in w.get("conflicts", []) if x != loser_id]
            if not w["conflicts"]:
                w.pop("conflicts", None)
        w.setdefault("links", [])
        if loser_id not in w["links"]:
            w["links"].append(loser_id)
        save_all(records)
    log_event("memory", f"冲突裁决：{winner_id} 取代 {loser_id}")
    return {"ok": True, "winner": winner_id, "loser": loser_id}


# ---------------------------------------------------------------- 意图层（dual-mem L7）
# 目标/计划：用户说明的意图，跨会话保留，带状态与完成标记。与 work（12h 丢的
# 会话暂存）不同，intent 是长期记忆（kind=intent），完成/取消只是改状态不删除。

INTENT_STATES = ("active", "done", "cancelled")


def set_intent_state(mem_id: str, state: str) -> dict:
    """把一条 intent 记忆标记为 active/done/cancelled。返回更新后的记录。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法改意图状态。")
    state = str(state or "").strip().lower()
    if state not in INTENT_STATES:
        raise ValueError(f"非法意图状态 {state!r}：只支持 {'/'.join(INTENT_STATES)}")
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == str(mem_id)), None)
        if not target:
            raise ValueError(f"没有这条记忆：{mem_id}")
        if target.get("kind") != "intent":
            raise ValueError("这条记忆不是意图（kind 不为 intent）")
        target["intent_status"] = state
        target["intent_updated"] = now_ts()
        save_all(records)
    return target


def active_intents(limit: int = 8) -> list:
    """列出仍在进行中的意图（active、未过期、非 dust），按创建时间倒序。"""
    now = now_ts()
    out = []
    for m in recent(60):
        if m.get("kind") != "intent" or m.get("layer") == "dust":
            continue
        if str(m.get("intent_status") or "active").strip().lower() != "active":
            continue
        exp = _num(m.get("expires_at"), 0)
        if 0 < exp <= now:
            continue
        out.append(m)
    return out[:max(1, int(limit))]


def sweep_done_intents(days: float = 30.0) -> int:
    """LS2-015（v5.79）：长期意图完成/取消满 30 天自动沉淀至归档层，保持活跃层清晰。"""
    if READONLY:
        return 0
    now = now_ts()
    cutoff = now - max(1.0, float(days)) * DAY
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        to_archive = []
        for m in records:
            if m.get("kind") == "intent" and m.get("layer") != ARCHIVE_LAYER:
                st = str(m.get("intent_status") or "").lower()
                upd = _num(m.get("intent_updated") or m.get("created"), now)
                if st in ("done", "cancelled") and upd <= cutoff:
                    to_archive.append(m)
        if to_archive:
            arch_ids = {m["id"] for m in to_archive}
            for m in to_archive:
                m["layer"] = ARCHIVE_LAYER
                m["archived_at"] = now
                m["archived_reason"] = "intent_done_expired"
            _append_archive(to_archive)
            save_all([m for m in records if m["id"] not in arch_ids])
            log_event("intent", f"已归档 {len(to_archive)} 条满 {days:.0f} 天已完结意图")
            return len(to_archive)
    return 0


def review_report() -> dict:
    """待审核清单：AI 记忆 / AI 知识 / AI 人格变更。

    记忆按影响分（#45：注入字数 + 取代条数加权）降序——影响大的改动排前面，
    用户优先审"合并两条记忆、改写注入文本"这种大动作，而不是一条小补记。
    """
    mems = []
    # 旧 pending 记录没有 impact.superseded 字段：先扫一遍库建 superseded_by 反查表，
    # 避免 N 条待审记忆 × 整库扫描的 O(n²)
    _sup_count: dict = {}
    for _x in load_all():
        sb = _x.get("superseded_by")
        if sb:
            _sup_count[sb] = _sup_count.get(sb, 0) + 1
    for m in pending_memory_reviews():
        mid = m.get("id")
        if not mid:
            continue   # 畸形记录（缺 id）没法在报告里给定位，直接跳过
        imp = m.get("impact") if isinstance(m.get("impact"), dict) else {}
        n_sup = int(imp.get("superseded") or _sup_count.get(mid, 0))
        item = {"id": mid, "text": m.get("text", ""), "created": m.get("created"),
                "source": m.get("review_source", "dream"),
                "impact": {"chars": int(imp.get("chars") or len(m.get("text") or "")),
                           "entities": imp.get("entities") or m.get("entities") or [],
                           "superseded": n_sup}}
        # 影响分：注入字数为主，每取代一条旧记忆 +50 字当量（改写旧结论影响更大）
        item["_impact_score"] = item["impact"]["chars"] + 50 * item["impact"]["superseded"]
        mems.append(item)
    mems.sort(key=lambda x: x["_impact_score"], reverse=True)
    for x in mems:
        x.pop("_impact_score", None)
    try:
        import growth
        kn = [{"id": k.get("id"), "title": k.get("title", ""), "topic": k.get("topic", "")}
              for k in growth.knowledge_pending()]
    except Exception as e:
        log_event("review", f"待审核知识加载失败（growth 模块）：{e}", level="warn")
        kn = []
    return {"memories": mems, "knowledge": kn,
            "lessons": [{"id": l.get("id"), "text": l.get("text", ""),
                         "confidence": l.get("confidence", 0.5),
                         "evidence": l.get("evidence", [])}
                        for l in lessons_for_review()],
            "persona": [{"ts": h.get("ts"), "field": h.get("field"),
                         "from": h.get("from"), "to": h.get("to"), "why": h.get("why")}
                        for h in ai_persona_changes(7)]}


def review_counts() -> dict:
    rep = review_report()
    return {"memories": len(rep["memories"]), "knowledge": len(rep["knowledge"]),
            "lessons": len(rep.get("lessons", [])),
            "persona": len(rep["persona"])}


def bulk_memory_action(ids: list, action: str, value=None) -> dict:
    """面板批量操作：一次写锁内完成，避免 N 条逐条读-改-写整库。

    action:
      confirm / discard      —— 审核转正 / 废弃（移入淡忘区）
      importance             —— 批量设置重要性（value: 0-1 或 0-10）
      add_tags / remove_tags —— 批量加 / 删标签（value: list[str]）
      pin / unpin            —— 批量置顶 / 取消置顶
      delete                 —— 批量移入淡忘区（同 forget，不真删，可回捞）
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法批量修改。")
    ids = [str(x) for x in (ids or []) if str(x).strip()]
    if not ids:
        raise ValueError("没有选中任何记忆")
    if action not in ("confirm", "discard", "importance", "add_tags", "remove_tags",
                      "pin", "unpin", "freeze", "unfreeze", "delete"):
        raise ValueError("不支持的批量操作")
    # 预校验参数：坏值在动库之前就报清楚，别让 float(None) 之类变成 500
    imp_val = None
    tag_list = None
    if action == "importance":
        try:
            imp_val = float(value)
        except (TypeError, ValueError):
            raise ValueError("重要性必须是数字（1-10）")
        if imp_val < 0 or imp_val > 10:
            raise ValueError("重要性要在 0-10 之间")
    elif action in ("add_tags", "remove_tags"):
        if isinstance(value, str):
            tag_list = [t.strip() for t in re.split(r"[,，;；、\n]+", value) if t.strip()]
        elif isinstance(value, (list, tuple)):
            tag_list = [str(t).strip() for t in value if str(t).strip()]
        else:
            raise ValueError("标签必须是数组，或逗号分隔的文本")
        if not tag_list:
            raise ValueError("没有可用的标签")
    want = set(ids)
    updated = 0
    skipped_pinned: list = []
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        for m in records:
            if m.get("id") not in want:
                continue
            # LS-023（v5.71）：批量操作遵守置顶保护！
            # 单条 forget / set_memory_review(discard) / apply_dream(forget) 都
            # 硬拒置顶记忆，但批量 discard/delete 原来不看 pinned——面板一次
            # 全选就能把置顶记忆扫进淡忘区。现在口径统一：置顶记忆跳过并如实回报。
            if action in ("discard", "delete") and m.get("pinned") and m.get("layer") != "dust":
                skipped_pinned.append(m["id"])
                continue
            if action == "confirm":
                m["review"] = "confirmed"
                m["review_at"] = now_ts()
            elif action == "discard":
                m["layer"] = "dust"
                m["forgotten_at"] = now_ts()
                m["review"] = "discarded"
            elif action == "importance":
                # 刻度约定：>1 视为 10 分制（如 8 → 0.8），≤1 视为 0-1 小数。
                # 0.1~1 之间是合法小数；正好 1 当作满分 1.0（10 分制不会写 1）
                m["importance"] = round(max(0.0, min(1.0, imp_val / 10 if imp_val > 1 else imp_val)), 3)
            elif action == "pin":
                m["pinned"] = True
            elif action == "unpin":
                m["pinned"] = False
            elif action == "freeze":
                # #28 冻结 = 保留但不主动出现：召回/注入/做梦都不碰，show 仍可查
                m["frozen"] = True
                m["frozen_at"] = now_ts()
            elif action == "unfreeze":
                m["frozen"] = False
                m.pop("frozen_at", None)
            elif action == "delete":
                if m.get("layer") != "dust":
                    m["layer"] = "dust"
                    m["forgotten_at"] = now_ts()
                    m["detail"] = round(max(0.15, _num(m.get("detail"), 1.0) * 0.5), 2)
            elif action == "add_tags":
                cur = [str(t) for t in (m.get("tags") or [])]
                for t in tag_list:
                    if t not in cur:
                        cur.append(t)
                m["tags"] = cur
            elif action == "remove_tags":
                drop = set(tag_list)
                m["tags"] = [str(t) for t in (m.get("tags") or []) if str(t) not in drop]
            updated += 1
        if updated:
            save_all(records)
            # v4 #32：批量操作审计（含批量 delete/importance 等）
            audit_log("panel", f"bulk_{action}", f"{len(ids)}条", f"成功 {updated} 条")
    return {"updated": updated, "requested": len(ids), "action": action,
            "skipped_pinned": skipped_pinned,
            "review_counts": review_counts()}


def audit() -> dict:
    """一次自查：待审核项 + 冲突记忆 + 该做什么。"""
    rep = review_report()
    conf = detect_conflicts(20)
    tips = []
    if rep["memories"]:
        tips.append(f"有 {len(rep['memories'])} 条 AI 整理的记忆待审核："
                    "`review` 看全文 → `review confirm <id>` 或 `review discard <id>`。")
    if rep["knowledge"]:
        tips.append(f"有 {len(rep['knowledge'])} 条知识待审核：`knowledge review` → confirm/discard。")
    if rep.get("lessons"):
        tips.append(f"有 {len(rep['lessons'])} 条做梦提炼的教训待审核（#36）："
                    "`review` 看清单 → `review confirm <les_id>` 转正开始注入。")
    if rep["persona"]:
        tips.append(f"最近 7 天 AI 改了 {len(rep['persona'])} 次人格："
                    "`persona history` 看来源，跑偏就 `persona rollback <序号>`。")
    if conf:
        tips.append(f"有 {len(conf)} 组疑似冲突记忆：`detect-conflicts` 查看，别让旧记忆继续误导。")
    n_arch = len(load_archive())
    if n_arch:
        tips.append(f"归档层有 {n_arch} 条冷记忆（默认不参与回忆，原文保留）："
                    "`archive search <词>` 找、`archive restore <id>` 回捞。")
    if not tips:
        tips.append("干净：没有待审核项、没有明显冲突。")
    return {"counts": {"memories": len(rep["memories"]),
                       "knowledge": len(rep["knowledge"]),
                       "lessons": len(rep.get("lessons", [])),
                       "persona": len(rep["persona"]),
                       "conflicts": len(conf),
                       "archive": n_arch},
            "review": rep, "conflicts": conf, "tips": tips}


def diagnose() -> dict:
    """自诊断（doctor 思路）：不只展示记忆，还归因异常。

    检查项：
    - dead_links   死链：links/conflicts/superseded_by 指向不存在的 id（多来自手删/迁移丢数据）
    - open_conflicts 冲突未裁决：conflict_flag=True 的记忆对
    - bloat        数据膨胀：各层条数/单条超长/总体积异常，给出行数与阈值判断
    - folded/dust  淡忘区状态：折叠了多少、可还原通道是否健康
    - origin       来源归属完整率：project/session 字段缺失比例（老数据兼容性）
    """
    records = load_all()
    arch = load_archive()
    all_ids = {m.get("id") for m in records + arch if m.get("id")}

    # 死链：每条记忆的 links / conflicts / superseded_by 指向的 id 必须存在
    dead = []
    for m in records + arch:
        mid = m.get("id")
        refs = list(m.get("links") or [])
        refs += list(m.get("conflicts") or [])
        if m.get("superseded_by"):
            refs.append(m["superseded_by"])
        missing = [r for r in refs if r and r not in all_ids]
        if missing:
            dead.append({"id": mid, "missing": missing,
                         "text": (m.get("gist") or m.get("text", ""))[:60]})

    # 冲突未裁决
    open_conf = [{"id": m.get("id"), "text": (m.get("gist") or m.get("text", ""))[:60],
                  "conflicts": list(m.get("conflicts") or [])}
                 for m in records if m.get("conflict_flag")]

    # 数据膨胀：条数 / 超长条 / 文件体积
    sizes = {}
    total_bytes = 0
    for fname in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl", "archive.jsonl"):
        f = HOME / fname
        if f.exists():
            b = f.stat().st_size
            sizes[fname] = b
            total_bytes += b
    long_rows = [{"id": m.get("id"), "len": len(m.get("text", ""))}
                 for m in records if len(str(m.get("text", ""))) > 4000]
    layer_counts = {"hippo": 0, "cortex": 0, "dust": 0, "archive": 0}
    for m in records:
        lc = m.get("layer", "hippo")
        layer_counts[lc if lc in layer_counts else "hippo"] += 1
    layer_counts["archive"] = len(arch)
    bloat_warn = []
    # ⚠ 口径：淡忘区里大量是 **verbatim 封存原文**（用户明确要保真），它们本来就不该被
    # 折叠或归档。按原始 dust 数报警会把"设计如此"当成"膨胀"（实测 283 条里有 255 条
    # 是 verbatim，真正可回收只有 28 条，doctor 却天天喊超量）。所以只看**可回收量**。
    _dust_rows = [m for m in records if m.get("layer") == "dust"]
    _dust_locked = sum(1 for m in _dust_rows
                       if m.get("verbatim") or m.get("pinned")
                       or m.get("kind") == "identity" or m.get("review") == "pending")
    dust_reclaimable = max(0, len(_dust_rows) - _dust_locked)
    active_total = layer_counts["hippo"] + layer_counts["cortex"]
    if dust_reclaimable > active_total and dust_reclaimable > 200:
        bloat_warn.append(
            f"淡忘区可回收 {dust_reclaimable} 条已超过活跃层总和——考虑 fold 折叠或 archive 归档"
            f"（另有 {_dust_locked} 条封存原文/受保护，不计入）")
    if total_bytes > 50 * 1024 * 1024:
        bloat_warn.append(f"数据总体积 {total_bytes // 1024 // 1024}MB 偏大，检查是否有超长记忆条")
    if long_rows:
        bloat_warn.append(f"{len(long_rows)} 条记忆正文超过 4000 字，回忆注入会浪费上下文")

    # 淡忘可逆通道
    dust_rows = [m for m in records if m.get("layer") == "dust"]
    folded_n = sum(1 for m in dust_rows if m.get("folded"))

    # 来源归属完整率（新写入强制带，老数据可能缺 → 统计提示）
    with_origin = sum(1 for m in records if m.get("project"))
    origin_pct = round(with_origin * 100 / len(records), 1) if records else 100.0

    problems = []
    if dead:
        problems.append(f"{len(dead)} 条记忆带死链（指向不存在的 id）——多是做梦 apply 时 source_ids "
                        f"填了库里没有的 id（老版本写入时不校验）；不影响数据本身，"
                        f"可在面板点「清理死链」或跑 `memory fix-links` 一键清掉断链")
    if open_conf:
        problems.append(f"{len(open_conf)} 条冲突未裁决，旧说法仍在生效——去「记忆」页裁决")
    for w in bloat_warn:
        problems.append(w)

    return {"ok": not problems,
            "problems": problems,
            "dead_links": dead[:50],
            "open_conflicts": open_conf[:50],
            "bloat": {"layer_counts": layer_counts, "file_sizes": sizes,
                      "total_bytes": total_bytes, "long_rows": long_rows[:20]},
            "dust": {"count": len(dust_rows), "folded": folded_n},
            "origin": {"with_project": with_origin, "total": len(records), "pct": origin_pct}}


def fix_dead_links() -> dict:
    """一键清理死链（图数据库 dangling edge 的惰性 GC 思路）：

    扫描全部记忆（含归档层）的 links / conflicts / superseded_by，
    把指向不存在 id 的引用摘除，保留合法引用与记忆本身——只清链、不删记忆，
    数据零损失。superseded_by 被清掉的旧说法恢复"可被回忆看到"（本来指向的
    新说法不存在，取代关系不成立）。清理前自动打快照备份。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法清理死链。")
    ensure_home()
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        arch = load_archive()
        all_ids = {m.get("id") for m in records + arch if m.get("id")}
        changed, removed = 0, 0
        for m in records + arch:
            fixed = False
            links = [x for x in (m.get("links") or []) if x in all_ids]
            if links != (m.get("links") or []):
                removed += len((m.get("links") or [])) - len(links)
                m["links"] = links
                fixed = True
            if m.get("conflicts"):
                conf = [x for x in m["conflicts"] if x in all_ids]
                if conf != m["conflicts"]:
                    removed += len(m["conflicts"]) - len(conf)
                    if conf:
                        m["conflicts"] = conf
                    else:
                        m.pop("conflicts", None)
                        m.pop("conflict_flag", None)   # 双方都没了，冲突标记自然解除
                    fixed = True
            if m.get("superseded_by") and m["superseded_by"] not in all_ids:
                m.pop("superseded_by", None)
                removed += 1
                fixed = True
            if fixed:
                changed += 1
        if changed:
            # records（三个热层）与 arch（归档层）都已在原对象上就地修好，分别写回：
            # 归档层走专用通道覆写，不能混进 save_all（否则可能把归档文件清空）
            if arch:
                write_jsonl(HOME / "archive.jsonl", arch)
            save_all(records)
            log_event("diagnose", f"清理死链：修正 {changed} 条记忆、摘除 {removed} 个断链引用")
    return {"fixed_records": changed, "removed_refs": removed}


def _mem_hash(m: dict) -> str:
    """记忆哈希链节点：sha256(text + created + id 规范拼接)。

    v3.02 #25：每条记忆带 h（自身哈希）与 p_h（前一条的 h），构成校验链。
    只在新写入路径调用，recall 热路径绝不碰——不为校验拖慢回忆。
    """
    raw = f"{m.get('text', '')}\x1f{m.get('created', 0)}\x1f{m.get('id', '')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _seal_chain(records: list) -> None:
    """写盘前统一封链：给每条记忆重算 h、按顺序串 p_h（前一条的 h）。

    v3.02 #25：只在合法写入路径调用（remember 新增/合并都会改文本，统一重算
    才不会把自家写入误判成篡改）。历史存量记忆没有 h：首次写入时按当前顺序
    静默补齐——verify 对无 h 的条目跳过不算断裂，老库不报错，新写入续链。
    LS2-016（v5.79）：封链时严格检查自哈希，若计算结果为空则防御重算。
    """
    prev = ""
    for m in records:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        h = _mem_hash(m)
        if not h:
            raw = f"{m.get('text', '')}\x1f{m.get('created', 0)}\x1f{m.get('id', '')}"
            h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        m["h"] = h
        m["p_h"] = prev
        prev = h


def verify_integrity() -> dict:
    """v3.02 #25：校验记忆哈希链完整性。

    v3.90（P9 #59 / P6 #24）：**按文件粒度校验**——`write_jsonl` 是每个记忆层
    文件各自封链（每条文件 prev 从空开始），原来这里把 hippocampus+cortex+dust+
    archive 当一条连续链校验，必然误报断裂（真库实测清理前就 ok=false）。
    现在与封链粒度对齐：每个文件独立校验，返回是哪个文件、第几条断。

    返回 {"ok", "broken_at", "count", "broken_pos", "broken_file"}。
    无 h 的条目（历史存量）跳过不计为断裂；坏链只报告不修复。本函数只读不写。
    """
    total = 0
    broken_at, broken_id, broken_file = -1, None, None
    for name in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl", "archive.jsonl"):
        p = HOME / name
        if not p.is_file():
            continue
        rows = read_jsonl(p)
        total += len(rows)
        prev = ""
        for i, m in enumerate(rows):
            if not isinstance(m, dict) or not m.get("h"):
                continue  # 存量无哈希：跳过，不计断裂
            if broken_at < 0:
                # 链断判定：自身哈希对不上（内容被改），或 p_h 与前一条带哈希的 h 对不上
                if _mem_hash(m) != m["h"]:
                    broken_at, broken_id, broken_file = i, m.get("id"), name
                elif prev and m.get("p_h") != prev:
                    broken_at, broken_id, broken_file = i, m.get("id"), name
            prev = m["h"]
    return {"ok": broken_at < 0, "broken_at": broken_id, "count": total,
            "broken_pos": broken_at if broken_at >= 0 else None,
            "broken_file": broken_file}


def load_all() -> list:
    """三层热层合并；缺 id 的 dict 记录**补一个稳定 id**，并带进程内缓存（2026-11-30）。"""
    global _load_cache, _load_cache_ts, _load_cache_files, _load_cache_ver
    # LS2-003（v5.77）：增加全局版本计数 _load_cache_ver 对账，防并发同尺寸穿透
    _names = ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl")
    try:
        _cur_mtimes = {n: ((HOME / n).stat().st_mtime_ns, (HOME / n).stat().st_size)
                       for n in _names if (HOME / n).exists()}
    except OSError:
        _cur_mtimes = {}

    if _load_cache is not None and _cur_mtimes == _load_cache_files and _load_cache_ver == _GLOBAL_MEM_WRITE_VER:
        return [json.loads(json.dumps(m, ensure_ascii=False)) for m in _load_cache]

    raw = (read_jsonl(HOME / "hippocampus.jsonl")
           + read_jsonl(HOME / "cortex.jsonl")
           + read_jsonl(HOME / "dust.jsonl"))
    good, fixed, bad = [], 0, 0
    for r in raw:
        if not isinstance(r, dict):
            bad += 1
            continue
        if not r.get("id"):
            r = dict(r)
            seed = json.dumps({k: r.get(k) for k in
                               ("text", "kind", "created", "layer", "gist")},
                              ensure_ascii=False, sort_keys=True, default=str)
            r["id"] = "m_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
            fixed += 1
        good.append(r)
    if fixed:
        log_event("load", f"load_all 给 {fixed} 条缺 id 的记录补了内容哈希 id"
                          "（不再丢弃，避免 save_all 抹掉它们）", level="warning")
    if bad:
        log_event("load", f"load_all 跳过 {bad} 条非 dict 畸形记录", level="warning")

    _load_cache = good
    _load_cache_files = _cur_mtimes
    _load_cache_ts = time.time()
    return [json.loads(json.dumps(m, ensure_ascii=False)) for m in good]


def count_recent(layer: str, floor_ts: float, predicate=None) -> int:
    """只数不取：按时间下界流式统计某层新增记录数，避免全量 load_all 撑爆列表。

    JSONL 本来就要逐行扫（数据结构决定的），但这里逐行解析后只保留计数，
    不把所有 dict 攒进内存——统计/水位提醒这类只关心数量的场景省掉大对象。
    """
    path = HOME / f"{layer}.jsonl"
    if not path.exists():
        return 0
    n = 0
    for r in read_jsonl(path):
        if not (isinstance(r, dict) and r.get("id")):
            continue
        if _num(r.get("created"), 0) < floor_ts:
            continue
        if predicate is None or predicate(r):
            n += 1
    return n


def load_archive() -> list:
    """归档层独立读取：load_all 不含 archive，热查询集保持精简。

    所有现有路径（recall/forget/dream/remember…）行为不变；需要全量计数或展示时
    （stats / 面板 / audit / archive 命令）再显式合并 load_archive()。
    LS2-012（v5.79）：自动识别并跳过首行元数据（_schema == "archive_header"）。
    """
    raw = read_jsonl(HOME / "archive.jsonl")
    good, bad = [], 0
    for r in raw:
        if isinstance(r, dict):
            if r.get("_schema") == "archive_header":
                continue  # 跳过首行元数据描述
            if r.get("id"):
                good.append(r)
                continue
        bad += 1
    if bad:
        log_event("load", f"load_archive 跳过 {bad} 条畸形记录", level="warning")
    return good


def due_for_review(limit: int = 10) -> list:
    """v3.02 #10：到期该复核的事实类记忆。

    记入时带 --ttl/--review-at 的记忆，过了 review_by 时间点就算到期。
    只挑、不删不改——到期是"该找用户确认一下这条还作数吗"，不是失效。
    已被复核确认过的（review_by_confirmed）不再重复提醒。
    """
    now = now_ts()
    out = []
    for m in load_all() + load_archive():
        if m.get("layer") in ("dust",):
            continue
        by = _num(m.get("review_by"), 0)
        if not by or by > now:
            continue
        if m.get("review_by_confirmed"):
            continue
        out.append(m)
    out.sort(key=lambda m: _num(m.get("review_by"), 0))  # 最早到期的先提醒
    return out[:limit]


def mark_reviewed(mem_id: str) -> dict:
    """v3.02 #10：复核确认——用户确认这条事实仍作数。

    打 review_by_confirmed 标，due_for_review 不再挑它；有 ttl 的把 review_by
    顺延一个周期（确认一次=再来一轮保质期）。走 _strengthen_write 定向补丁，
    不整文件重写。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法执行复核确认。")
    ensure_home()
    mid = str(mem_id or "").strip()
    found = None
    for m in load_all() + load_archive():
        if str(m.get("id") or "") == mid:
            found = dict(m)
            break
    if not found:
        raise LookupError(f"没找到记忆 {mid}。")
    ttl = _num(found.get("ttl_days"), 0)
    found["review_by_confirmed"] = now_ts()
    if ttl > 0:
        found["review_by"] = int(now_ts() + ttl * DAY)
    # 落盘成败必须可见：_patch_memory_fields 返回 False = 定向补丁没写成功
    # （锁内按 id 复读时目标已不在任何层，或磁盘瞬时读不到）。旧实现忽略返回值，
    # 于是返回"成功形状"的 dict，调用方会打印"已确认复核"而盘上仍是到期态。
    # 抛 LookupError 而非返回 {"ok": False}：cli.py review-confirm 现有
    # `except (LookupError, PermissionError)` 能接住并以退出码 1 报错，
    # 不把失败伪装成成功；真正的写盘异常（PermissionError/OSError）继续原样上抛。
    if not core._patch_memory_fields(found):
        raise LookupError(
            f"复核确认未落盘：目标记忆 {mid} 在写入时已找不到"
            "（可能已被删除/归档，或磁盘暂时读不到，请稍后重试）。")
    log_event("memory", f"事实复核确认：{mid}")
    return found


_HAY_CACHE = {}

def _hay(m: dict) -> str:
    """廉价的"可检索全文"拼接（小写）：text + tags + entities。
    LS2-023（v5.80）：增加基于记忆 ID 的短效缓存，避免同轮召回重复拼接。"""
    if not isinstance(m, dict):
        return ""
    mid = m.get("id")
    if mid and mid in _HAY_CACHE and len(_HAY_CACHE) < 2048:
        return _HAY_CACHE[mid]
    parts = [str(m.get("text") or "")]
    for k in ("tags", "entities"):
        parts.append(" ".join(str(x) for x in (m.get(k) or [])))
    res = "\n".join(parts).lower()
    if mid and len(_HAY_CACHE) < 2048:
        _HAY_CACHE[mid] = res
    return res


def _is_archivable(m: dict, now: int) -> bool:
    """单条判断：是否该被雪藏进归档层。archive_candidates / dream 共用同一套条件，避免漂移。"""
    if not m.get("id"):
        return False               # 畸形记录（缺 id）不能进候选集——后续的 dict 推导都会 KeyError
    if m.get("layer") not in ("hippo", "cortex"):
        return False
    if m.get("pinned") or m.get("verbatim") or m.get("kind") == "identity":
        return False
    if m.get("review") == "pending":
        return False
    imp = _num(m.get("importance"), 0.5)
    age = now - _num(m.get("created"), now)
    R = retention(m, now)
    idle = now - _num(m.get("last_access"), _num(m.get("created"), now))
    if imp > ARCHIVE_MAX_IMPORTANCE or R >= ARCHIVE_RETENTION:
        return False
    if age < ARCHIVE_MIN_AGE_DAYS * DAY:
        return False
    if int(m.get("access_count", 0) or 0) > 0 and idle < ARCHIVE_IDLE_DAYS * DAY:
        return False
    return True


def archive_candidates(records: list, now: int | None = None) -> list:
    """选出符合"沉眠"条件的记忆：保留度极低 + 低重要 + 满月 + 长期没被想起。

    不碰 pinned / 封存原文 / 身份记忆 / 待审核项。返回记录本身（调用方决定是否落盘）。
    """
    now = now or now_ts()
    return [m for m in records if _is_archivable(m, now)]


def _append_archive(new_rows: list) -> None:
    """把记录并入 archive.jsonl，按 id 去重。
    先写 archive、后从热层删除（顺序上防丢）；若上一次在两步之间被打断，
    记录会同时留在热层和 archive，重跑时这里按 id 去重，不会越堆越多。"""
    if not new_rows:
        return
    # archive.jsonl 的读-改-写自身加锁：调用方（archive_run/dream）只持热层锁，
    # 没有互斥保护 archive；restore 那边是两把锁都持，不加这把会互相踩丢行。
    with _locked(HOME / "archive.jsonl"):
        existing = load_archive()
        have = {m.get("id") for m in existing if m.get("id")}
        # LS2-096（v5.89）：归档写入前单条校验防污染——
        # 每条必须可 JSON 序列化且含 id，坏行隔离到 archive.corrupt.jsonl 不进主库。
        _bad_rows = []
        _clean_add = []
        for m in new_rows:
            try:
                json.dumps(m, ensure_ascii=False)
                if not m.get("id"):
                    raise ValueError("缺 id")
                _clean_add.append(m)
            except Exception:
                _bad_rows.append(m)
        if _bad_rows:
            try:
                _corrupt = HOME / "archive.corrupt.jsonl"
                with _corrupt.open("a", encoding="utf-8") as _f:
                    for _b in _bad_rows:
                        _f.write(json.dumps({"_corrupt_row": _b,
                                             "_corrupt_at": now_ts()},
                                            ensure_ascii=False, default=str) + "\n")
                log_event("archive", f"归档入队时隔离 {len(_bad_rows)} 条坏行到 archive.corrupt.jsonl",
                          level="warn")
            except OSError:
                pass
        add = _clean_add
        if add:
            # LS2-012（v5.79）：冷归档增加规范首行元数据与版本标识
            header = {"_schema": "archive_header", "version": "1.0", "format": "lingshu-archive"}
            final_rows = [header] + existing + add
            write_jsonl(HOME / "archive.jsonl", final_rows)


DUST_ARCHIVE_KEEP_DEFAULT = 200



def dust_archive(keep: int | None = None, dry_run: bool = False) -> dict:
    """淡忘区超量自动归档（用户要求：做梦时把淡忘区自动归档）。

    为什么要单独一条：`_is_archivable` 只认 hippo/cortex，**淡忘区永远不会被常规归档
    选中**，于是 dust 只增不减（实测 283 条，长期超过活跃层总和，doctor 天天 WARN）。

    策略保守、可逆：
      · 只把**超出 keep 的最旧那部分**移进 archive 层（原文保真，`archive restore` 可回热）；
      · 不碰 pinned / verbatim / identity / 待审（pending）；
      · keep 默认取 config `dust_archive_keep`，缺省 200。
    """
    if READONLY and not dry_run:
        raise PermissionError("记忆库当前只读，无法归档。")
    if keep is None:
        try:
            _cfg = load_config() or {}
            keep = int(_num(_cfg.get("dust_archive_keep"), DUST_ARCHIVE_KEEP_DEFAULT))
        except Exception:
            keep = DUST_ARCHIVE_KEEP_DEFAULT
    keep = max(0, int(keep))

    now = now_ts()
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        dust = [m for m in records if m.get("layer") == "dust"]
        empty = {"count": 0, "kept": len(dust), "keep": keep,
                 "dry_run": dry_run, "archived": []}
        if len(dust) <= keep:
            return empty
        pool = [m for m in dust
                if m.get("id") and not m.get("pinned")
                and m.get("kind") != "identity" and m.get("review") != "pending"
                and (not m.get("verbatim") or (now - _num(m.get("created"), now)) >= 7 * DAY)]
        excess = len(dust) - keep
        if not pool or excess <= 0:
            return empty
        # 最旧、最不重要的先走（重要度相同按创建时间由远及近）
        pool.sort(key=lambda m: (_num(m.get("importance"), 0.5),
                                 _num(m.get("created"), 0)))
        cand = pool[:min(excess, len(pool))]
        arch = [{"id": m["id"],
                 "gist": m.get("gist") or heuristic_gist(m.get("text", ""))}
                for m in cand]
        if not dry_run:
            for m in cand:
                m["layer"] = ARCHIVE_LAYER
                m["archived_at"] = now
                m["archived_reason"] = "dust_auto_over_keep"
            keep_ids = {m["id"] for m in cand}
            _append_archive(cand)          # 先写归档层，再从热层摘（顺序上防丢）
            save_all([m for m in records if m.get("id") not in keep_ids])
            try:
                audit_log("dream", "dust_archive", f"{len(cand)}条",
                          f"淡忘区超量自动归档（keep={keep}）")
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        return {"count": len(arch), "kept": len(dust) - len(cand), "keep": keep,
                "dry_run": dry_run, "archived": arch}


def archive_run(dry_run: bool = False) -> dict:
    """手动触发归档：把沉眠记忆雪藏进 archive 层（原文保真，永不删）。

    读-改-写整体放在写锁里（统一锚点 hippocampus.jsonl），与 remember/dream 互斥。
    """
    if READONLY and not dry_run:
        raise PermissionError("记忆库当前只读，无法归档。")
    now = now_ts()
    if dry_run:
        # 预览不写盘，也不抢写锁（只读环境下锁文件也可能建不了）
        cand = archive_candidates(load_all(), now)
        return {"count": len(cand),
                "archived": [{"id": m["id"], "gist": m.get("gist") or heuristic_gist(m.get("text", ""))}
                             for m in cand],
                "dry_run": True}
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        cand = archive_candidates(records, now)
        arch = [{"id": m["id"], "gist": m.get("gist") or heuristic_gist(m.get("text", ""))}
                for m in cand]
        if not dry_run and cand:
            for m in cand:
                m["layer"] = ARCHIVE_LAYER
                m["archived_at"] = now
            keep_ids = {m["id"] for m in cand}
            # 归档层文件单独维护：只在本次真的新增了归档时才重写，绝不整库覆写清空
            _append_archive(cand)
            save_all([m for m in records if m.get("id") not in keep_ids])
            audit_log("dream", "archive_run", f"{len(cand)}条", "冷归档生效")
    return {"count": len(arch), "archived": arch, "dry_run": dry_run}


def save_all(records: list) -> None:
    # 底层保险（safety_net）：写前做 O(1) 硬链接快照，写后校验，失败自动回滚。
    # 为什么值得：这是全项目最高危的写入口（17 个公开函数最终都落到这里），
    # 一旦传进来的 records 混层/丢记录，对应层就被整层覆盖。
    # fail-open：快照失败不阻断主写入（宁可少一层保险，也不能让 remember 挂掉）。
    _snap = None
    _sn = None
    try:
        import safety_net as _sn_mod
        _sn = _sn_mod
        if not READONLY:
            _snap = _sn.snapshot("save_all",
                                 ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl"))
    except Exception:
        _snap = None
    groups = {"hippo": [], "cortex": [], "dust": []}
    for r in records:
        layer = r.get("layer", "hippo")
        # 未知层名（损坏的手改数据）归入海马回，绝不静默丢弃
        # archive 记录走专用通道（load_archive 维护），不带进整库覆写，避免把归档文件清空
        if layer != ARCHIVE_LAYER:
            groups[layer if layer in groups else "hippo"].append(r)
    # v3.90（P9 #59）：**按文件各自封链**，与 core.write_jsonl 的粒度一致。
    # 原来在整库合并列表上封一条链（dust 首条的 p_h 指向 hippocampus 末条），
    # 而 write_jsonl 是每文件 prev 从空开始——两条写路径语义不同，verify 必然
    # 误报断裂。统一成"每文件一条链"后，校验与封链对齐，且跨层移动（forget）
    # 不会再把链弄断。
    if not READONLY:
        for rows in groups.values():
            _seal_chain(rows)  # v3.02 #25：写盘前封哈希链（只读降级不写任何字段）
    # 三文件尽量同步落盘：先把三个临时文件都写好，再依次 replace。
    # 把"存了一半"的窗口压到最小——只有进程恰好在两次 replace 之间挂掉才可能不一致，
    # 而不是像原来那样每写一个文件就有一个完整窗口。
    targets = [("hippocampus.jsonl", groups["hippo"]),
               ("cortex.jsonl", groups["cortex"]),
               ("dust.jsonl", groups["dust"])]
    # ★ 三层锁必须**一起持**（审计 core.py:2044）：`_patch_memory_fields` 是按
    #   「该层文件」加锁的（改 cortex 记录就持 cortex.jsonl.lock），而 save_all 写的是
    #   三层全量——如果这里只持 hippocampus 锁，它随时能穿过 patch 正在进行的 cortex
    #   写回，两边各自 read-modify-write，后写者把对方的 `review_by_confirmed` 等字段
    #   抹掉。同一文件存在两套互斥口径，等于没有互斥。
    #   `_locked` 可重入（同线程已持锁直接 yield），所以调用方已经 `with _locked(...)`
    #   时也不会死锁；固定 hippocampus→cortex→dust 的顺序避免跨线程循环等待。
    with _locked(HOME / "hippocampus.jsonl"), \
            _locked(HOME / "cortex.jsonl"), \
            _locked(HOME / "dust.jsonl"):
        staged = []
        try:
            for fname, rows in targets:
                p = HOME / fname
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = _tmp_path(p)
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    for r in rows:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
                staged.append((tmp, p))
        except Exception:
            for tmp, _ in staged:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            raise
        # LS-009（v5.59）：为 save_all 增加多文件替换失败原子回滚！
        replaced_backups = []  # [(target_path, backup_path)]
        try:
            for tmp, p in staged:
                bak_old = None
                if p.exists():
                    bak_old = p.with_name(p.name + f".rollback-{os.getpid()}-{int(now_ts() * 1000) % 1000000}")
                    try:
                        shutil.copy2(p, bak_old)
                    except Exception:
                        bak_old = None
                _replace_retry(tmp, p)
                if bak_old:
                    replaced_backups.append((p, bak_old))
        except BaseException as replace_err:
            for target_p, bak_p in reversed(replaced_backups):
                try:
                    _replace_retry(bak_p, target_p)
                except Exception as _e:
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
            for tmp, _ in staged:
                try:
                    if tmp.exists():
                        os.unlink(tmp)
                except OSError:
                    pass
            raise replace_err
        finally:
            for _, bak_p in replaced_backups:
                try:
                    if bak_p.exists():
                        os.unlink(bak_p)
                except OSError:
                    pass

        # 写后校验：JSON 可解析 + 末行完整 + 层级自洽。不通过就回滚并抛错
        # （回滚成功时数据是"旧的一致状态"，比留着一份写坏的新数据安全）。
        global _GLOBAL_MEM_WRITE_VER
        _GLOBAL_MEM_WRITE_VER += 1
        # LS2-004（v5.92）：落盘维护全局 avgdl（BM25 长度归一基准更稳定）
        try:
            _meta_p = HOME / "_meta.json"
            _meta = _slurp_json(_meta_p, {}) or {}
            _all_lens = [len(terms(str(r.get("text") or ""))) for r in records[:500]]
            _all_lens = [x for x in _all_lens if x]
            if _all_lens:
                _meta["global_avgdl"] = round(sum(_all_lens) / len(_all_lens), 1)
                _meta.setdefault("schema_version", 1)
                _meta["updated"] = now_ts()
                atomic_json(_meta_p, _meta)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        if _snap and _sn is not None:
            try:
                _v = _sn.verify(("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl"))
                if not _v.get("ok"):
                    _sn.restore(_snap)
                    raise RuntimeError(
                        "save_all 写后校验失败，已从快照自动回滚："
                        + "；".join((_v.get("issues") or [])[:3]))
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    log_event("safety", f"写后校验本身出错（已跳过，数据未动）：{exc}",
                              level="warn")
                except Exception as _e:
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass


# ---------------------------------------------------------------- 记忆记录

def boost(memory_id: str) -> dict:
    """遗忘纠正：recall 命中后判定某条淡忘记忆仍重要时，一键拉回——
    last_access 重置为现在（R 回 1、衰减计时归零），稳定度提升一档（×1.5，上限 90 天）。

    走 _strengthen_write 定向补丁（只 patch stability/last_access，带写锁），
    不整文件重写；不动层归属——在 dust 层要整条复活的走 revive()。
    archive 层记忆不参与强化（core 约定只读展示），需先 archive restore 回热。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法执行遗忘纠正。")
    ensure_home()
    mid = str(memory_id or "").strip()
    found = None
    for m in load_all():
        if str(m.get("id") or "") == mid:
            found = dict(m)
            break
    if not found:
        raise LookupError(f"没找到记忆 {mid}（活跃层与淡忘区都搜过了）。")
    old_s = _num(found.get("stability"), DEFAULT_STABILITY)
    found["last_access"] = now_ts()
    found["stability"] = min(old_s * 1.5, 90 * DAY)
    found["boosted_at"] = now_ts()
    _strengthen_write([found])
    audit_log("user", "boost", mid, f"stability {old_s:.0f}s→{found['stability']:.0f}s")
    log_event("memory", f"遗忘纠正 {mid}：last_access→now，stability {old_s:.0f}s→{found['stability']:.0f}s")
    return {"ok": True, "id": mid, "layer": found.get("layer"),
            "stability": found["stability"], "old_stability": old_s}


# ---------------------------------------------------------------- 情绪驱动的记忆权重（P2-3）
# 「记仇」效应：让用户委屈/生气的事更重、更容易被想起。这不是玄学——
# 情绪记忆的巩固强度本来就高于中性记忆（amygdala 调制，McGaugh 2004）。
EMO_TOUCH_FIELD = "_touched_by_emotion"     # 历次情绪**强度**（供 recall 加成）
EMO_TOTAL_FIELD = "_emo_touch_total"        # 累计**已加到 importance 的增量**（配额）
EMO_TOUCH_STEP = 0.06                       # 每次负面情绪给 importance 的增量
EMO_TOUCH_MAX = 0.30                        # 累计增量上限（防一条被反复顶到 1.0）
EMO_TOUCH_NEG_MAX_VALENCE = -0.3            # 只对 valence < 这个值（够负面）生效
EMO_TOUCH_MIN_INTENSITY = 0.1               # 且强度不低于这个（太弱的不管）
EMO_RECALL_BOOST = 0.3                      # recall 时的加成系数


def touch_by_emotion(memory_id: str, valence: float, intensity: float) -> dict:
    """一条记忆被"有分量的负面情绪"牵动时，提升它的 importance（P2-3）。

    返回 {"ok", "changed", "importance", "delta"}。非负面 / 太弱 / 找不到一律不动，
    返回 changed=False 且给 reason——**不静默瞎改**。
    持锁 + 锁内重读：这是整库覆写路径，锁外做会吞掉并发写入。
    """
    try:
        v = float(valence)
        i = float(intensity)
    except (TypeError, ValueError):
        return {"ok": False, "changed": False, "reason": "valence/intensity 不是数字"}
    if v > EMO_TOUCH_NEG_MAX_VALENCE:
        return {"ok": True, "changed": False, "reason": "不够负面（valence 高于阈值）"}
    if i < EMO_TOUCH_MIN_INTENSITY:
        return {"ok": True, "changed": False, "reason": "情绪太弱（intensity 低于阈值）"}
    if READONLY:
        return {"ok": False, "changed": False, "reason": "记忆库只读"}
    # 调用方可能传完整记录字典（capture() 的 saved 就是记录列表）——宽松取 id，
    # 别把一个 dict 的 repr 当 id 去查（实测踩过）。
    if isinstance(memory_id, dict):
        memory_id = memory_id.get("id")
    mid = str(memory_id or "").strip()
    if not mid:
        return {"ok": False, "changed": False, "reason": "没有 memory_id"}
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        found = next((m for m in records if str(m.get("id") or "") == mid), None)
        if found is None:
            return {"ok": False, "changed": False, "reason": f"找不到记忆 {mid}"}
        marks = list(found.get(EMO_TOUCH_FIELD) or [])
        # 配额看"已加了多少 importance"，**不是**看情绪强度——
        # 两者量纲不同（0.06 vs 0.9），混用会让第一次就判超限（实测踩过）。
        used = _num(found.get(EMO_TOTAL_FIELD), 0.0)
        room = max(0.0, EMO_TOUCH_MAX - used)
        delta = min(EMO_TOUCH_STEP, room)
        if delta <= 0:
            return {"ok": True, "changed": False,
                    "reason": "情绪权重已到上限", "importance": _num(found.get("importance"), 0.5)}
        old = _num(found.get("importance"), 0.5)
        found["importance"] = round(max(0.0, min(1.0, old + delta)), 3)
        # 记下本次影响（限长，避免字段无界增长）
        marks.append(round(abs(v) * max(0.0, min(1.0, i)), 3))
        found[EMO_TOUCH_FIELD] = marks[-20:]
        found[EMO_TOTAL_FIELD] = round(used + delta, 3)
        save_all(records)
    try:
        log_event("emotion", f"情绪加权 {mid}：importance {old:.2f} → "
                             f"{found['importance']:.2f}（valence {v:.2f}）")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "changed": True, "importance": found["importance"],
            "delta": round(delta, 3),
            "total": found.get(EMO_TOTAL_FIELD, round(delta, 3))}


def _emo_boost_of(m: dict) -> float:
    """recall 用的情绪加成系数：按 `_touched_by_emotion` 均值算。

    没有该字段返回 0（老记忆完全不受影响）。
    """
    marks = m.get(EMO_TOUCH_FIELD)
    if not isinstance(marks, list) or not marks:
        return 0.0
    vals = [_num(x, 0) for x in marks]
    vals = [v for v in vals if v > 0]
    if not vals:
        return 0.0
    avg = sum(vals) / len(vals)
    return max(0.0, min(1.0, avg)) * EMO_RECALL_BOOST


def set_frozen(memory_id: str, frozen: bool = True) -> dict:
    """#28 冻结 / 解冻单条记忆。

    冻结 = 保留但不主动出现：召回、启动注入、做梦合并/淡忘都跳过它，
    但 show / 面板仍可查看，解冻后立即恢复参与。用于"这条别再用，但也别删"。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法冻结/解冻。")
    ensure_home()
    mid = str(memory_id or "").strip()
    # 必须持锁：load_all → 改 → save_all 是**整库覆写**，锁外做会把并发写入
    # （另一进程/线程的 remember、面板请求、cron）新增的记录整片覆盖丢失。
    # 与 forget / bulk_memory_action / set_memory_review 同口径。
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        found = next((m for m in records if str(m.get("id") or "") == mid), None)
        if not found:
            raise LookupError(f"没找到记忆 {mid}（活跃层与淡忘区都搜过了）。")
        if bool(found.get("frozen")) == bool(frozen):
            return {"ok": True, "id": mid, "frozen": bool(frozen), "changed": False}
        found["frozen"] = bool(frozen)
        if frozen:
            found["frozen_at"] = now_ts()
        else:
            found.pop("frozen_at", None)
        save_all(records)
    audit_log("user", "freeze" if frozen else "unfreeze", mid, "冻结，不参与召回/注入" if frozen else "解冻")
    log_event("memory", f"{'冻结' if frozen else '解冻'}了 {mid}")
    return {"ok": True, "id": mid, "frozen": bool(frozen), "changed": True}


def heuristic_gist(text: str, limit: int = 60) -> str:
    body = re.sub(r"^【[^】]*】\s*", "", (text or "").strip())
    first = re.split(r"[。！？\n；;]", body)[0].strip()
    if not first:
        return body[:limit]
    # LS2-056（v5.88）：中英文混排截断边界保护——截断点落在完整英文单词中途时
    # 回退到最后一个词边界，避免 "deploy" 被截成 "depl…"破坏语义。
    if len(first) > limit:
        cut = first[:limit]
        m = list(re.finditer(r"[A-Za-z0-9_]+", cut))
        if m and m[-1].end() == limit and not first[limit:limit + 1].isalnum() is True:
            # 截断点正好在英文词内：看原串该位置是否还是字母数字
            nxt = first[limit:limit + 1]
            if nxt and (nxt.isalnum() or nxt == "_"):
                # 回退到该词起点
                cut = cut[:m[-1].start()]
        return cut.rstrip() + "…"
    return first


def _new_id(text: str, ts: int) -> str:
    h = hashlib.sha1(f"{text}{ts}{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:10]
    return f"m_{ts}_{h}"


def make_record(text: str, kind: str = "fact", importance: float | None = None,
                tags=None, entities=None, source: str = "ai",
                layer: str = "hippo", links=None,
                channel: str | None = None, group_id: str | None = None,
                user: str | None = None,
                project: str | None = None, session: str | None = None,
                agent_id: str | None = None, refs: list | None = None) -> dict:
    ts = now_ts()
    text = text.strip()
    # 捕获时脱敏：凭据不该进记忆库（备份默认不加密，一旦落盘就一起被拷走）。
    # 复用 `core.redact()`——它 v3.02 起就有、docstring 也写明"用于记忆写入"，
    # 只是**这里一直没调用**。不另写一份，避免两套规则漂移
    # （实测过：我另写的 `_REDACT_PATTERNS` 被 brain 的命名空间合并覆盖成了死代码）。
    _raw_len = len(text)
    _clean = redact(text)
    if _clean != text:
        text = _clean
        try:
            log_event("memory", f"记忆文本已脱敏（原长 {_raw_len} → {len(text)}）",
                      level="warn")
        except Exception:  # noqa: BLE001
            pass
    tags = _dedupe([t.strip().lstrip("#") for t in (tags or []) if t.strip()])
    entities = _dedupe([e.strip() for e in (entities or []) if e.strip()])
    for tag in re.findall(r"#([\w\u4e00-\u9fff]{1,16})", text):
        if tag not in tags:
            tags.append(tag)
    # importance 可能是模型产出的字符串（如 "0.8"）或 NaN——统一走 _num 强转，坏值回落启发式
    imp = heuristic_importance(text, kind) if importance is None else _num(importance, heuristic_importance(text, kind))
    if imp > 1.0:  # 允许 0-10 分制
        imp = imp / 10.0
    rec = {
        "id": _new_id(text, ts),
        "created": ts,
        "last_access": ts,
        "kind": kind if kind in KINDS else "fact",
        "text": text,
        # P1-1 索引法：一句"能看懂"的索引（首句/首分句，≤26 字）。
        # 注入时只送它 + id，正文留给 recall 取——水位紧张时省最多。
        "index": _make_index(text),
        "gist": heuristic_gist(text),
        "detail": 1.0,
        "importance": round(max(0.0, min(1.0, imp)), 3),
        "layer": layer,
        "tags": tags,
        "entities": entities,
        "links": links or [],
        "access_count": 0,
        "stability": DEFAULT_STABILITY,
        "source": source,
        "consolidated": False,
        "pinned": False,
    }
    # #50 寄生钩子：写 mistake/insight 时预埋"未来触发器"（词法近似）。
    # 只在这类记忆上有意义——它们最容易"换个说法又踩一次"。
    # 默认关（config delivery_hooks），避免给整个库凭空加字段。
    try:
        if (load_config() or {}).get("delivery_hooks") and str(kind) in ("mistake", "insight"):
            import delivery as _dlv_w
            _hk = _dlv_w.attach_hooks(text, str(kind))
            if _hk:
                rec["hooks"] = _hk
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # P5 #20 方案 A（v3.80）：用户亲口说的（source="user"）本就是事实——直接标
    # review=confirmed，让 auto_archive 能把它们沉淀进知识库。AI 产出（默认
    # "ai"/dream/work-flush 等）一律不标，继续走 pending/审核闸防幻觉固化。
    # 标在 make_record 这一层，remember() 与 capture() 两条写入路径都覆盖；
    # 面板/astrbot 等已经显式传 source="user" 的调用方自动受益，无需各自改。
    if str(source).strip().lower() == "user":
        rec["review"] = "confirmed"
        rec["review_at"] = now_ts()
        rec["review_source"] = "user-statement"
    # 通道三元组（可选）：来自聊天平台的记忆带上来源，用于群间隔离与跨群用户画像。
    # 缺省不写入字段 = 传统全局记忆，完全向后兼容（旧数据没有这些字段也照常召回）。
    if channel:
        rec["channel"] = str(channel)
    if group_id:
        rec["group_id"] = str(group_id)
    if user:
        rec["user"] = str(user)
    # agent 维度（阿里云 Memory 最佳实践）：多 agent 共用同一记忆库时隔离。
    # 缺省不写字段 = 全局记忆，任何 agent 都能召回（向后兼容）。
    if agent_id:
        rec["agent_id"] = str(agent_id)
    # —— 来源归属（origin，强制带）：项目/会话 id 让每条记忆都能回答「从哪来的」。
    # 冲突检测按同源比较（跨项目不误报），做梦/审计按 source 溯源。
    # 缺省回落到 "default"：老数据没有这两个字段照常工作，新写入一律补全。
    rec["project"] = str(project).strip()[:64] if project and str(project).strip() else "default"

    # LS3-155（v6.23.1）：跨项目显式引用。refs 是别的记忆 id 列表，
    # 存成 cross_refs 便于召回时双向解引用（不同于 links：links 是同项目联想，
    # cross_refs 表达"这条结论依赖那条别的项目的记忆"）。
    if refs:
        _ref_list = []
        for _r in refs:
            _rid = str(_r or "").strip()
            if _rid and _rid not in _ref_list:
                _ref_list.append(_rid)
        if _ref_list:
            rec["cross_refs"] = _ref_list[:20]
    rec["session"] = str(session).strip()[:64] if session and str(session).strip() else "default"
    return rec


def _dedupe(items: list) -> list:
    seen, out = set(), []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


# ---------------------------------------------------------------- 写入 / 检索

def _water_level(used_pct: float | None = None) -> dict:
    """水位结构化信息（唯一数据源）：status --json / startup 提醒块 / 面板 / cron 都读这里。

    used_pct 缺省时用"本会话已落盘记忆条数估算"，没有实时上下文可测，
    以最近一次 check-context --used 记下的水位（config.last_session_pct）为参考。
    """
    cfg = load_config()
    now = now_ts()
    # memory 各层条数（只数不取：逐层流式统计，别为水位把全库载进内存）
    counts = {}
    for layer, fname in (("hippocampus", "hippocampus.jsonl"), ("cortex", "cortex.jsonl"),
                         ("dust", "dust.jsonl"), ("archive", "archive.jsonl")):
        fp = HOME / fname
        try:
            counts[layer] = sum(1 for ln in fp.open(encoding="utf-8-sig", errors="replace") if ln.strip())
        except OSError:
            counts[layer] = 0
    # 距上次做梦 / 上次交接
    try:
        from dream import load_dream_state
        last_dream = _num(load_dream_state().get("last_dream"), 0)
    except Exception:
        last_dream = 0
    _h = 0
    try:
        from dream import latest_handoff as _lh
        h = _lh()
        if h:
            _h = _num(h.get("at") or h.get("ts") or h.get("created"), 0) or _num(h.get("meta", {}).get("ts"), 0)
    except Exception:
        _h = 0
    if not _h:
        try:  # 交接 json 没带时间字段时退回文件 mtime（handoffs 目录按文件名排序取最近）
            hf = HOME / "handoffs"
            files = sorted(hf.glob("handoff_*.json")) if hf.exists() else []
            if files:
                _h = int(files[-1].stat().st_mtime)
        except Exception:
            _h = 0
    hours_since_dream = (now - last_dream) / 3600 if last_dream else None
    hours_since_handoff = (now - _h) / 3600 if _h else None
    # 第几次醒来：startup 标记累计（config.wake_count，cmd_startup 自增）
    wake_count = int(_cfg_num(cfg, "wake_count", 0, int))
    last_session_pct = cfg.get("last_session_pct")   # 最近一次 check-context --used 记下的水位
    last_pct_at = _cfg_num(cfg, "last_session_pct_at", 0)   # 那次记录的时间戳（v3.23）

    used_given = used_pct is not None
    # v3.86：优先用 DSH tokenMeter 的准实时快照（每轮请求前采集），其次是显式
    # --used，最后才是 config 里的历史手工值。只有显式或 token-meter 算"非 stale"。
    _tp = None if used_given else token_context_pressure()
    if used_given:
        pct = float(used_pct)
        source = "explicit"
    elif _tp:
        pct = _tp["pct"]
        source = "token-meter"
    elif last_session_pct is not None:
        pct = float(_cfg_num(cfg, "last_session_pct", 0))
        source = "config"      # 历史残留值，不是实时测量
    else:
        pct = 0.0
        source = "default"
    # v3.23：非实时输入一律标 stale —— 旧版把几天前的 last_session_pct 当"当前水位"返回，
    # 比没有更危险（看到 60% 会以为刚刚测过）。token-meter 是准实时，不算 stale。
    stale = not used_given and not _tp
    age_hours = round((now - _tp["ts"]) / 3600, 1) if _tp else (
        round((now - last_pct_at) / 3600, 1) if (stale and last_pct_at) else None)
    if pct > 1.0:
        pct = pct / 100.0   # 兼容 0-100 口径：--used 65 与 0.65 等价
    review = _cfg_num(cfg, "review_threshold", 0.60)
    dream_th = _cfg_num(cfg, "dream_threshold", 0.75)
    escape = _cfg_num(cfg, "escape_threshold", 0.90)
    if pct >= escape:
        action = "capture：上下文快满，先原样封存（capture \"<内容>\" --kind episode）"
        level = "escape"
    elif pct >= dream_th:
        action = "dream --auto：该做梦压缩了（重放→合并→沉淀）"
        level = "dream"
    elif pct >= review:
        action = "check-context：进入清点区，先补记本轮漏掉的"
        level = "review"
    else:
        action = ""
        level = "ok"
    # v3.23：非实时输入（stale）不给"建议"，也不返回非零退出码——
    # 拿几天前的数字催 AI 去做梦/封存是误导。
    exit_code = 0 if level == "ok" else (1 if level == "review" else (2 if level == "dream" else 3))
    if stale:
        level, action, exit_code = "stale", "", 0
    return {
        "pct": round(pct, 2),
        "level": level,
        "exit_code": exit_code,
        "action": action,
        "thresholds": {"review": review, "dream": dream_th, "escape": escape},
        "counts": counts,
        "hours_since_dream": round(hours_since_dream, 1) if hours_since_dream is not None else None,
        "hours_since_handoff": round(hours_since_handoff, 1) if hours_since_handoff is not None else None,
        "wake_count": wake_count,
        "last_session_pct": last_session_pct,
        "source": source,
        "stale": stale,
        "last_session_pct_age_hours": age_hours,
    }


def _remember_side_effects(rec: dict, how: str) -> None:
    """remember 的边缘写入（note 门槛 + knowledge 审核闸）——fail-open，
    任何失败只记日志、绝不阻塞主写入（记忆本体已经在库里了）。

    1. note 门槛：importance >= 0.7（10 分制 ≥7）或 kind ∈ {insight, mistake, fact}
       才追加一条 notes.jsonl（kind=growth，带 memory_id 反向引用）；
       普通闲聊级记忆不进成长笔记，避免 notes 被流水账灌满。
    2. knowledge 审核闸：kind ∈ {insight, mistake} 自动写 knowledge.jsonl
       一律 status="pending" + source_ids=[memory_id]——AI 自己悟出的"道理"
       可能是幻觉，等做梦合并或人工确认后才生效（去重逻辑在 growth.add_knowledge）。
    """
    try:
        kind = str(rec.get("kind", ""))
        imp = _num(rec.get("importance"), 0.0)
        mid = str(rec.get("id", ""))
        text = str(rec.get("text", ""))
        if how in ("created", "superseded", "conflict") and (imp >= 0.7 or kind in ("insight", "mistake", "fact")):
            import growth
            growth.write_note("growth", "记忆随记 · " + str(rec.get("gist") or text[:18]),
                              text, tags=rec.get("tags") or [], memory_ids=[mid])
    except Exception as e:
        log_event("note-gate", f"随记笔记追加失败（不影响记忆）：{e}", level="warn", file="notes.jsonl")
    try:
        kind = str(rec.get("kind", ""))
        if kind in ("insight", "mistake"):
            import growth
            growth.add_knowledge(str(rec.get("gist") or rec.get("text", ""))[:24],
                                 str(rec.get("text", "")),
                                 topic=str((rec.get("tags") or ["未分类"])[0]) if rec.get("tags") else "",
                                 tags=rec.get("tags") or [], entities=rec.get("entities") or [],
                                 source_ids=[rec["id"]], source="ai", review="pending")
    except Exception as e:
        log_event("knowledge-gate", f"知识自动写入失败（不影响记忆）：{e}", level="warn", file="knowledge.jsonl")


def _wait_embeds(timeout: float = 3.0) -> None:
    """等在飞的 embedding 线程收尾（CLI 进程退出前调用）。

    daemon 线程若在持 hippocampus 写锁时被进程退出硬杀，锁文件会残留，
    下一个进程要等 STALE_LOCK_SECONDS 才能接管。写完记忆后稍等一下，
    让异步嵌入把回写做完再退出，代价最多几秒。
    """
    try:
        deadline = time.time() + timeout
        while _EMBED_INFLIGHT and time.time() < deadline:
            time.sleep(0.05)
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass


def remember(text: str, kind: str = "fact", importance: float | None = None,
             tags=None, entities=None, source: str = "ai", layer: str = "hippo",
             emotion: str | None = None,
             channel: str | None = None, group_id: str | None = None,
             user: str | None = None,
             project: str | None = None, session: str | None = None,
             agent_id: str | None = None,
             ttl_days: float | None = None, review_at: int | None = None,
             correction: bool = False,
             fras: dict | None = None,
             source_file: str | None = None,
             avoid: bool = False,
             refs: list | None = None) -> tuple:
    # LS-008（v5.61）：公共 remember 入口必须在只读模式下立即拒绝写盘！
    # 覆盖 --ro、环境只读降级与 readonly_scope()。
    if READONLY:
        raise PermissionError("记忆库当前只读，无法写入新记忆。")
    ensure_home()
    text = (text or "").strip()
    if not text:
        raise ValueError("记忆内容为空")
    text = redact(text)  # v3.02 #1：记忆写入统一脱敏，密钥不进 hippocampus/cortex
    # LS2-152（v5.93）：乱码拦截——PowerShell/stderr 的 GBK 输出被 UTF-8 解码后
    # 是不可读的置换字符，落库后既污染召回又随做梦合并扩散（实测 2 条全程乱码）。
    # 整段过半乱码直接拒收；中等比例先清洗折叠再入库。
    if _is_mojibake_noise(text):
        raise ValueError("记忆内容基本全是乱码（GBK/UTF-8 解码错位），已拒收："
                         "请检查写入方的控制台编码（PYTHONIOENCODING=utf-8）。")
    text = sanitize_mojibake(text)
    # LS7-001（v6.15.1）：重复退化拦截——模型 looping 时会把同一短语刷几百次
    # （实测 `<当代码>`×200），这类文本无信息量还占注入预算。整段退化直接拒收；
    # 局部退化先折叠再入库（保住前后的有效内容）。
    # LS7：多信号检测（n-gram + 压缩比 + 窗口重复 + 行重复），比单信号准得多。
    # 先尝试折叠：局部退化（正文里夹一段循环）能救回来；折完仍然退化才拒收。
    _sig = loop_signature(text)
    if _sig["is_loop"]:
        _folded = _compact_degenerate(text)
        if loop_signature(_folded)["is_loop"] or not _has_residual_value(text, _folded):
            raise ValueError(
                f"记忆内容疑似模型重复退化（{_sig['reason']}），已拒收："
                "请在生成侧加 repetition penalty 或分段重试。")
        text = _folded
    # 单条记忆原文上限（config.remember_max_chars，默认 1200）：超长截断保主干，
    # 只影响写入上限，不改变近重复合并等逻辑。
    _rmax = _cfg_num(load_config(), "remember_max_chars", 1200, int)
    if _rmax > 0 and len(text) > _rmax:
        text = text[:_rmax].rstrip() + "…"
    if emotion and emotion not in EMOTIONS:
        raise ValueError(f"没有这种情绪：{emotion}"
                         f"（可用：开心/生气/难过/焦虑/感动…共 {len(EMOTIONS)} 种，"
                         "`brain.py emotion list` 查看全部）")
    records = None  # 锁内读取：见下方 _locked 作用域
    new_terms = terms(text)

    # 情绪增强编码（杏仁核标记）：情绪激动时经历的事记得更牢。
    # 显式给了 emotion 就用它；没给时，若此刻正好情绪激动（唤醒≥0.65），
    # 自动把当时最重的情绪标在这条记忆上——"发生在情绪上头那一刻的事"。
    emo_name, emo_arousal, boost = "", 0.0, 0.0
    _correction_flag = bool(correction)
    # #42 多维重要性：没显式给 importance 时，用多维启发式打分（含实体/情绪/correction 维度）
    if importance is None:
        imp = heuristic_importance(text, kind, entities=entities,
                                   correction=_correction_flag, emotional=0.0)
    else:
        imp = _num(importance, heuristic_importance(text, kind, entities=entities,
                                                    correction=_correction_flag))
    if emotion:
        if emotion in EMOTIONS:
            emo_name, emo_arousal = emotion, _emotion_coord(emotion)[1]
    else:
        m = mood_now()
        if m.get("storm") and m["active"]:
            emo_name = m["active"][0]["emotion"]
            emo_arousal = float(m["active"][0].get("arousal", 0))
    if emo_name and emo_arousal >= 0.45:
        boost = 0.08 * emo_arousal
        # #42 情绪维度：唤醒度也参与写入时打分（不只是 stability 加成）
        if importance is None:
            imp = min(1.0, imp + 0.12 * emo_arousal)
        imp = min(1.0, (imp if imp <= 1 else imp / 10) + boost)
        stability_boost = 1.0 + 0.9 * emo_arousal
    else:
        emo_name, stability_boost = "", 1.0

    # 读-改-写整体加锁：remember 走 save_all 整库快照覆写，若锁外先 load_all，
    # 并发写的另一个进程 os.replace 覆盖我们正读着的文件会在 Windows 上报 PermissionError。
    # 放进锁里后，读和写在锁内互斥，顺带杜绝"旧快照覆盖新写入"。
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        # 近重复合并：同一类记忆、文本高度相似 -> 强化旧记忆而不是堆新条
        # 先做廉价子串预筛（jaccard≥0.86 必共享 term，共享 term 必是旧文本子串，数学上不丢召回），
        # 上万条记忆时避免对每条都跑正则分词；archive 记录不参与合并（防归档记忆被悄悄复活）
        for m in records:
            if tuple(str(m.get(k) or "") for k in ("channel", "group_id", "user")) != (str(channel or ""), str(group_id or ""), str(user or "")):
                continue  # Do not merge memories from different owners/scopes.
            if m.get("layer") in ("dust", ARCHIVE_LAYER) or m.get("kind") != kind:
                continue
            if new_terms and not any(t in _hay(m) for t in new_terms):
                continue
            old_text = m.get("text", "") or ""
            if jaccard(new_terms, terms(old_text)) >= 0.86:
                # 保留更长/更完整的文本，别让一句简短的重复把原细节盖掉
                old, new = m.get("text", ""), text
                if len(new) > len(old):
                    m["text"] = new
                    m["gist"] = heuristic_gist(new)
                else:
                    m["gist"] = heuristic_gist(old)
                # importance 消歧：int 一律按 0-10 制；float 且 <=1 按 0-1 制。
                # 原来 imp <= 1 的隐式判定无法区分"用户想给最低档 1/10 却输入 1"的场景。
                if imp is not None:
                    if isinstance(imp, int):
                        imp_val = float(imp) / 10.0
                    elif isinstance(imp, float):
                        imp_val = imp if imp <= 1 else imp / 10.0
                    else:
                        imp_val = float(imp) / 10.0 if float(imp) > 1 else float(imp)
                    m["importance"] = round(max(0.0, min(1.0, max(_num(m.get("importance"), 0.5), imp_val))), 3)
                else:
                    m["importance"] = round(max(0.0, min(1.0, _num(m.get("importance"), 0.5))), 3)
                m["last_access"] = now_ts()
                m["access_count"] = int(_num(m.get("access_count"), 0)) + 1
                m["stability"] = min(MAX_STABILITY, _num(m.get("stability"), DEFAULT_STABILITY) * 1.4 * stability_boost)
                # 习惯化（享乐适应）：同一件事反复出现，新鲜感递减、重要性不再步步抬升。
                # 就像警报器一直响就没人再在意——但保留一个下限，别把真重要的磨掉。
                m["repeat"] = int(_num(m.get("repeat"), 0)) + 1
                # repeat 降权只对 AI/做梦等来源生效——用户亲口反复强调的事
                # （source=user）应该加权而不是降权，与其"亲述立即取代"语义一致
                if m["source"] != "user" and m["repeat"] >= 3 and m["importance"] > 0.25:
                    m["importance"] = round(m["importance"] - 0.02, 3)
                if emo_name and not m.get("emotion"):
                    m["emotion"] = emo_name
                m["tags"] = _dedupe(m.get("tags", []) + [t.strip().lstrip("#") for t in (tags or [])])
                m["entities"] = _dedupe(m.get("entities", []) + (entities or []))
                # 第四轮#3：合并路径补项目标记——旧条目还挂着 "default" 时趁机挂上真实项目
                if project and str(project).strip() and str(m.get("project") or "default") == "default":
                    m["project"] = str(project).strip()[:64]
                # P1-4：合并时若分支变了，说明这条已是**跨分支知识** → 清掉 branch，
                # 否则它在另一个分支上会被平白降权 50%（误伤）。
                if _branch_memory_on():
                    _cur_br = _git_branch()
                    _old_br = str(m.get("branch") or "")
                    if _cur_br and _old_br and _cur_br != _old_br:
                        m.pop("branch", None)
                save_all(records)
                # P1：异步补/更新 embedding（文本变了或还没有向量才调度；
                # 未配置 embed 服务时 _embed_wanted 直接 False，零开销跳过）
                try:
                    if _embed_wanted(m, text_changed=(len(text) > len(old))):
                        _schedule_embed(m["id"], str(m.get("text") or ""))
                except Exception as exc:
                    log_event("embed", f"schedule_embed 失败（不影响记事）：{exc}", level="warn")
                _remember_desire_nudge(m, imp)
                _remember_side_effects(m, "merged")
                return m, "merged"

        # LS3-155（v6.23.1）：跨项目引用校验——引用必须指向真实存在的记忆，
        # 不许留死链（否则召回时解引用会指向空气）。
        _refs_clean = []
        if refs:
            _alive = {m.get("id") for m in load_all() if m.get("id")}
            for _r in refs:
                _rid = str(_r or "").strip()
                if not _rid or _rid in _refs_clean:
                    continue
                if _rid not in _alive:
                    raise LookupError("cross_refs 指向的记忆不存在：%s" % _rid)
                if _rid == str(locals().get("rec_id") or ""):
                    continue
                _refs_clean.append(_rid)
        rec = make_record(text, kind, importance, tags, entities, source, layer,
            channel=channel, group_id=group_id, user=user,
            project=project, session=session, agent_id=agent_id,
            refs=_refs_clean)
        # P1-4 分支感知：记下当前 git 分支，召回时跨分支降权（不是硬过滤）。
        # 非 git 目录不写这个字段，行为与以前完全一致。
        if _branch_memory_on():
            _br = _git_branch()
            if _br:
                rec["branch"] = _br
        # —— #41 correction 语义：用户说「不对/不是」语境下显式标记的改口记录 ——
        # correction 条目是失败闭环的第一手证据：做梦教训提炼（#36）优先读它，
        # 且合并/淡忘/归档路径都会跳过（永不自动合并消失），只有人工才能处理。
        if correction:
            rec["correction"] = True
            # #42 correction 维度：改口记录起步重要性至少 0.75
            rec["importance"] = max(rec.get("importance", 0.5), 0.75)
        rec["importance"] = round(float(rec.get("importance", 0.5)) + (boost if emo_name else 0), 3)
        rec["importance"] = max(0.0, min(1.0, rec["importance"]))
        # 高重要性待审闸：重要性 ≥0.8（10 分制 ≥8）的记忆多半是约定/承诺/重要决定，
        # 一旦记错就是长期错误，与做梦产出一样先进待审池，用户确认后转正。
        if rec["importance"] >= 0.8 and source != "user":
            rec["review"] = "pending"
            rec["review_source"] = f"high-importance:{source}"
        rec["stability"] = min(MAX_STABILITY, rec.get("stability", DEFAULT_STABILITY) * stability_boost)
        if emo_name:
            rec["emotion"] = emo_name
            rec["emotional"] = round(emo_arousal, 2)
        # v3.02 #10：事实类记忆的保质期——ttl_days 到期后注入标「待复核」，
        # review_at 是显式指定的复核时间点（--review-at YYYY-MM-DD 或时间戳）。
        # 只影响注入提示，不删不改：到期是"该找用户确认一下了"，不是"失效"。
        if ttl_days is not None and _num(ttl_days, 0) > 0:
            rec["ttl_days"] = _num(ttl_days, 0)
            rec["expires_at"] = int(now_ts() + _num(ttl_days, 0) * DAY)
        if review_at is not None and _num(review_at, 0) > 0:
            rec["review_by"] = int(_num(review_at, 0))
        elif ttl_days is not None and _num(ttl_days, 0) > 0:
            rec["review_by"] = rec.get("expires_at")
        # —— v3.58 三层元数据（借自 AOCI-CODE 的 Entry 规范，来历见 CHANGELOG v3.58）——
        # ① FRAS 四段：给"项目类知识"补上"改它之前还得知道什么"这层。
        #    灵枢原来只有 text/gist/tags，记得事情但不记得坑；S（不明显约束）信息密度
        #    最高，注入时优先展示。缺省不带 → 旧调用与旧数据行为完全不变。
        _fras = {}
        if isinstance(fras, dict):
            for _k in ("f", "r", "a", "s"):
                _v = str(fras.get(_k) or "").strip()
                if _v:
                    _fras[_k] = _v
        if _fras:
            rec["fras"] = _fras
        # ② 源指纹：把这条记忆绑定到某个文件，存当次 sha256。
        #    文件后来变了 → recall/注入时标「源已变，可能过期」并降权。
        #    这是"这条记忆还成不成立"的信号，与 h/p_h 哈希链（防篡改）不是一回事。
        if source_file:
            _sf = os.path.expanduser(str(source_file).strip())
            if not _sf:
                pass
            else:
                try:
                    _p = Path(_sf).resolve()
                    rec["source_file"] = str(_p)
                    rec["source_sha256"] = (hashlib.sha256(_p.read_bytes()).hexdigest()
                                            if _p.is_file() else "")
                except Exception as exc:  # 文件不可读不该拦住记事
                    rec["source_file"] = _sf
                    log_event("memory", f"源指纹读取失败（{_sf}）：{exc}", level="warn")
        # ③ 负空间：显式记住「决定不做的东西」。
        #    与普通记忆的区别是语义——注入时单独成块「已经排除的方向（别再提）」，
        #    避免 AI 反复建议用户已经否掉的路（如"别再建议 DiskGenius 恢复"）。
        if avoid:
            rec["avoid"] = True
        # —— 记忆冲突裁决（Mem0 风格）——
        # 与某条旧记忆中度相似（jaccard 0.55~0.86）但文本不同 = 同一件事说法变了/事实更新。
        # 旧的不删：打上 superseded_by 指向新记忆（回忆默认跳过被取代者，仍可沿链回溯旧观念）。
        # AI 来源的新说法先标"待审核"：防止 AI 改写结论未经用户确认就生效。
        # 必须在锁内做：remember 走整库快照覆写，锁内读锁内写才不会互相覆盖。
        rec_id_pending = rec["id"]  # rec 尚未 append，先留 id 给旧记忆反标冲突
        superseded = []
        conflicts = []  # AI 来源的矛盾对：双标记待裁决，不立即取代
        for old in records:
            if (old is rec or old.get("kind") != kind
                    or old.get("layer") in ("dust", ARCHIVE_LAYER)
                    or old.get("superseded_by")):
                continue
            # 来源归属：跨项目/跨会话的相似记忆不算冲突——
            # A 项目「用 MySQL」、B 项目「用 PostgreSQL」是并存事实，不是改口。
            # 同源（同 project）才做取代/裁决比较；老数据没有 project 字段视为同源（default）。
            if str(rec.get("project", "default")) != str(old.get("project", "default")):
                continue
            if tuple(str(old.get(k) or "") for k in ("channel", "group_id", "user")) != tuple(str(rec.get(k) or "") for k in ("channel", "group_id", "user")):
                continue  # Conflicts must stay inside their original scope.
            old_text = str(old.get("text", "")).strip()
            old_terms = terms(old_text)
            if not old_terms or old_text == text:
                continue
            sim = jaccard(new_terms, old_terms)
            if 0.55 <= sim < 0.86:
                # AI 来源：冲突不静默裁决（借鉴 dsh-mneme 矛盾冻结队列）——
                # 旧说法先不藏（不打 superseded_by，回忆里还能被看到），双方互标
                # conflict_with 进待审；review confirm 转正时才真正取代。
                # 用户亲口说的（source=user）维持立即取代：用户自己更新事实，不用等审。
                if source != "user":
                    old.setdefault("conflicts", [])
                    if rec_id_pending not in old["conflicts"]:
                        old["conflicts"].append(rec_id_pending)
                    rec.setdefault("conflicts", [])
                    old["conflict_flag"] = True
                    conflicts.append(old["id"])
                    continue
                old["superseded_by"] = rec["id"]
                old["updated"] = now_ts()
                rec.setdefault("links", [])
                if old["id"] not in rec["links"]:
                    rec["links"].append(old["id"])
                superseded.append(old["id"])
        if superseded or conflicts:
            if source != "user":
                rec["review"] = "pending"
                rec["review_source"] = "conflict"
            if conflicts:
                rec["conflicts"] = conflicts      # 对方 id 列表：转正/裁决后由 review 流程落实取代
                rec["conflict_flag"] = True
                rec["superseded"] = superseded + conflicts  # 展示"这次牵动/质疑了哪些旧说法"
            else:
                rec["superseded"] = superseded    # 给调用方展示"这次取代了哪些旧说法"
        # —— 索引硬上限守卫（engramory 式单调守卫）——
        # hippocampus.jsonl 是热索引，无限膨胀会拖垮每次 load_all/注入。
        # 规则：超过硬上限（index_max_records 条 或 index_max_mb MB）且本次写入
        # 还会让索引变大 → 拒绝写入（引导先做梦压缩/整理）；dream --apply 等缩小
        # 或持平的写入路径不经过这里（直接走 save_all），读取永远不受影响。
        # 合并/取代类写入本身不净增条数，视为"持平"放行。
        try:
            _cap_cfg = load_config()
            _max_n = int(_cfg_num(_cap_cfg, "index_max_records", 5000, int))
            _max_bytes = int(_cfg_num(_cap_cfg, "index_max_mb", 5.0, float) * 1024 * 1024)
            if _max_n > 0 or _max_bytes > 0:
                _idx = HOME / "hippocampus.jsonl"
                _cur_bytes = _idx.stat().st_size if _idx.exists() else 0
                _over = ((_max_n > 0 and len(records) + 1 > _max_n)
                         or (_max_bytes > 0 and _cur_bytes > _max_bytes))
                if _over and not (superseded or conflicts):
                    raise ValueError(
                        f"记忆索引已达硬上限（{len(records)} 条 / {_cur_bytes // 1024} KB，"
                        f"上限 {_max_n} 条 / {_max_bytes // 1024 // 1024} MB）。"
                        "先做梦压缩再写：`python scripts/brain.py dream --auto`。")
        except ValueError:
            raise
        except Exception:
            pass          # 守卫自身出错绝不能拦住记事
        records.append(rec)
        # 联想建链：与历史里词面最相近的几条互挂 links（锁内、传已 load 的快照）
        try:
            relink(rec, records)
        except Exception:
            pass          # 建链是锦上添花，绝不能让记事本身失败
        save_all(records)
        # P1：新记忆异步生成 embedding（未配置 embed 服务时零开销跳过）
        try:
            if _embed_wanted(rec, True):
                _schedule_embed(rec["id"], str(rec.get("text") or ""))
        except Exception:
            pass          # embedding 是增强，绝不影响记事
        _remember_desire_nudge(rec, rec.get("importance"))
        _remember_side_effects(rec, "superseded" if superseded else ("conflict" if conflicts else "created"))
        # LS3-139（v6.24.1）：累加 importance，用于触发反思（Generative Agents 机制）
        try:
            reflection_accumulate(_num(rec.get("importance"), 0.5))
        except Exception as _e:
            log_event("memory", f"reflection 累加失败：{_e}", level="warn")
        return rec, ("superseded" if superseded else ("conflict" if conflicts else "created"))


# ---------------------------------------------------------------- P1 可选 embedding
# 设计约束（零依赖铁律）：
#   * 未配置 embed 服务时，_embed_wanted 一律 False——不调 API、不起线程、零开销；
#   * 网络调用全在 daemon 线程里做，remember 主链路永远不阻塞；
#   * 回写重新进 _locked + load_all + save_all，与并发写互斥，不覆盖别人的新写入；
#   * 文本在嵌入期间又被改写（合并路径）就不回写旧向量，等下一轮调度自然修正。

_EMBED_INFLIGHT: set = set()
_EMBED_INFLIGHT_LOCK = threading.Lock()


def _embed_wanted(m: dict, text_changed: bool = False) -> bool:
    """这条记忆是否需要（重新）生成 embedding：embed 服务或降级向量可用，且文本变了或还没向量。

    降级向量兜底（config embed.fallback.enabled，默认开）：没有 Ollama 时
    embed_texts 会返回纯 stdlib hash 向量（256 维），照常写 m["embedding"]；
    维度不同（768 vs 256）由 _dense_recall 的 len 校验天然隔离，不混算。
    """
    try:
        if READONLY:
            return False
        if not _embed_cfg():
            import fallback_embed
            if not fallback_embed.cfg():
                return False
    except Exception:
        return False
    return bool(text_changed) or not m.get("embedding")


def _schedule_embed(rec_id: str, text: str) -> None:
    """起 daemon 线程异步嵌入 + 回写；同一条记忆同时在飞只跑一个。"""
    if not rec_id or not text:
        return
    with _EMBED_INFLIGHT_LOCK:
        if rec_id in _EMBED_INFLIGHT:
            return
        _EMBED_INFLIGHT.add(rec_id)
    try:
        threading.Thread(target=_embed_worker, args=(rec_id, text), daemon=True).start()
    except Exception:
        with _EMBED_INFLIGHT_LOCK:
            _EMBED_INFLIGHT.discard(rec_id)


def _embed_worker(rec_id: str, text: str) -> None:
    try:
        vecs = embed_texts([text])
        if not vecs:
            return
        # 4 位小数截断：cosine 精度损失可忽略，JSONL 体积省 ~3 倍
        vec = [round(x, 4) for x in vecs[0]]
        with _locked(HOME / "hippocampus.jsonl"):
            records = load_all()
            for m in records:
                if m.get("id") != rec_id:
                    continue
                if str(m.get("text") or "") == text:
                    m["embedding"] = vec
                    save_all(records)
                return
    except Exception as exc:
        log_event("embed", f"embedding 回写失败：{exc}", level="warn")
    finally:
        with _EMBED_INFLIGHT_LOCK:
            _EMBED_INFLIGHT.discard(rec_id)


def embed_backfill(limit: int = 0) -> int:
    """给已有但没向量的记忆补 embedding（同步、限量），返回成功补写的条数。

    覆盖历史数据与 cortex 层（cortex 由做梦 consolidate 写入，不经过 remember 调度）。
    未配置 embed 服务返回 0；默认一次补 cfg.embed.batch_size 条。
    """
    cfg = _embed_cfg()
    if READONLY:
        return 0
    if not cfg:
        # 无真嵌入服务时看降级向量兜底是否开启（embed_texts 内部会自动接管）
        try:
            import fallback_embed
            if not fallback_embed.cfg():
                return 0
        except Exception:
            return 0
    if not cfg:
        cfg = {"batch_size": 8}
    todo = [m for m in load_all()
            if m.get("layer") != "dust" and not m.get("embedding")
            and str(m.get("text") or "").strip()]
    if not todo:
        return 0
    todo = todo[: max(1, int(limit or cfg.get("batch_size") or 8))]
    vecs = embed_texts([str(m.get("text") or "") for m in todo])
    if not vecs or len(vecs) != len(todo):
        return 0
    n = 0
    try:
        with _locked(HOME / "hippocampus.jsonl"):
            records = load_all()
            by_id = {m.get("id"): [round(x, 4) for x in v] for m, v in zip(todo, vecs)}
            for m in records:
                v = by_id.get(m.get("id"))
                if v is not None:
                    m["embedding"] = v
                    n += 1
            if n:
                save_all(records)
    except Exception as exc:
        log_event("embed", f"embed_backfill 失败：{exc}", level="warn")
        return 0
    return n


def rebuild_embeddings(force: bool = False) -> dict:
    """一键重建全库 embedding 向量（同步、全量/增量两档）。

    场景：换嵌入模型、缓存损坏、历史记忆缺向量（含 archive 层）。
    - force=False：只补缺失向量、或向量模型与当前配置不符的（记录里带
      embedding_model 字段时按模型名判断；老数据无该字段但有向量 → 视为
      旧模型产物，一并重算，保证维度/语义一致）；
    - force=True：全部有正文的记忆一律重算。
    逐条失败只记录 id 继续跑，最后返回统计。只读模式抛 PermissionError；
    嵌入服务不可用抛 RuntimeError（CLI 映射退出码 2，系统级错误）。
    进度每 20 条 log_event 一次，写回走现有锁 + 原子替换。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法重建 embedding。")
    cfg = _embed_cfg()
    fb_dims = None
    try:
        import fallback_embed
        _fb = fallback_embed.cfg()
        fb_dims = _fb["dims"] if _fb else None
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    if cfg:
        # 探针：embed_texts 在真服务不可达时会静默降级到 hash 兜底（256 维）。
        # 重建场景必须拿真模型向量——维度对上兜底 dims 就说明服务没通，明确报错。
        probe = embed_texts(["灵枢重建探针"])
        if not probe or (fb_dims is not None and len(probe[0]) == fb_dims):
            raise RuntimeError(
                f"嵌入服务不可用（{cfg['url']}，模型 {cfg['model']}）。"
                "请确认 Ollama 已启动（ollama serve）且模型已拉取"
                f"（ollama pull {cfg['model']}），或检查 config.json 的 embed.url。")
        model_name = cfg["model"]
    else:
        if fb_dims is None:
            raise RuntimeError(
                "embedding 服务未配置（config.json 的 embed.url 为空），且降级向量兜底未启用，"
                "无法重建。先配置 embed 服务，或在面板「本地能力」页启用 Ollama。")
        model_name = f"fallback-hash-{fb_dims}d"

    records = load_all() + load_archive()
    todo, skipped = [], 0
    for m in records:
        text = str(m.get("text") or "").strip()
        if not text:
            skipped += 1
            continue
        if not force and m.get("embedding") and m.get("embedding_model") == model_name:
            skipped += 1
            continue
        todo.append(m)

    failed: list = []
    rebuilt = 0
    by_layer: dict = {}
    done = 0
    batch = max(1, int((cfg or {}).get("batch_size") or 8))
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vecs = embed_texts([str(m.get("text") or "") for m in chunk])
        if not vecs or len(vecs) != len(chunk):
            # 批量失败逐条重试，坏条目不拖垮整批
            vecs = []
            for m in chunk:
                v = embed_texts([str(m.get("text") or "")])
                vecs.append(v[0] if v else None)
        for m, v in zip(chunk, vecs):
            if not v:
                failed.append(m.get("id") or "?")
                continue
            m["embedding"] = [round(x, 4) for x in v]
            m["embedding_model"] = model_name
            by_layer.setdefault(m.get("layer") or "hippo", []).append(m)
            rebuilt += 1
        done += len(chunk)
        if done % 20 < batch or done >= len(todo):
            log_event("embed", f"rebuild_embeddings 进度：{done}/{len(todo)}，"
                      f"已重建 {rebuilt}，失败 {len(failed)}")

    if rebuilt:
        with _locked(HOME / "hippocampus.jsonl"):
            hot = load_all()
            updated = {m["id"]: m for m in by_layer.get("hippo", []) + by_layer.get("cortex", []) + by_layer.get("dust", [])
                       if m.get("id")}
            n_hot = 0
            for m in hot:
                new = updated.pop(m.get("id"), None)
                if new is not None:
                    m["embedding"] = new["embedding"]
                    m["embedding_model"] = model_name
                    n_hot += 1
            if n_hot:
                save_all(hot)
            # 归档层独立维护（与 _append_archive 同款锁）
            arch_new = by_layer.get(ARCHIVE_LAYER, [])
            if arch_new:
                with _locked(HOME / "archive.jsonl"):
                    arch = load_archive()
                    amap = {m.get("id"): m for m in arch_new if m.get("id")}
                    for m in arch:
                        new = amap.get(m.get("id"))
                        if new is not None:
                            m["embedding"] = new["embedding"]
                            m["embedding_model"] = model_name
                    write_jsonl(HOME / "archive.jsonl", arch)
    log_event("embed", f"rebuild_embeddings 完成：重建 {rebuilt}，跳过 {skipped}，"
              f"失败 {len(failed)}，模型 {model_name}")
    return {"rebuilt": rebuilt, "skipped": skipped, "failed": failed, "model": model_name}


def _dense_recall(query: str, records_by_id: dict, top_n: int = 10,
                  floor: float = 0.30) -> dict:
    """Dense 召回：query 向量与记忆 embedding 算 cosine，返回 {id: sim} 的 Top-N。

    只对已有 embedding 字段的记忆生效；embed 服务未配置/不可达/无人过 floor 时
    返回 {}——调用方按"无 Dense 能力"退回纯关键词。纯标准库算内积：
    五千条 × 768 维约几十毫秒，不需要 numpy。floor 砍噪声（无关对通常 <0.3）。

    SPEED-3 自适应降级：连续 N 次 dense 产出为空（服务挂/低命中）时，
    接下来一段时间直接跳过 embedding 调用（每次省 50-150ms）——
    词面召回在这类查询上已被证明够用。计数与冷却落进程内变量，重启即重置。
    """
    global _dense_skip_until, _dense_empty_streak
    now_t = time.time()
    if now_t < _dense_skip_until:
        return {}   # 降级窗口内：直接跳过 embedding 调用

    cands = [(mid, m["embedding"]) for mid, m in records_by_id.items()
             if isinstance(m.get("embedding"), list) and m["embedding"]]
    if not cands:
        return {}
    qv = embed_texts([query])
    if not qv:
        # embed 调用失败：连续空命中 +1，3 次后降级 5 分钟
        _dense_empty_streak += 1
        if _dense_empty_streak >= 3:
            _dense_skip_until = now_t + 300
            log_event("recall",
                      "dense 连续 3 次空产出，自适应降级 5 分钟（embed 不可用或持续低命中）",
                      level="info")
        return {}
    _dense_empty_streak = 0   # 调用成功即重置计数
    q = qv[0]
    qlen = len(q)
    sims = {}
    for mid, vec in cands:
        if len(vec) != qlen:        # 跨模型/跨版本维度不符：跳过，不混算
            continue
        # 纯标准库余弦（零向量→0.0）；算式抽到 mem_score._cosine_sim，行为与原内联一致
        sim = _cosine_sim(q, vec)
        if sim >= floor:
            sims[mid] = sim
    if not sims:
        return {}
    top = sorted(sims.items(), key=lambda kv: kv[1], reverse=True)[: max(1, top_n)]
    return dict(top)


# SPEED-3 dense 自适应降级状态（进程内，重启重置）
_dense_skip_until = 0.0
_dense_empty_streak = 0


def _remember_desire_nudge(rec: dict, imp) -> None:
    """记事牵动六欲（自动微调）：记东西本身就是表达，重要的事还带着求知/掌控。

    重要度高 → 表达欲/成就欲；探查类（question/insight）→ 求知欲。
    幅度 2~4 点（v3.68 翻倍）+ 冷却节流，避免频繁对话反复写盘。
    """
    changes = {"表达欲": 2.0}
    kind = (rec.get("kind") or "")
    if kind in ("question", "insight", "curiosity"):
        changes["求知欲"] = 4.0
    if _num(imp, 0) >= 0.7:
        changes["成就欲"] = 3.0
    try:
        desire_nudge(changes)
    except Exception:
        pass          # 六欲牵动是锦上添花，绝不能让记事本身失败


def entity_profile(name: str, limit: int = 20) -> dict:
    """实体档案卡（Zep 风格）：围绕一个人物/事物把散落的记忆聚成一张画像。

    面板用：点开一个实体就能看到"什么时候第一次出现、最近一次出现、
    一起出现过的情绪、时间线、以及最重要几条记忆拼出的一句话画像"。
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("实体名不能为空")
    low = name.lower()
    hits = []
    for m in load_all() + load_archive():
        ents = [str(e).lower() for e in (m.get("entities") or [])]
        hay = _hay(m)
        # 优先按 entities 精确匹配；退化到 text/tags 里包含该词也算（实体抽取没跑全的兜底）
        if low in ents or low in hay:
            hits.append(m)
    if not hits:
        return {"entity": name, "count": 0, "timeline": [], "emotions": {},
                "summary": "（还没有关于这个实体的记忆）"}
    createds = [int(_num(m.get("created"), 0)) for m in hits if _num(m.get("created"), 0)]
    emotions = {}
    for m in hits:
        e = str(m.get("emotion") or "").strip()
        if e:
            emotions[e] = emotions.get(e, 0) + 1
    ordered = sorted(hits, key=lambda m: _num(m.get("created"), 0), reverse=True)
    timeline = [(fmt_time(int(_num(m.get("created"), 0))), str(display_text(m))[:80])
                for m in ordered[:max(1, limit)]]
    # 一句话画像：重要性最高的 3 条记忆拼接——实体"最被强调"的侧面
    top = sorted(hits, key=_imp_key_safe, reverse=True)[:3]
    summary = "；".join(str(m.get("text") or "") for m in top)[:120]
    first = min(createds) if createds else 0
    last = max(createds) if createds else 0
    return {
        "entity": name,
        "first_seen": first, "first_seen_text": fmt_time(first),
        "last_seen": last, "last_seen_text": fmt_time(last),
        "count": len(hits),
        "importance_avg": round(sum(_imp_key_safe(m) for m in hits) / max(1, len(hits)), 3) if hits else 0.0,
        "emotions": emotions,
        "timeline": timeline,
        "summary": summary or "（这些记忆没有可用正文）",
    }


class PrivacyDenied(Exception):
    """第三人查询关于某人的记忆、且目标未授权时抛出。

    故意不带目标标识细节进异常消息以外的字段——宿主直接把 message 回给群里即可，
    不需要（也不应该）在拒绝提示里暴露目标的记忆内容。
    """

    def __init__(self, target_user: str):
        # 完整标识只留在字段里供本地日志/调试使用，不进对外文案——
        # 拒绝提示若回显完整 ID，等于向群里确认「这个 ID 存在且有记忆」。
        self.target_user = str(target_user)
        super().__init__(
            "[隐私保护] 对方尚未授权在当前群分享记忆：需其本人查询，"
            "或由其本人在群内用 `lingshu 同意` 授权后重试。")


def _channel_visible(m: dict, channel, group_id, user) -> bool:
    """Strict bot visibility; unrestricted local queries remain local-only.

    Group replies never include a user's memories from other groups/private
    chats. Another user's same-group memories require current consent. Global
    coding-agent/persona memories are never injected into bot conversations.
    """
    if channel is None and group_id is None and user is None:
        return True
    if not channel or str(m.get("channel") or "") != str(channel):
        return False
    m_user, m_group = str(m.get("user") or ""), str(m.get("group_id") or "")
    own = bool(user) and m_user == str(user)
    if not group_id:
        # 私聊：本人记忆 + 全局/群公共（m_user 为空）对本机调用可见。
        # 通道上下文私聊（caller 在私聊里查自己）：同语义——用户空的是群公共话题，可见。
        return own or not m_user
    if m_group != str(group_id):
        return False
    return own or not m_user or _consented(m_user, group_id)


def _inject_memory_visible(m: dict, cfg: dict | None = None) -> bool:
    """本机注入默认只带无通道与 dialogue:*；inject_channels 可显式放开指定通道。"""
    channel = str(m.get("channel") or "")
    if not channel or channel.startswith("dialogue:"):
        return True
    raw = (cfg or {}).get("inject_channels") or []
    if isinstance(raw, str):
        raw = [raw]
    allowed = {str(x) for x in raw}
    return "*" in allowed or channel in allowed


def _resolve_id(memory_id: str, pool=None) -> tuple:
    """按 id 解析一条记忆，支持**唯一前缀**（完整 id / hash 段前缀 / m_ 短号）。

    返回 (记录, 错误说明)。错误只在"前缀有歧义"时给，找不到返回 (None, None)。
    """
    _pool = pool if pool is not None else load_all()
    key = str(memory_id or "").strip()
    exact = [m for m in _pool if m.get("id") == key]
    if exact:
        return exact[0], None
    if not key or len(key) < 6:
        return None, None
    cands = []
    for m in _pool:
        mid = str(m.get("id") or "")
        tail = mid.split("_")[-1] if mid else ""
        if mid.startswith(key) or tail.startswith(key.replace("m_", "")):
            cands.append(m)
    if len(cands) == 1:
        return cands[0], None
    if len(cands) > 1:
        return None, f"id 前缀 {key} 有 {len(cands)} 条匹配，请给更长的前缀"
    return None, None


def fetch(memory_id: str, include_archive: bool = True) -> dict:
    """按 id（支持唯一前缀）取**整条记忆**——索引法注入后取正文的正路。

    返回 {"ok": bool, "memory": dict|None, "reason": str}。
    热层找不到会翻归档；被 supersede 的旧说法也能取（那是"当时的原文"）。
    """
    rec, amb = _resolve_id(memory_id, load_all())
    if rec is None and include_archive:
        try:
            rec, amb2 = _resolve_id(memory_id, load_archive())
            amb = amb or amb2
        except Exception:  # noqa: BLE001
            pass
    if rec is None:
        return {"ok": False, "memory": None,
                "reason": amb or f"没有这条记忆：{memory_id}"}
    return {"ok": True, "memory": rec, "reason": ""}


def dereference(memory_id: str,
                channel: str | None = None, group_id: str | None = None,
                user: str | None = None,
                target_user: str | None = None, asker: str | None = None) -> list:
    """#46 Memex 解引用：按 id 取一份摘要/蒸馏产物的证据原文。

    LS-005（v5.58）：解引用时必须继承隐私与通道隔离约束！
    公开/聚合摘要虽然可能在当前群可见，但它底层的 raw evidence 原文可能来自：
    1) 其他群的私聊/秘密发言（channel/group_id 隔离）
    2) 其他用户未授权披露给当前 asker 的私密记忆（隐私保护 target_user/asker/_consented）
    若不继承隐私约束，攻击者只需生成一条可见的聚合摘要，就能通过 dereference
    非法带出被隔离证据的全文（侧信道越权泄露）。
    """
    rec, _amb = _resolve_id(memory_id, load_all())
    if rec is None:
        rec, _amb2 = _resolve_id(memory_id, load_archive())
        _amb = _amb or _amb2
    if rec is None:
        return []

    if target_user and asker and str(asker) != str(target_user).strip():
        if not _consented(target_user, group_id):
            return []

    ev_ids = [str(x) for x in (rec.get("evidence_ids") or rec.get("source_ids") or [])
              if str(x).strip()]
    if not ev_ids:
        if channel is not None or group_id is not None or user is not None:
            if not _channel_visible(rec, channel, group_id, user):
                return []
        rec = dict(rec)
        rec["_self"] = True
        return [rec]
    want = set(ev_ids)
    out = []
    for m in load_all() + load_archive():
        if m.get("id") in want:
            if channel is not None or group_id is not None or user is not None:
                if not _channel_visible(m, channel, group_id, user):
                    continue
            m_u = str(m.get("user") or "").strip()
            if m_u and asker and str(asker) != m_u:
                if not _consented(m_u, group_id):
                    continue
            out.append({"id": m["id"], "kind": m.get("kind", ""), "layer": m.get("layer", ""),
                        "text": m.get("text", ""), "created": m.get("created"),
                        "superseded_by": m.get("superseded_by")})
            want.discard(m["id"])
            if not want:
                break
    return out

# ---------------------------------------------------------------- 错卦：否定极性
# 「错卦」在易经里是六爻全变（按位取反）。借到检索上就是**否定极性**：
# "用 X" 和 "不要用 X" 是两个方向，不该拿到同一批无标记的结果。
#
# 实测问题（2026-11-24，隔离库三条记忆）：
#   recall "用 DiskGenius 恢复分区"      → ①不要用…（排第一）②用…可行 ③先做镜像
#   recall "不要用 DiskGenius 恢复分区"  → ①不要用… ③先做镜像 ②用…可行
# 结果集 3/3 完全重合，且**肯定查询把「不要用」的禁止记忆排到第一位、无任何标记**。
# 模型看到这个很容易读反，所以这里不静默降权（把禁令藏起来更危险），
# 而是**把冲突标出来**，交给调用方/模型自己判断。
_POLARITY_NEG = re.compile(
    r"不要|别用|别再|别碰|别动|不要再|勿|切勿|禁止|避免|不能|不可|禁用|放弃|"
    r"不推荐|不建议|不需要|无需|千万别")


def _polarity_of(text: str) -> str:
    """文本的否定极性：'neg'（否定/禁止）或 'pos'（肯定）。空文本返回 ''。"""
    s = str(text or "").strip()
    if not s:
        return ""
    return "neg" if _POLARITY_NEG.search(s) else "pos"


def _memory_polarity(rec: dict) -> str:
    """一条记忆的极性：显式 avoid 标记优先，否则看正文。"""
    if rec.get("avoid"):
        return "neg"
    return _polarity_of(rec.get("text") or "")


def _expand_query_terms(query: str, q_terms: set) -> set:
    """查询意图与同义拓展（Query Expansion）：
    把常用代称、疑问代词、技术名词的等价形式加入候选命中词集合，
    消除用户口语化提问与记忆中规范记录的词汇鸿沟（Vocabulary Mismatch）。
    LS2-002（v5.77）：除静态同义词外，动态从知识库（knowledge.jsonl）提取标题与标签关联词！"""
    if not query or not q_terms:
        return q_terms
    expanded = set(q_terms)
    SYNONYM_MAP = {
        "报错": {"错误", "异常", "崩溃", "fail", "error", "exception"},
        "错误": {"报错", "异常", "fail", "error"},
        "异常": {"报错", "错误", "crash", "error"},
        "备份": {"backup", "快照", "snapshot", "打包"},
        "恢复": {"restore", "回滚", "rollback"},
        "回滚": {"rollback", "恢复", "自愈"},
        "更新": {"update", "升级", "bump", "publish", "发布"},
        "发布": {"publish", "release", "发版", "更新"},
        "市场": {"market", "商店", "dsh-market", "插件市场"},
        "做梦": {"dream", "巩固", "整理", "自省"},
        "人格": {"persona", "性格", "人设", "特质", "底色"},
        "情绪": {"emotion", "心情", "心境", "七情"},
        "权限": {"auth", "permission", "鉴权", "越权", "guard"},
        "慢": {"性能", "耗时", "延迟", "timeout", "卡顿", "优化"},
        "性能": {"耗时", "延迟", "速度", "speed", "优化"},
        "清理": {"clean", "prune", "垃圾桶", "housekeeping", "释放"},
        "空间": {"磁盘", "disk", "容量", "体积", "housekeeping"},
    }
    q_low = query.lower()
    for word, syns in SYNONYM_MAP.items():
        if word in q_low or word in q_terms:
            expanded.update(syns)
    try:
        import growth as _gw
        k_rows = _gw.load_knowledge()
        for k_item in k_rows:
            if k_item.get("status") != "confirmed":
                continue
            k_title = str(k_item.get("title") or "")
            k_tags = [str(x) for x in (k_item.get("tags") or [])]
            if any(t in k_title or t in k_tags for t in q_terms):
                expanded.update(k_tags)
                for w in terms(k_title):
                    if len(w) >= 2:
                        expanded.add(w)
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return expanded


# LS3-168（v6.27.0）：记忆搜索高级语法——tag:xxx kind:fact date:2026-12 组合过滤
_SEARCH_FILTER_KEYS = ("tag", "kind", "date")


def parse_search_query(q: str) -> tuple:
    """把查询串里的过滤 token 剥离出来，返回 (自由文本, 过滤条件)。

    支持三种前缀，可与自由文本任意组合：
      tag:架构        记忆的 tags 必须含「架构」；写多个 tag: 表示 AND
      kind:fact       记忆的 kind 必须是 fact（episode/insight/fact/preference/
                      mistake/journal/idea 等）；写多个 kind: 表示 OR
      date:2026-12    按创建时间过滤，前缀匹配：2026 / 2026-12 / 2026-12-08 都行

    例：
      "缓存 tag:架构 kind:fact"          → 自由文本「缓存」+ 标签+类型过滤
      "date:2026-12 复盘"                → 2026 年 12 月的复盘
      "tag:教训 tag:删除"                → 同时带这两个标签

    设计取舍：**只认已知前缀**。像 `http://x` 这种带冒号的普通词不会被误当过滤，
    因为冒号前的 `http` 不在 _SEARCH_FILTER_KEYS 里。
    """
    text_tokens = []
    filters = {"tags": [], "kinds": [], "dates": []}
    for tok in str(q or "").split():
        hit = False
        if ":" in tok:
            key, _, val = tok.partition(":")
            key_l = key.strip().lower()
            val = val.strip().strip('"').strip("'")
            if key_l in _SEARCH_FILTER_KEYS and val:
                if key_l == "tag":
                    if val not in filters["tags"]:
                        filters["tags"].append(val)
                elif key_l == "kind":
                    if val.lower() not in filters["kinds"]:
                        filters["kinds"].append(val.lower())
                else:
                    if val not in filters["dates"]:
                        filters["dates"].append(val)
                hit = True
        if not hit:
            text_tokens.append(tok)
    filters = {k: v for k, v in filters.items() if v}
    return " ".join(text_tokens).strip(), filters


def _rec_created_day(rec: dict) -> str:
    """取记忆创建时间，返回本地日期串 YYYY-MM-DD（失败返回空串）。"""
    try:
        import datetime as _dt
        ts = float(rec.get("created") or 0)
        if ts <= 0:
            return ""
        return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except Exception:
        return ""


def match_search_filters(rec: dict, filters: dict) -> bool:
    """判断一条记忆是否满足 parse_search_query 给出的过滤条件。"""
    if not filters:
        return True
    # 标签：全部都要有（AND），大小写不敏感
    want_tags = [t.lower() for t in (filters.get("tags") or [])]
    if want_tags:
        have = {str(t).lower() for t in (rec.get("tags") or [])}
        if not all(t in have for t in want_tags):
            return False
    # 类型：命中任一即可（OR）
    want_kinds = [k.lower() for k in (filters.get("kinds") or [])]
    if want_kinds:
        if str(rec.get("kind") or "").lower() not in want_kinds:
            return False
    # 日期：命中任一即可（OR），按前缀匹配 YYYY[-MM[-DD]]
    want_dates = filters.get("dates") or []
    if want_dates:
        day = _rec_created_day(rec)
        if not day:
            return False
        if not any(day.startswith(str(d).strip()) for d in want_dates):
            return False
    return True


def recall(query: str, k: int = 8, layers: tuple = ("cortex", "hippo"),
           strengthen: bool = True, include_dust: bool = False,
           include_archive: bool = False,
           channel: str | None = None, group_id: str | None = None,
           user: str | None = None,
           target_user: str | None = None, asker: str | None = None,
           project: str | None = None, agent_id: str | None = None,
           mode: str = "auto", with_evidence: bool = False, _archive_pass: int = 0,
           since: float | None = None, until: float | None = None) -> list:
    """模糊回忆：相关度 + 近期性 + 重要性 + 联想扩散。返回 [(record, score, parts), ...]

    with_evidence=True（#46 Memex 解引用）：命中带 evidence_ids 指针的记忆（做梦合并/
    蒸馏产物）时，自动取回最多 2 条证据原文，作为 parts["evidence"] 列表附上
    （每条含 id/text，text 截 300 字）。默认 False——注入 prompt 的常规召回保持轻量；
    需要"追原文"的深度整理场景显式开启，或用 dereference(memory_id) 单条按需取。

    mode 三种显式召回模式（#27）：
      * "fast"：只用词面/实体索引匹配——不调 embedding（dense）、不做 rerank 精排、
        不做关联扩散。低延迟，适合高频轻查询。
      * "deep"：词面 + 向量 + 关联扩散 + rerank + 冲突提示，全量手段，
        适合重要回忆/做梦整理。
      * "auto"（默认）：按查询长度/词面命中数自适应——查询短且词面已有足够命中
        走 fast，否则走 deep。等价于旧版的"能省则省"意图。
    实际生效的模式附在每个结果的 parts["mode"] 里，方便调用方/前端透传展示。

    channel/group_id/user 任一给出即进入通道上下文：
      只召回「同群记忆 + 全局记忆 + 该用户自己的记忆」，其他群不可见；
      全部缺省（本机 CLI/面板）保持原行为——所有记忆都可召回。

    隐私保护（可选，向后兼容：target_user/asker 缺省即不启用）：
      target_user = 「查关于某人的记忆」的目标；asker = 发起查询的人。
        * asker == target_user        → 本人可查自己的全部记忆；
        * 目标 _consented(target_user) → 已授权对外分享，放行；
        * 其余一律拒绝 → 返回 PrivacyDenied 异常。
      注意：owner/admin 豁免只适用于系统级命令（forget/dream/backup 等），
      对隐私查询刻意不豁免——主人能删库，但不能替群友决定「我的记忆给谁看」。
      群级记忆（有 group 无 user）属于群公共话题，不受此规则影响。
    """
    if target_user:
        # asker 缺失 ≠ 本人：无身份的调用一律按"第三人"处理，
        # 不能因为拿不到身份就静默放行私密记忆（fail closed）。
        a = str(asker).strip() if asker is not None else ""
        if a != str(target_user).strip() and not _consented(target_user, group_id):
            raise PrivacyDenied(target_user)
    ensure_home()
    cfg = load_config()
    w = cfg["weights"]
    if mode not in ("fast", "deep", "auto"):
        raise ValueError(f"recall mode 只能是 fast/deep/auto，收到：{mode!r}")
    records = [m for m in load_all() if m.get("id") and (m.get("layer") in layers or (include_dust and m.get("layer") == "dust"))]
    # 被取代的记忆默认跳过：观念已更新，回忆里只出现新说法；
    # 需要"翻旧账"时走 show 单条查，沿 superseded_by 链还能回溯到旧观念。
    records = [m for m in records if not m.get("superseded_by")]
    # #28 冻结的记忆不参与召回（面板/CLI 解冻后立即恢复），show 仍可单条查
    records = [m for m in records if not m.get("frozen")]
    # LS3-149（v6.20.1）：时间窗过滤——--since/--until 精确范围检索。
    # 用 created 优先，缺失时退回 ts/last_access，都没有就不参与窗口内（保守）。
    if since is not None or until is not None:
        def _in_window(m):
            ts = _num(m.get("created"), 0) or _num(m.get("ts"), 0) or _num(m.get("last_access"), 0)
            if not ts:
                return False
            if since is not None and ts < since:
                return False
            if until is not None and ts > until:
                return False
            return True
        records = [m for m in records if _in_window(m)]
    # 通道上下文的群间隔离：先物理过滤，其他群的记忆根本不进打分
    if channel is not None or group_id is not None or user is not None:
        records = [m for m in records if _channel_visible(m, channel, group_id, user)]
    # agent 维度（阿里云 Memory 最佳实践）：指定 agent_id 时只看"该 agent 的 +
    # 全局的（无 agent_id）"记忆，其它 agent 的专属记忆物理隔离。不指定则不过滤
    # （本机全局查询照旧看全部，向后兼容）。
    if agent_id:
        aid = str(agent_id).strip()
        records = [m for m in records
                   if not str(m.get("agent_id") or "").strip()
                   or str(m.get("agent_id")).strip() == aid]
    if include_archive:
        # LS-019（v5.71）：保留缺少 ID 的旧归档记录！
        # 旧实现 `if m.get("id")` 把无 id 的老归档记录整条丢弃——这些是
        # 早期版本写入的历史，静默丢失。现在按 load_all 同款做法合成稳定
        # 内容哈希 id（仅内存内生效，不写回 archive.jsonl）。
        import hashlib as _hashlib
        _raw_archive = load_archive()
        archive = []
        for m in _raw_archive:
            if not isinstance(m, dict):
                continue
            if not m.get("id"):
                _m = dict(m)
                try:
                    _seed = json.dumps({k: _m.get(k) for k in
                                       ("text", "kind", "created", "layer", "gist")},
                                       ensure_ascii=False, sort_keys=True, default=str)
                    _m["id"] = "m_" + _hashlib.sha1(_seed.encode("utf-8")).hexdigest()[:12]
                except Exception:
                    _m["id"] = "m_archive_noid"
                m = _m
            if _channel_visible(m, channel, group_id, user):
                archive.append(m)
        # LS-004（v5.58）：归档召回同样必须执行 agent_id 隔离。
        if agent_id:
            aid = str(agent_id).strip()
            archive = [m for m in archive
                       if not str(m.get("agent_id") or "").strip()
                       or str(m.get("agent_id")).strip() == aid]
        # E-13：归档与现役层同 id 去重——同一记忆既在现役又有归档副本时只计现役一份，
        # 避免重复计分/重复展示。
        seen_ids = {m["id"] for m in records}
        records += [m for m in archive if m["id"] not in seen_ids]
    if target_user:
        records = [m for m in records if str(m.get("user") or "") == str(target_user)]
    # 第四轮#3：项目上下文——同项目记忆加成，不是硬过滤（跨项目的相关结论仍可浮上来，
    # 只是排到同项目之后）。加成幅度对齐 tag/entity 精确命中档（0.12/次，上限 0.25）。
    if project:
        _pj = str(project).strip().lower()
        for m in records:
            mp = str(m.get("project") or "").strip().lower()
            if mp and mp == _pj:
                m["_project_boost"] = 0.25
    # P1-4：当前分支只探一次（带缓存），非 git 目录为 ""，下面整段不生效
    _cur_branch = _git_branch() if _branch_memory_on() else ""
    if not records:
        return []
    now = now_ts()
    q_terms = terms(query)
    # 意图扩展：扩充命中候选词集合，提高模糊召回覆盖率（冲刺 95% 命中率）
    expanded_terms = _expand_query_terms(query, q_terms)
    # IDEA-07 时序推理检索：查询含时间回溯词 → 老记忆获得时序加成（见下方打分循环）
    _TEMPORAL_WORDS = ("上次", "之前", "当时", "历史", "以前", "过去", "记得吗",
                       "上回", "早先", "曾经", "之前说", "上次说", "上次聊", "翻旧账")
    _temporal_query = any(w in query for w in _TEMPORAL_WORDS)
    dense_scores = {}   # P1 Dense 召回结果（id -> cosine）；无 embed 服务/无向量时恒空
    # 无查询词（startup 注入）时不做 mode 裁决：没有词面证据可判断，
    # 后续 dense/关联扩散本就因 q_terms 为空不会触发；这里只定个有效值防 NameError。
    eff_mode = "deep" if mode == "auto" else mode
    # 第一道预筛：带查询词时先做廉价的子串包含测试，只对可能相关的记忆做正则分词与打分。
    # 上万条记忆时这一刀把"全量 terms + 全量 idf"砍成"候选集 terms"；数学上不丢召回
    # （relevance>0 ⇔ 共享 term，而共享 term 必是本文档文本的连续子串）。
    if q_terms:
        cand = []
        # LS2-001（v5.77）：预筛候选集加锁保护，防止并发 save_all 写入时产生半截记录错位
        with _locked(HOME / "hippocampus.jsonl"):
            for m in records:
                h = _hay(m)
                if any(t in h for t in expanded_terms):
                    cand.append(m)
            full_index = {m["id"]: m for m in records}
        records = cand
        # —— mode 自适应裁决（#27）——
        # 短查询（<= 8 个词面 term）且词面候选已足够（>= k 条直接命中）时走 fast：
        # 词面证据已经充足，向量捞回的语义近似多半挤不进 Top-K，不值得付 embedding 调用；
        # 否则（长查询/词面命中稀薄）升 deep，补上 dense/rerank/关联扩散的完整链路。
        # 显式 mode=fast / mode=deep 则跳过裁决，完全按调用方意图执行。
        eff_mode = mode
        if mode == "auto":
            eff_mode = ("fast" if len(q_terms) <= 8 and len(records) >= max(k, 1)
                        else "deep")
        # —— P1-1c Dense 召回：把"词面不重叠但语义相关"的记忆捞回候选集 ——
        # 关键词子串预筛是召回瓶颈：稀疏词面没交集的记忆（"之前那个并发方案"）
        # 会被上面一刀切掉。有 embedding 的记忆与 query 向量算 cosine，Top-N 并回
        # 候选集参与后续打分；未配置 embed 服务/无向量数据/调用失败时
        # dense_scores 为空，行为与纯关键词版本完全一致。
        # mode=fast 时跳过：低延迟模式不付 embedding 调用的延迟（#27）。
        if eff_mode != "fast":
            try:
                dense_scores = _dense_recall(query, full_index, top_n=max(k * 2, 10))
                if dense_scores:
                    have = {m["id"] for m in records}
                    for mid in dense_scores:
                        if mid not in have:
                            records.append(full_index[mid])
            except Exception as e:
                log_event("recall", f"Dense 召回失败，退回纯关键词：{e}", level="warn")
                dense_scores = {}
        if not records:
            # 热集一个候选都没有时，冷集补召分支（下方 avg<0.1）永远到不了——
            # 纯关键词模式下"只有 archive 里有匹配"的查询会整条漏掉。这里先递归
            # 捞一次冷集（补召同款门槛：一次、非隐私场景），捞不着才真的空手而归。
            if (not include_archive and _archive_pass < 1 and q_terms
                    and not target_user):
                try:
                    return recall(query, k, layers, strengthen, include_dust, True,
                                  channel, group_id, user, target_user, asker,
                                  project=project, agent_id=agent_id,
                                  mode=mode, _archive_pass=_archive_pass + 1)
                except Exception as e:
                    log_event("recall", f"冷集兜底（热集空候选）失败：{e}", level="warn")
            return []
    # 无查询词（startup 注入等场景）不构建 terms/idf：relevance 恒为 0，省掉上万条的整库分词
    all_terms = {m["id"]: terms(_hay(m)) for m in records} if q_terms else {}
    idf = build_idf(list(all_terms.values())) if q_terms else {}

    scored = []
    _dropped_persona = 0
    # —— persona core 关键词：永久规则加权——
    # persona.traits 里每条 trait 的 name（如"专注"、"耐心"）+ drives 的 key，
    # 形成一个"核心规则关键词集"。记忆 tags/entities/kind 命中这些关键词时，
    # 追加 (1 + w.core_bias) 加权，让核心规则不被临时记录挤下去。
    # 懒加载：只读 persona.json 的 traits keys 和 drives keys，不做深拷贝。
    try:
        _p = load_persona()
        _core_terms = set()
        for t in (_p.get("traits") or {}).keys():
            _core_terms.add(str(t).lower())
        for d in (_p.get("drives") or {}).keys():
            _core_terms.add(str(d).lower())
        for e in (_p.get("identity") or {}).values():
            if e and isinstance(e, str):
                _core_terms.add(e.lower())
        # 底线/价值观/关系等 persona 顶层字段
        for key in ("values", "likes", "dislikes"):
            for v in (_p.get(key) or []) if isinstance(_p.get(key), list) else []:
                if v and isinstance(v, str):
                    _core_terms.add(v.lower())
        _has_core_bias = bool(_core_terms) and w.get("core_bias", 0) > 0
    except Exception:
        _core_terms = set()
        _has_core_bias = False

    # 首因效应：同一片记忆里最早留下的印象占权更高（第一次的印象比后来补的更深）
    oldest = max((now - _num(m.get("created"), now) for m in records), default=0)
    # §2 do-now #3（BM25）：长度归一要用到平均文档长度——取本次候选集的词数均值。
    # 拿不到具体数时传 None，relevance 会自动退回按单文档长度归一（不报错）。
    try:
        # LS2-004（v5.92）：avgdl 全局落盘优先——save_all 时把候选集词数均值
        # 写入 _meta.json 的 global_avgdl；召回时优先读全局值（大库更稳定），
        # 读不到再退回本次候选集临时计算。
        _lens = [len(t) for t in all_terms.values() if t]
        _avgdl = (sum(_lens) / len(_lens)) if _lens else None
        try:
            _meta_p = HOME / "_meta.json"
            if _meta_p.exists():
                _g = _slurp_json(_meta_p, {}).get("global_avgdl")
                if _g and 10 < float(_g) < 100000:
                    _avgdl = float(_g)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    except Exception:
        _avgdl = None
    # §2 do-later #1（RRF）：配了 embed 之后，两路分数量纲不可比（cosine 0.7~0.9 vs
    # 词法 0.1~0.4）。原来 `rel = max(rel, dense)` 让向量单方面压过词法，**精确关键词命中
    # 被语义近邻淹没**。有向量分时改用**名次融合**（Reciprocal Rank Fusion, k=60）：
    # 只看两路各自的名次、不看绝对分，量纲问题自然消失。
    # 没有向量分（未配 embed）时保持原词法余弦，行为完全不变。
    # LS2-009（v5.77）：暴露可配 rrf_k 参数（默认 60.0），支持精细调节排名融合
    _rrf_k = float(_cfg_num(cfg, "rrf_k", 60.0, float))
    _lex_rank: dict = {}
    _dense_rank: dict = {}
    _rrf_max = 1.0
    # 默认开启 RRF (Reciprocal Rank Fusion)：消除词法分与向量分的量纲失真
    _use_rrf = bool(dense_scores) and bool(cfg.get("rrf_fusion", True))
    if _use_rrf:
        _lex_scored = {}
        for m in records:
            try:
                _lr = relevance(q_terms, all_terms[m["id"]], idf, _avgdl) if q_terms else 0.0
            except Exception:
                _lr = 0.0
            if _lr > 0:
                _lex_scored[m["id"]] = _lr
        for i, (mid, _v) in enumerate(sorted(_lex_scored.items(), key=lambda kv: -kv[1])):
            _lex_rank[mid] = i
        for i, (mid, _v) in enumerate(sorted(dense_scores.items(), key=lambda kv: -kv[1])):
            if _v and _v > 0:
                _dense_rank[mid] = i
        _rrf_max = (1.0 / (_rrf_k + 0.0)) * (1.0 + (1.0 if _dense_rank else 0.0))

    def _fuse_rel(mid: str, lex_rel: float) -> float:
        if not _use_rrf:
            return lex_rel
        if mid not in _lex_rank and mid not in _dense_rank:
            return 0.0
        _r = 0.0
        if mid in _lex_rank:
            _r += 1.0 / (_rrf_k + _lex_rank[mid])
        if mid in _dense_rank:
            _r += 1.0 / (_rrf_k + _dense_rank[mid])
        return min(1.0, _r / _rrf_max) if _rrf_max else 0.0

    # §2 do-later #48（亲和度漂移，opt-in）：人格变了，检索排序自然跟着变。
    # 近似做法：记忆的 tags/entities 命中当前人格 traits 越多的，给一点亲和加成。
    # 默认关闭——它改的是召回秩序，属调优项（和 RRF/MMR 同一理由）。
    _aff_on = bool(cfg.get("affinity_drift"))
    _ptraits = set()
    if _aff_on:
        try:
            _ptraits = {str(k) for k in ((load_persona() or {}).get("traits") or {})}
        except Exception:
            _ptraits = set()

    for m in records:
        # LS3-197（v6.29.0）：_ds 每轮都先置 None。
        # 原来它只在 _use_rrf 为假的分支里赋值，但下面 L3295 无条件读它——
        # 一旦 _use_rrf 为真（启用向量/重排），第一次迭代就 UnboundLocalError，
        # recall 直接崩。这是个潜伏的崩溃点，靠"平时走的是 else 分支"才没暴露。
        _ds = None
        rel = relevance(expanded_terms, all_terms[m["id"]], idf, _avgdl) if expanded_terms else 0.0
        # 有向量分时用 RRF 名次融合（替代原来的 max 抢占）；否则保持纯词法分
        if _use_rrf:
            rel = _fuse_rel(m["id"], rel)
        else:
            _ds = dense_scores.get(m["id"]) if dense_scores else None
            if _ds is not None and _ds > rel:
                rel = _ds
        rec = retention(m, now)
        imp = _num(m.get("importance"), 0.5)
        score = w["relevance"] * rel + w["recency"] * rec + w["importance"] * imp
        if _aff_on and _ptraits:
            try:
                _hit = {str(t) for t in (m.get("tags") or [])} | {str(e) for e in (m.get("entities") or [])}
                _aff = len(_hit & _ptraits) / max(1, len(_ptraits))
                if _aff:
                    score *= (1.0 + 0.15 * _aff)   # 最多 +15%，属"轻微偏好"，不抢相关性
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        # §2 do-later（ACT-R 基础激活）：让**频次**参与决策，但权重刻意很小——
        # 它的作用是"同样相关、同样新鲜时，想过 5 次的比想过 1 次的略靠前"，
        # 不是让高频记忆霸榜（那会把注入包塞满老生常谈）。
        try:
            _act = actr_base_level(m, now)
            if _act:
                score += min(0.08, 0.05 * _act)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        # 首因：最早创建的那批（年龄接近最大）给一点额外权重
        age = now - _num(m.get("created"), now)
        if oldest > 0 and age >= oldest * 0.85:
            score += w.get("primacy", 0.03)
        # 标签/实体精确命中，显著加分
        hits = 0
        if query:
            q_low = query.lower()
            hits += sum(1 for t in m.get("tags", []) if str(t).lower() in q_low)
            hits += sum(1 for e in m.get("entities", []) if str(e).lower() in q_low)
        score += min(0.30, 0.12 * hits)
        # 第四轮#3：同项目记忆加成（recall(project=...) 时生效）
        if project and m.pop("_project_boost", None):
            score += 0.25
        # 群规（SocialMemBench）：本群的 norm 类记忆在群聊召回里优先命中——
        # 群体规范是硬约束，比普通记忆/项目记忆都该先被看到。个人例外
        # （带 user 的 preference）由 _channel_visible 保证只本人可见，两者不冲突；
        # 展示层再标注"个人习惯优先于群规"，让模型知道覆盖关系。
        if group_id and str(m.get("kind") or "") == "norm" \
                and str(m.get("group_id") or "") == str(group_id):
            score += 0.30
        # —— persona core 加权——
        # 记忆 kind=identity 或 tags/entities/kind 命中 persona 核心关键词时，
        # 追加 core_bias 比例加权；identity 是核心身份类，权重更高一点。
        if _has_core_bias:
            m_tags = set(str(t).lower() for t in (m.get("tags") or []))
            m_ents = set(str(e).lower() for e in (m.get("entities") or []))
            m_kind = str(m.get("kind") or "").lower()
            hits_core = m_tags & _core_terms or m_ents & _core_terms
            if m_kind in ("identity", "preference") or hits_core:
                boost = 1.0 + (w.get("core_bias", 0.20) * (1.5 if m_kind == "identity" else 1.0))
                score *= boost
        # —— 模块4：独立感情状态机 (A/T/C) 记忆索引加权 ——
        # 亲和高(A)优先调取正向经历与情感记忆；冲突态(C=1)优先调取过往共识与确凿事实，避免激化
        try:
            import emotion as _emo
            _aff = _emo.affection_state(now)
            _c = _aff.get("conflict", False)
            _a = _aff.get("affinity", 60.0)
            if _c:
                # 冲突态：加权共识事实与规则，降权主观猜测
                if m.get("kind") in ("fact", "preference", "rule") or not m.get("emotion"):
                    score *= 1.15
            elif _a >= 75:
                # 高亲和态：加权共鸣记忆与带正面情绪的记忆
                if m.get("emotion") or m.get("kind") in ("episode", "insight"):
                    score *= 1.10
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

        # —— 永久记忆：不再做"时间半衰"压分——
        # 原 score *= max(0.5, 0.5 ** (age_days / 30.0)) 让 3 个月前的核心偏好被压到
        # 50%，每月衰减、没有底板。永久记忆的"这件事本身过去多久"不该直接压分：
        # 语义匹配、重要性、重要标签命中、persona core 加权——这几样足够。
        # 原 age_boost 字段保留在 debug 里，但不再参与乘法压分。
        age_days = (now - _num(m.get("created"), now)) / DAY

        # IDEA-07 时序推理检索：
        # LS2-018（v5.80）：时序推理检索 _temporal_boost 支持相对年份换算！
        _temporal_boost = 0.0
        if rel > 0.02 and _temporal_query and age_days > 2:
            _temporal_boost = min(0.10, 0.03 * (age_days / 7.0))
            _target_years_ago = None
            if "去年" in query: _target_years_ago = 1
            elif "前年" in query: _target_years_ago = 2
            elif "大前年" in query: _target_years_ago = 3
            if _target_years_ago is not None:
                mem_years_ago = round(age_days / 365.0)
                if mem_years_ago == _target_years_ago:
                    _temporal_boost += 0.15
            score += _temporal_boost

        # （以上保留 age_days 只是给下方 age_boost debug 用，不乘进 score）
        # P2-3 情绪权重：被"有分量的负面情绪"牵动过的记忆，按影响均值给 importance 加成
        # （老记忆没有该字段 → 加成 0，行为完全不变）。
        _emo = _emo_boost_of(m)
        if _emo > 0:
            score *= (1.0 + _emo)
        # P1-4 分支感知：跨分支记忆降权 50%（不硬过滤——别的分支的结论仍可能有用，
        # 只是排在当前分支之后）。两边都有分支才比，任一侧为空就不动。
        if _cur_branch:
            _mb = str(m.get("branch") or "")
            if _mb and _mb != _cur_branch:
                score *= 0.5
        _parts = {"relevance": round(rel, 3), "recency": round(rec, 3),
                  "importance": imp, "hits": hits,
                  "age_boost": 1.0}
        # LS3-143（v6.23.1）：二阶记忆加权——反思/蒸馏产物压了多条记忆的共性，
        # 信息密度高于单条原文，与原文同权会被"具体琐事"淹没。
        # 注意必须放在 _parts 建好之后，否则引用未定义变量。
        if is_second_order(m):
            _rb = 1.15
            _cv = (cfg or {}).get("reflection_boost")
            if isinstance(_cv, (int, float)) and _cv > 0:
                _rb = float(_cv)
            score *= _rb
            _parts["reflection"] = round(_rb, 3)
        if _temporal_boost:
            _parts["temporal"] = round(_temporal_boost, 3)   # IDEA-07 透明化：时序回溯加成
        if _ds is not None:
            _parts["dense"] = round(_ds, 3)   # 透明化：这条是向量语义捞回来的
        # 记忆投递策略（#44/#47/#50）：人格池默认不进任务上下文；触发/钩子命中才加权。
        # 只读判断、纯函数；出任何问题都放行（fail-open），绝不因为策略把召回搞崩。
        try:
            import delivery as _dlv
            _keep, _fac, _why = _dlv.decide(m, set(q_terms or ()), query, cfg)
            if not _keep:
                _dropped_persona += 1
                continue
            if _fac != 1.0:
                score *= _fac
                _parts['delivery'] = _why
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        scored.append([m, score, _parts])

    # 情绪一致性提取（mood-congruent recall）：心情会偏向勾起同调性的记忆
    # ——难过时更容易想起难过的事，开心时更容易想起开心的事（Bower 1981）。
    mv = mood_now().get("valence", 0.0)
    if abs(mv) >= 0.2:
        for item in scored:
            e = item[0].get("emotion")
            if e and e in EMOTIONS:
                if _emotion_coord(e)[0] * mv > 0:
                    item[1] += 0.06

    # 有查询词时，只保留真正沾边的记忆（否则会污染注入包）
    if q_terms:
        scored = [x for x in scored if x[2]["relevance"] > 0.02 or x[2]["hits"] > 0]

    scored.sort(key=lambda x: x[1], reverse=True)
    top = scored[: max(k, 1)]

    # 联想扩散：与已选记忆共享实体/标签的获得小幅加成（像海马回放带动关联）
    top_ids = {x[0]["id"] for x in top}
    chosen_entities = set()
    chosen_tags = set()
    for m, _, _ in top:
        chosen_entities.update(m.get("entities", []))
        chosen_tags.update(m.get("tags", []))
    for item in scored[len(top):]:
        m = item[0]
        overlap = len(set(m.get("entities", [])) & chosen_entities) + 0.5 * len(set(m.get("tags", [])) & chosen_tags)
        if overlap >= 1:
            item[1] += min(0.10, 0.04 * overlap)

    # IDEA-06 多信号融合·实体链接跨记忆加权：查询词直接命中某实体、且该实体
    # 出现在多条记忆里时，命中该实体的记忆获得"实体中心性"加成——
    # 一个被反复提及的实体是记忆网络枢纽，提及它的记忆彼此更相关。
    # 三路融合语义：本加分与词面（BM25）、关联边扩散并行，最终线性合并。
    if q_terms:
        _q_low = {q.strip().lower() for q in q_terms}
        _ent_central: dict = {}
        for m, _, dbg in scored:
            for e in (m.get("entities") or []):
                _e = str(e).strip().lower()
                if _e in _q_low:
                    _ent_central[_e] = _ent_central.get(_e, 0) + 1
        if _ent_central:
            for item in scored:
                m = item[0]
                boost = 0.0
                for e in (m.get("entities") or []):
                    if str(e).strip().lower() in _ent_central:
                        # 实体出现次数越多（枢纽性越强），提及它的记忆加成越高，封顶 0.08
                        boost += min(0.08, 0.02 * _ent_central[str(e).strip().lower()])
                if boost:
                    item[1] += boost

    # 显式联想：记忆之间已有的关联边把邻居也带起来（"提到 A 就想起 B"）
    # mode=fast 跳过关联扩散：低延迟模式只认词面直接命中（#27）。
    if (not READONLY or _assoc_file().exists()) and eff_mode != "fast":
        # 优化（2026-11-30）：load_assoc 提到循环外，且把待加分项索引化
        # 避免在 assoc 循环里套 O(n) 的 ID 查找。
        _rest_map = {x[0]["id"]: x for x in scored[len(top):]}
        for r in load_assoc():
            sid, did = r.get("src"), r.get("dst")
            target_id = None
            if sid in top_ids and did in _rest_map:
                target_id = did
            elif did in top_ids and sid in _rest_map:
                target_id = sid
            
            if target_id:
                w = _num(r.get("weight"), 1)
                _rest_map[target_id][1] += min(0.12, 0.04 * w)

    scored.sort(key=lambda x: x[1], reverse=True)

    # —— P1-2 rerank 可插拔：粗排 Top-N 交外部 reranker 精排 ——
    # 配了 rerank.url 才调用；未配置/失败/返回为空都保持加权合并原顺序。
    # 重排语义：reranker 返回的索引序作为新顺序，没返回的条目按原加权序跟在后面，
    # 绝不丢条——精排只影响顺序，不影响召回集合。
    if q_terms and len(scored) > 1 and eff_mode != "fast":
        try:
            _n = min(len(scored), max(k * 3, 10))
            _head = scored[:_n]
            _pairs = rerank_docs(
                query,
                [str(x[0].get("text") or x[0].get("gist") or "") for x in _head],
                top_n=_n)
            if _pairs:
                _used = {i for i, _ in _pairs}
                scored = ([_head[i] for i, _ in _pairs]
                          + [x for j, x in enumerate(_head) if j not in _used]
                          + scored[_n:])
        except Exception as e:
            log_event("recall", f"rerank 精排失败，保持加权序：{e}", level="warn")

    result = scored[: max(k, 1)]

    # —— 永久记忆：热集空了自动捞冷集（archive）——
    # 如果热集 Top-K 的均分普遍很低（relevance/importance 都没沾边），说明当前
    # 会话窗口里根本没有相关记录——但 archive 里可能躺着很久以前的、永久保存
    # 的、语义完全正确的旧记忆。自动补召 1 次，不递归。
    if (not include_archive and _archive_pass < 1 and result and q_terms
            and not target_user):          # 隐私/通道过滤的场景不走自动补召，留给显式开关
        avg = sum(x[1] for x in result) / max(1, len(result))
        if avg < 0.10:                      # 热集里 Top-K 均分 < 0.1，普遍没沾边
            try:
                return recall(query, k, layers, strengthen, include_dust, True,
                              channel, group_id, user, target_user, asker,
                              project=project, agent_id=agent_id,
                              mode=mode, _archive_pass=_archive_pass + 1)
            except Exception as e:
                log_event("recall", f"冷集自动补召失败：{e}", level="warn")

    # 沿 links 显式联想扩散一跳：命中的记忆通过 relink/裁决挂上的关联边，
    # 把直接邻居追加成"关联记忆"（linked: true），上限 5 条。
    # RET-01: 时序因果链路追溯（Causality Chain Trace）
    # 当关联边或记忆显式包含 causes / leads_to / solved_by 等前因后果时，给邻居注入 causality 标记
    if result:
        # LS3-144（v6.21.1）：多跳扩散参数。默认 hops=1/hop_max=5 —— 与改造前完全一致。
        _hp = {}
        try:
            _hp = (cfg or {}).get("recall_hops") or {}
        except Exception:
            _hp = {}
        try:
            _hops = max(1, int(_hp.get("hops", 1)))
        except (TypeError, ValueError):
            _hops = 1
        try:
            _hop_max = max(0, int(_hp.get("hop_max", 5)))
        except (TypeError, ValueError):
            _hop_max = 5
        try:
            _hop_decay = float(_hp.get("hop_decay", 0.6))
        except (TypeError, ValueError):
            _hop_decay = 0.6
        if not (0.0 < _hop_decay <= 1.0):
            _hop_decay = 0.6
        direct_ids = {m["id"] for m, _, _ in result}
        linked_out, seen = [], set(direct_ids)
        id_map = full_index if (q_terms and full_index) else {m["id"]: m for m in records}
        # 建立因果边映射
        causal_edges = {}
        try:
            for ed in load_assoc():
                rel_type = str(ed.get("rel") or ed.get("type") or "").lower()
                if any(k in rel_type for k in ("cause", "lead", "solve", "because", "result", "因果", "导致", "解决")):
                    s, d = ed.get("src"), ed.get("dst")
                    if s and d:
                        causal_edges[(s, d)] = rel_type
                        causal_edges[(d, s)] = rel_type
        except Exception:
            causal_edges = {}

        # LS3-144（v6.21.1）：BFS 多跳扩散。hops=1 时与原逻辑等价。
        _frontier = [m for m, _, _ in result]
        for _depth in range(1, _hops + 1):
            _next = []
            for _src in _frontier:
                for _nid in (_src.get("links") or []):
                    if _nid in seen:
                        continue
                    _nb = id_map.get(_nid)
                    if _nb is None:
                        continue
                    seen.add(_nid)
                    _nb = dict(_nb)
                    _nb["linked"] = True
                    _nb["hop"] = _depth
                    # 深度惩罚：第一跳是 1.0（保持原行为），之后每跳乘 hop_decay
                    _nb["hop_weight"] = 1.0 if _depth == 1 else (_hop_decay ** (_depth - 1))
                    _c_rel = causal_edges.get((_src["id"], _nid))
                    if _c_rel:
                        _nb["causality"] = _c_rel
                    linked_out.append(_nb)
                    _next.append(_nb)
                    if len(linked_out) >= _hop_max:
                        break
                if len(linked_out) >= _hop_max:
                    break
            if len(linked_out) >= _hop_max or not _next:
                break
            _frontier = _next
        if linked_out:
            result = result + [
                (m, 0.0, {"linked": True, "causality": m.get("causality"),
                             "hop": m.get("hop"), "hop_weight": m.get("hop_weight")})
                for m in linked_out
        ]

    # LS3-155（v6.23.1）：跨项目引用双向解引用。
    # 命中任一端时，把另一端作为关联记忆带出来（标 cross_ref=True）——
    # 这样"项目 A 的结论依赖项目 B 的那条证据"在召回时能一起看到。
    if result and not _archive_pass:
        try:
            _hit_ids = {m["id"] for m, _, _ in result}
            # LS3-155：必须用**全库**建索引——records 在中途已被裁剪成"参与本次打分的
            # 子集"，被引用的另一端往往不在其中（所以之前一直解引用不出来）。
            try:
                _all_for_xref = load_all()
            except Exception:
                _all_for_xref = records
            _id_map = {m["id"]: m for m in _all_for_xref if m.get("id")}
            # 反向索引：谁引用了我
            _cited_by = {}
            for _m in _all_for_xref:
                for _t in (_m.get("cross_refs") or []):
                    _cited_by.setdefault(str(_t), []).append(_m.get("id"))
            _xr_out = []
            for _m, _s, _p in result:
                # ① 我引用的
                for _rid in (_m.get("cross_refs") or []):
                    if _rid in _hit_ids:
                        # LS3-155：两端都命中时不清空信息——标注这层引用关系，
                        # 免得用户看不出"这两条之间有跨项目依赖"。
                        _p["cross_ref_linked"] = _rid
                        continue
                    _tgt = _id_map.get(_rid) or _id_map.get(str(_rid))
                    if _tgt is None:
                        continue
                    _x = dict(_tgt)
                    _x["cross_ref"] = True
                    _x["cross_ref_from"] = _m.get("id")
                    _xr_out.append(_x)
                    _hit_ids.add(_rid)
                # ② 引用我的
                for _sid in (_cited_by.get(_m.get("id"), [])[:3]):
                    if not _sid:
                        continue
                    if _sid in _hit_ids:
                        _p["cross_cited_by"] = _sid
                        continue
                    _src = _id_map.get(_sid)
                    if _src is None:
                        continue
                    _x = dict(_src)
                    _x["cross_ref"] = True
                    _x["cross_ref_to"] = _m.get("id")
                    _xr_out.append(_x)
                    _hit_ids.add(_sid)
            if _xr_out:
                result = result + [
                    (m, 0.0, {"cross_ref": True,
                              "from": m.get("cross_ref_from"),
                              "to": m.get("cross_ref_to")})
                    for m in _xr_out[:5]
                ]
        except Exception as _e:
            log_event("memory", f"cross_refs 解引用失败（不影响主召回）：{_e}", level="warn")

    # 侧抑制去冗余（lateral inhibition）：近似重复的痕迹只留最强一条。
    # 大脑不会同时点亮两份"同一件事"，弱的那份被压下去。
    # 判重两种：字面高度重合，或一句是另一句的子串（同一件事的详略两版）。
    if len(result) > 1:
        kept, kept_terms, kept_texts = [], [], []
        for item in result:
            m = item[0]
            t = all_terms.get(m["id"]) or terms(m.get("text", ""))
            txt = (m.get("text") or "").strip()
            # LS2-024（v5.80）：侧抑制去冗余阈值自适应——短文本阈值下调防漏抑制，长文本保持 0.85
            _jacc_th = 0.70 if len(txt) < 30 else 0.85
            dup = any(jaccard(t, kt) >= _jacc_th for kt in kept_terms)
            if not dup and txt:
                for ot in kept_texts:
                    a, b = (txt, ot) if len(txt) <= len(ot) else (ot, txt)
                    _contain_th = 0.50 if len(a) < 30 else 0.60
                    if a and a in b and len(a) >= _contain_th * len(b):
                        dup = True
                        break
            if dup:
                continue
            kept.append(item)
            kept_terms.append(t)
            kept_texts.append(txt)
        result = kept

    # §2 do-later #2（MMR）：侧抑制只砍 jaccard≥0.85 的近重复；**0.6~0.85 的
    # "同一件事换个说法"仍会占满 800 token 注入预算**。这里对已选结果做一次
    # 最大边际相关重排：MMR = λ·score归一 − (1−λ)·与已选的最大 jaccard。
    # λ 取 config `mmr_lambda`（默认 0.75：偏相关性，但明显罚重复）。
    if len(result) > 2 and q_terms and cfg.get("mmr_diversity"):
        try:
            _lam = _cfg_num(cfg, "mmr_lambda", 0.75, float)
            _lam = min(1.0, max(0.0, _lam if _lam is not None else 0.75))
            _smax = max((x[1] for x in result), default=0.0) or 1.0
            _tmap = {m["id"]: (all_terms.get(m["id"]) or terms(m.get("text", "")))
                     for m, _s, _p in result}
            _pool, _picked = list(result), []
            while _pool:
                _best, _best_v = None, None
                for _it in _pool:
                    _t = _tmap[_it[0]["id"]]
                    _sim = max((jaccard(_t, _tmap[p[0]["id"]]) for p in _picked),
                               default=0.0)
                    _v = _lam * (_it[1] / _smax) - (1.0 - _lam) * _sim
                    if _best_v is None or _v > _best_v:
                        _best, _best_v = _it, _v
                _pool.remove(_best)
                _picked.append(_best)
            result = _picked
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    # 错卦（v5.1）：标注"查询方向"与"记忆极性"的冲突。
    # 只在**方向相反**时打标（查询肯定↔记忆禁止，或反之），一致时不打扰。
    try:
        _qp = _polarity_of(query)
        if _qp:
            for _m, _s, _p in result:
                _mp = _memory_polarity(_m)
                if _mp and _mp != _qp and isinstance(_p, dict):
                    _p["polarity"] = _mp
                    _p["polarity_conflict"] = True
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    if strengthen and not READONLY:
        touched = [m for m, _, _ in result]
        for m in touched:
            ac = int(_num(m.get("access_count"), 0))
            first = ac == 0
            m["access_count"] = ac + 1
            # 首次提取巩固更强：头一回想起来的事，印记打得比反复想起更深
            # （首因效应 + 首次测试效应：第一次回忆本身就是一次强巩固）
            # linked 项是"顺带想起"，巩固倍率低一档（1.2 / 1.1）
            #
            # §2 do-now #2：倍率不再固定，按 **retrievability** 缩放（FSRS 式）。
            # 原来固定 ×2.6/×1.8，连刷 10 次和隔 30 天想起一次奖励相同——间隔效应被抹平，
            # Ebbinghaus 曲线只用了后半条：编码期反复触碰的过度加固（挤占注入），
            # 久别重逢的得不到强化。改成 mult = base × (1 + g·(1-R))：
            #   R→1（刚见过）只按基础倍率；R→0（快忘了）加成最大。
            _R = 0.0
            try:
                _R = float(retention(m, now))
            except Exception:
                _R = 0.0
            _R = min(1.0, max(0.0, _R))
            if m.get("linked"):
                _base = 1.2 if first else 1.1
                _g = STRENGTHEN_GAIN_LINKED
            else:
                _base = 2.6 if first else 1.8
                _g = STRENGTHEN_GAIN_FIRST if first else STRENGTHEN_GAIN_REPEAT
            mult = _base * (1.0 + _g * (1.0 - _R))
            mult = min(STRENGTHEN_MULT_MAX, max(1.0, mult))
            m["stability"] = min(MAX_STABILITY, _num(m.get("stability"), DEFAULT_STABILITY) * mult + 4 * HOUR)
            m["last_access"] = now
            # detail 的落盘交给 _strengthen_write 在锁内以盘上现值重算巩固
            # （见 core._strengthen_write），这里只改内存快照供本次展示用。
            m["detail"] = min(1.0, _num(m.get("detail"), 1.0) * 0.9 + 0.1)
        # 只写回被"想起"的这条，别把没加载进来的层（如 dust）覆盖清空；没想起就不动盘
        # 定向写回：只重写命中记忆所在层，避免整库覆写（上万条时省掉大头 I/O）
        if touched:
            _strengthen_write(touched)

    # —— 回忆牵动六欲：真想起点什么了，求知欲得到一点满足（自动微调，冷却节流）——
    # 只在有查询词且确实命中时触发，startup 注入（无 query）不算"回忆"。
    if q_terms and result and not READONLY:
        try:
            desire_nudge({"求知欲": 3.0})   # v3.68：1.5 → 3.0
        except Exception:
            pass          # 锦上添花，失败不影响回忆本身
    # —— mode=deep 冲突提示（#27）：命中记忆带未裁决冲突时在 parts 里提醒 ——
    # fast/auto 付不起 detect 级别的额外注意力，只有 deep（重要回忆/做梦整理）给提示。
    if eff_mode == "deep" and result:
        for m, _, parts in result:
            if m.get("conflict_flag") or m.get("conflicts"):
                parts["conflict_hint"] = ("该记忆存在未裁决的冲突说法（conflict_flag/conflicts），"
                                          "旧说法可能已过时——brain.py detect-conflicts 查看")
    # 实际生效模式写进每条 parts：调用方/前端可透传展示，不用猜到底走了哪条路
    for m, s, parts in result:
        parts["mode"] = eff_mode
    # #46 Memex 解引用（可选）：带证据指针的命中自动附最多 2 条证据原文，
    # 让"概括 → 细节"两级可导航；失败/无指针静默降级，不影响召回主链路。
    if with_evidence and result:
        for m, s, parts in result:
            ev_ids = [str(x) for x in (m.get("evidence_ids") or []) if str(x).strip()]
            if not ev_ids:
                continue
            try:
                ev = dereference(m["id"], channel=channel, group_id=group_id, user=user, target_user=target_user, asker=asker)[:2]
                if ev:
                    parts["evidence"] = [{"id": e["id"], "text": (e.get("text") or "")[:300]}
                                         for e in ev]
            except Exception as e:
                log_event("recall", f"证据解引用失败（{m.get('id')}）：{e}", level="warn")
                # LS2-005（v5.77）：自动清理孤儿证据引用，避免反复报错
                if "找不到" in str(e) or "not found" in str(e).lower():
                    m["evidence_ids"] = [eid for eid in m.get("evidence_ids", []) if eid != str(e).split("：")[-1].strip()]
    return [(m, round(s, 4), parts) for m, s, parts in result]


def balance_memory_layers(max_hippo: int = 200) -> int:
    """LS2-017（v5.80）：海马体与皮层行数自平衡守卫！
    海马体超过 max_hippo 且积压较多时，自动将高频访问/高稳定度的成熟记忆提拔进 cortex，
    保持两层行数结构自平衡，避免海马体无限膨胀。返回提拔条数。"""
    if READONLY:
        return 0
    now = now_ts()
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        hippo = [m for m in records if m.get("layer") == "hippo" and not m.get("pinned")]
        if len(hippo) <= max_hippo:
            return 0
        promoted = 0
        for m in hippo:
            acc = int(m.get("access_count", 0) or 0)
            age_d = (now - _num(m.get("created"), now)) / DAY
            if acc >= 2 or (age_d >= 3.0 and _num(m.get("importance"), 0.5) >= 0.6):
                m["layer"] = "cortex"
                m["consolidated"] = True
                promoted += 1
                if len(hippo) - promoted <= max_hippo:
                    break
        if promoted:
            save_all(records)
            log_event("memory", f"行数平衡守卫提拔 {promoted} 条海马体记忆至皮层（余 {len(hippo)-promoted} 条）")
    return promoted

def recent(k: int = 6, layers: tuple = ("hippo", "cortex")) -> list:
    records = [m for m in load_all() if m.get("layer") in layers]
    records.sort(key=lambda m: _num(m.get("created"), 0), reverse=True)
    return records[:k]


def forget(memory_id: str) -> bool:
    """把一条记忆移入淡忘层（dust）。

    **置顶（pinned）记忆拒绝**：与 `set_memory_review(discard)`、
    `apply_dream(forget)` 同一道防线——那两处都硬拒置顶记忆
    （"用户置顶的不参与淡忘"），但 forget 原来不看 pinned，
    于是置顶记忆可被一条命令/一次误点移入淡忘区（审计 memory.py:2602）。
    口径不一致本身就是 bug：用户以为置顶锁住了，实际没锁。
    """
    # 读-改-写整体加锁：forget 用的是 save_all 整库快照覆写，
    # 不加锁会把锁外并发写入的新记忆一起丢回旧状态。
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        for m in records:
            if m.get("id") == memory_id and m.get("layer") != "dust":
                if m.get("pinned"):
                    raise ValueError(
                        "这条记忆是用户置顶的，不能移入淡忘区。"
                        "如确需淡忘，先取消置顶（或手动处理）。")
                m["layer"] = "dust"
                m["forgotten_at"] = now_ts()
                m["detail"] = round(max(0.15, _num(m.get("detail"), 1.0) * 0.5), 2)
                save_all(records)
                audit_log("user", "forget", memory_id, "记忆移入淡忘区")
                return True
    return False


# ---------------------------------------------------------------- #34 物理删除（多重确认）
# 设计：物理销毁与逻辑删除（forget→dust）分离。物理删除必须同时满足两道闸：
#   1. 目标已在 dust 层且 forgotten_at 距今 ≥ 7 天（先逻辑删除冷静期，避免冲动）；
#   2. 调用方显式传入 confirm_token == id 前 8 位（手输确认，防 AI 误调/脚本误跑）。
# 删除时同步切断 assoc.jsonl 里指向该 id 的关联边，archive 层若有副本也一并清掉。
# 任何一道闸不满足都抛 ValueError，不动数据。

_PURGE_COOLDOWN_DAYS = 7


# ---------------------------------------------------------------- 软删除台账
# purge 是唯一会**物理删除**记忆的操作。删之前把整条记录留一份到 trash.jsonl，
# 于是"真删了"仍然可恢复——比整库备份便宜得多（一条几十到几百字节）。
_LEDGER_FILE = "trash.jsonl"


def _ledger_path():
    return HOME / _LEDGER_FILE


def _ledger_add_strict(record: dict, reason: str = "purge") -> bool:
    """LS-016: 把一条记录追加进软删除台账，返回是否成功。"""
    try:
        row = dict(record)
        row["deleted_at"] = now_ts()
        row["deleted_layer"] = record.get("layer") or ""
        row["delete_reason"] = reason
        with _locked(_ledger_path()):
            with _ledger_path().open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception as exc:
        log_event("purge", f"软删除台账严格写入失败：{exc}", level="error")
        return False


def _ledger_add(record: dict, reason: str = "purge") -> None:
    """把一条记录追加进软删除台账（调用方负责持锁）。失败不阻断删除主流程。"""
    _ledger_add_strict(record, reason)
def trash_list(limit: int = 50) -> list:
    """看软删除台账里有什么（最近优先）。"""
    rows = []
    p_ = _ledger_path()
    if not p_.is_file():
        return rows
    try:
        for line in p_.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                continue
    except OSError:
        return rows
    rows.sort(key=lambda r: _num(r.get("deleted_at"), 0), reverse=True)
    return rows[:limit]


def trash_restore(memory_id: str) -> dict:
    """从软删除台账把一条记忆恢复到热层。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法恢复。")
    p_ = _ledger_path()
    if not p_.is_file():
        raise ValueError("软删除台账是空的，没有可恢复的记录")
    keep, target = [], None
    for line in p_.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            keep.append(line)
            continue
        if row.get("id") == memory_id:
            # LS-021（v5.71）：台账恢复应选取最新版本！
            # 同一记忆可能被删除多次（删→复存→再删），台账里有多条同 id 记录。
            # 旧实现取文件里的第一条（可能是最旧版本），恢复回的是过期内容。
            # 现在按 deleted_at 比较，始终保留时间戳最新的那条。
            if (target is None
                    or _num(row.get("deleted_at"), 0) > _num(target.get("deleted_at"), 0)):
                # 之前选中的旧版本行要留在台账里（其他 restore 仍可能需要）
                if target is not None:
                    keep.append(json.dumps(target, ensure_ascii=False))
                target = row
            else:
                keep.append(line)
        else:
            keep.append(line)
    if target is None:
        raise ValueError(f"台账里没有这条记忆：{memory_id}")
    rec = {k: v for k, v in target.items()
           if k not in ("deleted_at", "deleted_layer", "delete_reason")}
    # 层名必须用规范值 "hippo"（save_all 的 groups 就认 hippo/cortex/dust）：
    # 写成 "hippocampus" 会被 save_all 当未知层兜底进 hippo 组，但记录自带的
    # layer 字段仍是错值，recall 按层过滤时认不出它（实测"恢复后搜不到"）。
    rec["layer"] = "hippo"
    rec["restored_at"] = now_ts()
    rec.pop("forgotten_at", None)
    rec.pop("archived_at", None)
    with _locked(HOME / "hippocampus.jsonl"):
        # load_all() 是**跨层合并**的；必须用 save_all()（按 layer 分写回各层文件），
        # 不能用 write_jsonl 只写 hippocampus —— 否则 cortex/dust 的记录会被
        # 整批灌进 hippocampus.jsonl，分层被破坏。
        #
        # 注意：Windows 文件系统上，save_all/core.write_jsonl 的 os.replace 后
        # 紧接着 read_text 可能读到旧缓存内容（write-behind cache），存在 ~1-5ms
        # 的竞态窗口。这里用 2 次重试兜底：第一次查到 → sleep 50ms → 再读一次。
        import time as _time
        records = load_all()
        if any(m.get("id") == memory_id for m in records):
            # Windows 文件系统 os.replace 后可能有 write-behind 缓存延迟，
            # 导致紧接着 read_text 读到旧内容。sleep 50ms + 再读一次兜底。
            _time.sleep(0.05)
            records = load_all()
            if any(m.get("id") == memory_id for m in records):
                raise ValueError(f"{memory_id} 已经在库里，无需恢复")
        records.append(rec)
        save_all(records)
    # 台账里删掉这一条（已经回到库中，不该再重复恢复）
    with _locked(p_):
        p_.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8")
    # LS2-022（v5.80）：恢复时探测并修复旧关联边的有效性，清理悬空边
    try:
        active_ids = {m.get("id") for m in load_all()}
        clean_links = [lid for lid in (rec.get("links") or []) if lid in active_ids]
        if clean_links != rec.get("links"):
            rec["links"] = clean_links
            save_all([m for m in load_all() if m.get("id") != memory_id] + [rec])
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    audit_log("user", "trash_restore", memory_id, "从软删除台账恢复")
    return {"restored": True, "id": memory_id, "layer": rec["layer"]}


def purge(memory_id: str, confirm_token: str) -> dict:
    """物理删除一条记忆（#34，双重确认）。

    前置条件（两道闸，缺一不可）：
      * 目标在 dust 层，且 forgotten_at 距今 ≥ 7 天（冷静期）；
      * confirm_token == memory_id 前 8 位（手输确认，防误调）。
    返回 {"removed": True, "layer": ...}；不满足抛 ValueError。
    READONLY 抛 PermissionError。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法物理删除。")
    # 统一走 safety 的确认原语（原先这里自己写了一段比对，文案与 safety 那套不一致，
    # 也让"破坏性确认"散落在两个模块里）。
    try:
        import safety as _safety
        _safety.require_token("物理删除记忆", confirm_token, memory_id[:8],
                             hint=f"--confirm {memory_id[:8]}")
    except ImportError:  # safety 未部署时退回原判据，别把删除功能整体搞挂
        if not confirm_token or confirm_token != memory_id[:8]:
            raise ValueError(
                f"物理删除需显式确认：--confirm {memory_id[:8]}（传入的确认码不匹配）")
    cutoff = now_ts() - _PURGE_COOLDOWN_DAYS * DAY
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == memory_id), None)
        if not target:
            # 热层没有，去 archive 找——archive 副本也算可删（但同样要求冷静期）
            with _locked(HOME / "archive.jsonl"):
                archive = load_archive()
                target = next((m for m in archive if m.get("id") == memory_id), None)
                if not target:
                    raise ValueError(f"没有这条记忆：{memory_id}")
                # LS-020（v5.71）：归档分支同样禁止异常时间戳绕过冷静期
                _raw_aa = target.get("archived_at") or target.get("forgotten_at")
                archived_at = _num(_raw_aa, -1)
                if archived_at <= 0:
                    raise ValueError(
                        f"这条归档记忆的时间戳缺失或无效（archived_at={_raw_aa!r}），"
                        f"无法确认已过 {_PURGE_COOLDOWN_DAYS} 天冷静期，拒绝物理删除。")
                if archived_at > cutoff:
                    raise ValueError(
                        f"归档记忆需冷静满 {_PURGE_COOLDOWN_DAYS} 天后才能物理删除"
                        f"（当前归档于 {fmt_date(archived_at)}）")
                archive = [m for m in archive if m.get("id") != memory_id]
                # ⚠ 顺序：**先在锁内留底，再删**。旧代码是先 write_jsonl 再 _ledger_add，
                # 而 _ledger_add 会吞掉所有异常只记 warn —— 于是"删成功 + 台账写失败"
                # （磁盘满/权限/文件被占）时，这条归档记忆被物理销毁且哪里都没有副本，
                # 用户无法恢复，直接违反"只移不删、删除必须先留底"。
                # LS-016（v5.59）：台账写入失败时必须禁止物理删除！
                if not _ledger_add_strict(target, reason="purge-archive"):
                    raise RuntimeError(f"软删除台账写入失败，为防数据丢失已中止物理删除：{memory_id}")
                write_jsonl(HOME / "archive.jsonl", archive)
            _cut_assoc_links(memory_id)
            audit_log("user", "purge", memory_id, "物理删除（archive 副本）")
            return {"removed": True, "layer": "archive"}
        if target.get("layer") != "dust":
            raise ValueError(
                f"只有淡忘区（dust）的记忆才能物理删除，当前层：{target.get('layer')}。"
                f"先 `memory forget {memory_id}` 转 dust，满 {_PURGE_COOLDOWN_DAYS} 天后再 purge。")
        # LS-020（v5.71）：禁止异常删除时间戳绕过冷静期！
        # 旧实现 _num(forgotten_at, 0) 把缺失/坏值当 0 —— 0 恒小于 cutoff，
        # 冷静期检查形同虚设，脏数据记忆可直接物理删除。现在 fail-closed：
        # 时间戳缺失或无法解析时拒绝 purge，要求先修正记录。
        _raw_fa = target.get("forgotten_at")
        forgotten_at = _num(_raw_fa, -1)
        if forgotten_at <= 0:
            raise ValueError(
                f"这条记忆的淡忘时间戳缺失或无效（forgotten_at={_raw_fa!r}），"
                f"无法确认已过 {_PURGE_COOLDOWN_DAYS} 天冷静期，拒绝物理删除。"
                "请先修复该记录的时间戳或用 forget 重新淡忘。")
        if forgotten_at > cutoff:
            raise ValueError(
                f"淡忘记忆需冷静满 {_PURGE_COOLDOWN_DAYS} 天后才能物理删除"
                f"（当前淡忘于 {fmt_date(forgotten_at)}）")
        # LS-016（v5.59）：台账写入失败时必须禁止物理删除！
        if not _ledger_add_strict(target, reason="purge-dust"):
            raise RuntimeError(f"软删除台账写入失败，为防数据丢失已中止物理删除：{memory_id}")
        records = [m for m in records if m.get("id") != memory_id]
        save_all(records)
        # archive 里可能也有同名副本（归档过的），一并清掉
        with _locked(HOME / "archive.jsonl"):
            archive = load_archive()
            if any(m.get("id") == memory_id for m in archive):
                archive = [m for m in archive if m.get("id") != memory_id]
                write_jsonl(HOME / "archive.jsonl", archive)
        _cut_assoc_links(memory_id)
        audit_log("user", "purge", memory_id, "物理删除")
        return {"removed": True, "layer": "dust"}


def _cut_assoc_links(memory_id: str) -> None:
    """切断 assoc.jsonl 里 src 或 dst 指向 memory_id 的关联边（purge 时调用）。
    LS2-007（v5.77）：增加事务回滚备份，写入失败立即恢复原状，不留坏边。"""
    try:
        af = HOME / "assoc.jsonl"
        if not af.exists():
            return
        bak = af.with_name(af.name + f".bak-{os.getpid()}-{now_ts()}")
        with _locked(af):
            edges = read_jsonl(af)
            kept = [e for e in edges
                    if isinstance(e, dict)
                    and e.get("src") != memory_id
                    and e.get("dst") != memory_id]
            if len(kept) != len(edges):
                try:
                    import shutil as _sh
                    _sh.copy2(af, bak)
                    write_jsonl(af, kept)
                except Exception as _werr:
                    if bak.exists():
                        try:
                            _replace_retry(bak, af)
                        except Exception as _e:
                            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                            pass
                    raise _werr
                finally:
                    if bak.exists():
                        try: bak.unlink()
                        except OSError: pass
    except Exception as exc:
        log_event("purge", f"切断关联边失败（不影响删除本身）：{exc}", level="warn")


# ---------------------------------------------------------------- 淡忘可逆（fold / unfold）
# 借鉴 billion-context 的区间折叠：淡忘不是「回不来」，只是「收起来了」。
# fold 把原文压进 folded_text、正文换成 gist（数据还在，随时能解压还原）；
# unfold 是可逆通道——「想起来」时一条命令把原文、层、细节度原样还原。

def fold(memory_id: str) -> dict:
    """折叠一条淡忘记忆：原文收进 folded_text，正文只留 gist。

    只有 dust 层可以 fold（还在用/待审的记忆不许压）；已经 fold 过的再 fold 幂等。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法折叠。")
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == memory_id), None)
        if not target:
            raise ValueError(f"没有这条记忆：{memory_id}")
        if target.get("layer") != "dust":
            raise ValueError("只有淡忘区（dust）的记忆可以折叠")
        if not target.get("folded"):
            target["folded_text"] = target.get("text", "")
            target["text"] = target.get("gist") or heuristic_gist(target.get("text", ""))
            target["folded"] = True
            target["folded_at"] = now_ts()
        save_all(records)
        return dict(target)


def unfold(memory_id: str) -> dict:
    """解压还原：把 fold 收起来的原文放回正文，并给一条「想起来」的巩固。

    unfold 之后记忆仍留在 dust 层（想不想恢复活跃由 strengthen/restore 决定），
    但原文完整、detail 回升，recall include_dust 时能完整命中。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法解压。")
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == memory_id), None)
        if not target:
            raise ValueError(f"没有这条记忆：{memory_id}")
        if not target.get("folded"):
            return dict(target)   # 幂等：没折过就原样返回
        target["text"] = target.get("folded_text", target.get("text", ""))
        target.pop("folded_text", None)
        target["folded"] = False
        target["unfolded_at"] = now_ts()
        # 「想起来」的一次巩固：细节度回升，但层不动（用户要彻底恢复用 revive）
        target["detail"] = round(min(1.0, _num(target.get("detail"), 0.3) + 0.3), 2)
        target["last_access"] = now_ts()
        target["access_count"] = int(_num(target.get("access_count"), 0)) + 1
        save_all(records)
        return dict(target)


def revive(memory_id: str, layer: str = "cortex") -> dict:
    """从淡忘区彻底复活：unfold 还原原文 + 回到指定活跃层（cortex/hippo）。

    与 archive restore 对应：archive 是「原文保真的冷库」，dust fold 是
    「摘要化的半遗忘」，revive 是从半遗忘里正式想起来的通道。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法复活。")
    if layer not in ("cortex", "hippo"):
        raise ValueError("复活目标层只能是 cortex 或 hippo")
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        target = next((m for m in records if m.get("id") == memory_id), None)
        if not target:
            raise ValueError(f"没有这条记忆：{memory_id}")
        if target.get("layer") != "dust":
            raise ValueError("这条记忆不在淡忘区，无需复活")
        if target.get("folded"):
            target["text"] = target.get("folded_text", target.get("text", ""))
            target.pop("folded_text", None)
            target["folded"] = False
        target["layer"] = layer
        target["detail"] = max(_num(target.get("detail"), 0.3), 0.6)
        target.pop("forgotten_at", None)
        target["revived_at"] = now_ts()
        target["last_access"] = now_ts()
        # LS2-074（v5.88）：淡忘记忆复活时自动恢复实体关联——
        # activation_forget 软遗忘时会清空 links 与 embedding；
        # 复活时若 folded_text 里保留了原关联信息（entities 标签），
        # 重新用 relink 挂回邻居，避免复活后检索孤岛。
        try:
            _my_terms = terms(_hay(target))
            if _my_terms:
                _neighbors = []
                for other in records:
                    if other.get("id") == memory_id or other.get("layer") in ("dust", ARCHIVE_LAYER):
                        continue
                    _ot = terms(_hay(other))
                    if _ot and jaccard(_my_terms, _ot) >= _SIM_TERM:
                        _neighbors.append(other["id"])
                    if len(_neighbors) >= 5:
                        break
                if _neighbors:
                    target["links"] = list(dict.fromkeys(
                        [x for x in (target.get("links") or []) if x] + _neighbors))
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        save_all(records)
        audit_log("user", "revive", memory_id, f"淡忘记忆复活到 {layer} 层")
        return dict(target)


_DISPLAY_CACHE = {}

def display_text(m: dict) -> str:
    """细节度低时用模糊化的要点代替原文。fold 过的条目提示「已折叠、可展开还原」。
    LS2-006（v5.77）：增加短效 LRU 缓存，避免单次注入反复清洗相同文本。"""
    if not isinstance(m, dict):
        return ""
    mid = m.get("id")
    if mid and mid in _DISPLAY_CACHE and len(_DISPLAY_CACHE) < 512:
        return _DISPLAY_CACHE[mid]
    if m.get("folded"):
        res = f"{m.get('text', '')}（已折叠：原文收起，可 unfold 展开还原）"
    else:
        detail = _num(m.get("detail"), 1.0)
        if detail < 0.5 and m.get("gist"):
            res = f"{m['gist']}（细节已模糊）"
        else:
            res = m.get("text", "")
    if mid and len(_DISPLAY_CACHE) < 512:
        _DISPLAY_CACHE[mid] = res
    return res

# 句子/分句边界：索引优先在"一个完整意思"处收尾，而不是切在半句。
_INDEX_SENT = "。！？!?；;\n"
_INDEX_CLAUSE = "，,、"


# id 形如 m_{ts}_{hash10}：短号取 hash 段前 8 位（与 purge 的确认码同口径，
# 8 位十六进制在实际库量级下足够唯一）。
# 指针行里短 id 的占位前缀：默认空（段头有提示时用紧凑写法），
# 段头没提示时会被替换成 "id:" 让行内自解释。
_PTR_ID_TOKEN = "\x00"


# git 分支探测缓存：{cwd: (branch, 时间戳)}。remember/recall 是高频路径，
# 每次都 spawn 一个 git 进程太贵（Windows 上尤其明显）。
_BRANCH_CACHE = {}
_BRANCH_TTL = 60.0
_BRANCH_CACHE_MAX = 16


def _git_head_sig(cwd: str) -> float:
    """找 cwd 所属仓库的 `.git/HEAD` mtime，用作缓存失效信号。

    找不到 git 目录返回 0（那时缓存键退化成 (cwd, 0)，仍能省掉重复探测）。
    """
    try:
        cur = Path(cwd)
        for _ in range(24):          # 往上最多找 24 层
            cand = cur / ".git"
            if cand.is_dir():
                head = cand / "HEAD"
                try:
                    return head.stat().st_mtime
                except OSError:
                    return 0.0
            if cand.is_file():
                # worktree / submodule：.git 是文件，指向别处。取它的 mtime 即可。
                try:
                    return cand.stat().st_mtime
                except OSError:
                    return 0.0
            if cur.parent == cur:
                break
            cur = cur.parent
    except OSError:
        pass
    return 0.0


def _git_branch(path: str | None = None, ttl: float = _BRANCH_TTL) -> str:
    """当前目录所在 git 仓库的分支名；不是 git 仓库 / 拿不到时返回 ""。

    detached HEAD 返回短 hash（也算一个"分支身份"，避免和主分支混）。
    """
    try:
        cwd = str(path or os.getcwd())
    except OSError:
        return ""
    # 缓存键带上 .git/HEAD 的 mtime：`git checkout` 会改写 HEAD，mtime 一变缓存
    # 自然失效。只按 cwd + 固定 TTL 缓存会在"切分支后 60 秒内"读到旧分支（实测踩过）。
    head_sig = _git_head_sig(cwd)
    ckey = (cwd, head_sig)
    hit = _BRANCH_CACHE.get(ckey)
    if hit and (time.time() - hit[1]) < ttl:
        return hit[0]
    name = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                           cwd=cwd, capture_output=True, timeout=4,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0:
            raw = (r.stdout or "").strip()
            if raw and raw != "HEAD":
                name = raw[:80]
            elif raw == "HEAD":
                # detached：用短 hash 当身份
                r2 = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                    cwd=cwd, capture_output=True, timeout=4,
                                    encoding="utf-8", errors="replace")
                if r2.returncode == 0:
                    h = (r2.stdout or "").strip()
                    if h:
                        name = "detached:" + h[:12]
    except Exception:  # noqa: BLE001
        name = ""
    if len(_BRANCH_CACHE) > _BRANCH_CACHE_MAX:
        _BRANCH_CACHE.clear()
    _BRANCH_CACHE[ckey] = (name, time.time())
    return name


def _branch_memory_on() -> bool:
    """config.git_branch_memory（默认开）；读不到配置当开。"""
    try:
        return bool(load_config().get("git_branch_memory", True))
    except Exception:  # noqa: BLE001
        return True


def _short_id(memory_id: str) -> str:
    s = str(memory_id or "").strip()
    if not s:
        return ""
    parts = s.split("_")
    tail = parts[-1] if parts else s
    return tail[:8]


# 角色前缀：注入/对话原文常带 "user：" 这类标记，索引里留着只是噪音。
_ROLE_PREFIX = re.compile(r"^\s*(?:user|assistant|system|ai|human|用户|助手)\s*[：:]\s*",
                          re.I)


def _make_index(text: str, max_chars: int = 26) -> str:
    """把一段正文压成一句索引（≤max_chars 字符），**尽量落在句子/分句边界上**。

    纯规则：先取首句；首句过长就退到首分句；仍过长才硬切。
    不做摘要、不调模型——索引的职责是"让人一眼想起这条讲什么"，不是替代正文。
    """
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    # 连续剥角色前缀（"user：那 assistant：这" 这种嵌在正文里的也要剥）
    for _ in range(3):
        s2 = _ROLE_PREFIX.sub("", s)
        if s2 == s:
            break
        s = s2
    if not s:
        return ""
    if len(s) <= max_chars:
        return s
    # ① 首句
    cut = len(s)
    for ch in _INDEX_SENT:
        i = s.find(ch)
        if 0 < i < cut:
            cut = i
    head = s[:cut].strip()
    if head and len(head) <= max_chars:
        return head
    # ② 首分句（首句太长时退一档）
    cut2 = len(s)
    for ch in _INDEX_CLAUSE:
        i = s.find(ch)
        if 0 < i < cut2:
            cut2 = i
    head2 = s[:cut2].strip()
    if head2 and len(head2) <= max_chars:
        return head2
    # ③ 硬切（保留原意开头，别加省略号以外的东西）
    base = head2 or head or s
    return base[:max(8, max_chars - 1)].rstrip() + "…"


def _index_of(m: dict, max_chars: int = 26) -> str:
    """取一条记忆的索引：优先落盘值，旧记录现算（免迁移）。"""
    idx = str(m.get("index") or "").strip()
    if idx:
        return idx
    return _make_index(display_text(m), max_chars)


def _usage_terms(text: str) -> set:
    return {t for t in terms(text) if t not in _USAGE_STOP}


def record_retrieval(query: str, mems, channel: str = "recall") -> None:
    """记下本轮找回/注入的记忆，供 usage 核对是否真的出现在回复里。

    只存 id + 文本摘要，不存整库；失败静默，绝不影响回忆本身。
    """
    if READONLY:
        return
    items = []
    for x in mems or []:
        m = x[0] if isinstance(x, (tuple, list)) and x else x
        if not isinstance(m, dict) or not m.get("id"):
            continue
        items.append({"id": m["id"], "layer": m.get("layer"),
                      "text": display_text(m)[:240]})
    if not items:
        return
    try:
        atomic_json(RETRIEVAL_FILE, {"ts": now_ts(), "query": query or "",
                                     "channel": channel, "items": items})
    except Exception as e:
        log_event("usage", f"回忆快照写入失败：{e}", level="warn")


def evaluate_retrieval_usage(reply: str) -> dict:
    """粗判上一轮找回的记忆有没有出现在回复里（关键词重叠）。

    不是判定"模型有没有抄记忆"，只是回答"这条记忆对这次输出有没有贡献"。
    核对过一次就作废，避免同一批记忆被重复计数。
    """
    snap = _slurp_json(RETRIEVAL_FILE, {}) or {}
    if not isinstance(snap, dict) or not snap.get("items"):
        return {"error": "没有待核对的回忆记录：先 recall 或 startup，再 usage --reply"}
    if snap.get("evaluated_at"):
        return {"error": "上一批回忆已经核对过了；先重新 recall，再 usage"}
    reply_terms = _usage_terms(reply)
    if not reply_terms:
        return {"error": "回复文本没有可比较的关键词（太短或全是虚词）"}
    by_id = {m.get("id"): m for m in load_all() if m.get("id")}
    now = now_ts()
    touched, rows, used_ids = [], [], []
    for it in snap["items"]:
        mid = it.get("id")
        mt = _usage_terms(it.get("text", ""))
        shared = mt & reply_terms
        ratio = round(len(shared) / max(1, len(mt)), 3)
        used = len(shared) >= USAGE_MIN_SHARED and ratio >= USAGE_MIN_RATIO
        # 短记忆只共享一个词也可能是真用上了（如"只让叫阿哲"）
        if not used and len(shared) == 1 and len(mt) <= 12:
            used = True
        rows.append({"id": mid, "used": used, "shared": len(shared), "ratio": ratio,
                     "hits": sorted(shared)[:8]})
        m = by_id.get(mid)
        if used and m:
            m["used_count"] = int(_num(m.get("used_count"), 0)) + 1
            m["used_at"] = now
            m["used_hits"] = sorted(shared)[:8]
            touched.append(m)
            used_ids.append(mid)
    if touched:
        _strengthen_write(touched)
    if not READONLY:
        try:
            with _locked(USAGE_FILE):
                hist = read_jsonl(USAGE_FILE)
                hist.append({"ts": now, "query": snap.get("query", ""),
                             "channel": snap.get("channel", ""),
                             "recalled": [r["id"] for r in rows],
                             "used": used_ids, "items": rows})
                write_jsonl(USAGE_FILE, hist[-1000:])
            atomic_json(RETRIEVAL_FILE, dict(snap, evaluated_at=now))
        except Exception as e:
            log_event("usage", f"使用反馈写入失败：{e}", level="warn")
    recalled = [it.get("id") for it in snap["items"]]
    return {"recalled": len(recalled), "used": len(used_ids),
            "rate": round(len(used_ids) / len(recalled), 3) if recalled else 0.0,
            "query": snap.get("query", ""), "channel": snap.get("channel", ""),
            "items": rows}


def usage_bad(mid: str) -> dict:
    """v3.02 #9：召回负反馈——用户明确否定某条被找回的记忆。

    在 assoc.jsonl 记一条自环负边（relation="否定"，weight 逐次更负），
    关联图/召回排序看到负权重即可降权；重复否定会累积。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法记负反馈。")
    mid = str(mid or "").strip()
    if not mid:
        raise ValueError("请给出要否定的记忆 id（usage --bad <id>）")
    with _locked(HOME / "hippocampus.jsonl"):
        target = next((m for m in load_all() if m.get("id") == mid), None)
        if not target:
            raise KeyError(f"没有这条记忆：{mid}（用 recall 或 list 拿 id）")
        with _locked(_assoc_file()):
            rows = load_assoc()
            edge = next((r for r in rows if r.get("src") == mid and r.get("dst") == mid
                         and r.get("relation") == "否定"), None)
            if edge is not None:
                edge["weight"] = round(_num(edge.get("weight"), -1) - 1.0, 2)
                edge["ts"] = now_ts()
                edge["count"] = int(_num(edge.get("count"), 1)) + 1
                save_assoc(rows)
                return {"id": mid, "bad_count": edge["count"], "weight": edge["weight"],
                        "created": False}
            rows.append({"src": mid, "dst": mid, "relation": "否定", "weight": -1.0,
                         "count": 1, "why": "usage --bad", "ts": now_ts()})
            save_assoc(rows)
    return {"id": mid, "bad_count": 1, "weight": -1.0, "created": True}


def usage_metrics() -> dict:
    """历史回忆使用率（只算已经核对过的批次）+ 负反馈计数（#9）。"""
    rows = read_jsonl(USAGE_FILE)
    recalled = sum(len(r.get("recalled") or []) for r in rows)
    used = sum(len(r.get("used") or []) for r in rows)
    try:
        bad = sum(max(0, int(_num(r.get("count"), 1)))
                  for r in load_assoc() if r.get("relation") == "否定")
    except Exception:
        bad = 0
    return {"events": len(rows), "recalled": recalled, "used": used,
            "rate": round(used / recalled, 3) if recalled else 0.0, "bad": bad}


# ---------------------------------------------------------------- 工作记忆
# 默认工作记忆 = 当前上下文，不进磁盘，也不参与回忆。
# 这里的函数只服务一种情况：AI 自己判断「这条先别忘，但还不值得成为长期记忆」。

# 已完成条目的保留期：`work done` 之后还留一天，让 AI/用户还能回看"刚做完什么"，
# 过期就物理归档到 working-archive.jsonl（不再进入注入扫描）。未完成的仍按 12h 丢。
WORK_DONE_TTL = 24 * HOUR


def load_working() -> list:
    if not WORKING_FILE.exists():
        return []
    now = now_ts()
    rows = []
    for r in read_jsonl(WORKING_FILE):
        try:
            ts = float(r.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        ttl = WORKING_TTL
        if not r.get("open", True):
            # 已完成的按"完成时间"算 24h 保留期（没有 done_at 的老数据退回创建时间）
            ttl = WORK_DONE_TTL
            ts = _num(r.get("done_at"), ts)
        if now - ts < ttl:
            rows.append(r)
    return rows


def work_status() -> dict:
    rows = load_working()
    return {"capacity": WORKING_CAPACITY, "count": len(rows),
            "open_count": sum(1 for r in rows if r.get("open", True)),
            "ttl_hours": int(WORKING_TTL / HOUR), "items": rows}


def work_add(text: str, tag: str = "", why: str = "",
             refs: list | None = None) -> list:
    """把一条工作记忆显式落盘为会话暂存。这是 AI 自己的决定，不是自动行为。

    LS3-153（v6.21.1）：refs 支持引用已有记忆 id —— 想"盯着"某几条已有结论时
    存指针而不是重抄文本，避免冗余和原文漂移。id 必须真实存在（不许存死链），
    允许 text 为空（纯引用型工作记忆）。
    """
    text = (text or "").strip()
    ref_ids = []
    for rid in (refs or []):
        r = str(rid or "").strip()
        if r and r not in ref_ids:
            ref_ids.append(r)
    if not text and not ref_ids:
        raise ValueError("工作记忆内容为空（text 和 refs 至少给一个）")
    ensure_home()
    # 校验 refs：id 必须存在，否则拒收（防止指向已删记忆的死链）
    if ref_ids:
        alive = {m.get("id") for m in load_all() if m.get("id")}
        dead = [r for r in ref_ids if r not in alive]
        if dead:
            raise LookupError("引用的记忆不存在：%s（先确认 id 或用 memory show 查）"
                              % "、".join(dead[:5]))
    with _locked(WORKING_FILE):
        rows = load_working()
        rec = {"ts": now_ts(), "text": text,
               "tag": (tag or "").strip(), "why": (why or "").strip(),
               "open": True}
        if ref_ids:
            rec["refs"] = ref_ids
        rows.append(rec)
        rows = rows[-WORKING_CAPACITY:]
        write_jsonl(WORKING_FILE, rows)
    return rows


def work_refs_brief(rec: dict, max_each: int = 40) -> str:
    """LS3-153：把工作记忆记录里的 refs 解成一句摘要，供 list/status 展示。"""
    ids = rec.get("refs") or []
    if not ids:
        return ""
    try:
        idx = {m.get("id"): m for m in load_all() if m.get("id")}
    except Exception:
        idx = {}
    parts = []
    for rid in ids[:3]:
        m = idx.get(rid)
        if not m:
            parts.append("%s(已失效)" % rid)
            continue
        snippet = str(m.get("text") or "")[:max_each].replace("\n", " ")
        parts.append("%s「%s」" % (rid, snippet))
    more = "" if len(ids) <= 3 else " 等 %d 条" % len(ids)
    return "引用 " + "；".join(parts) + more


def _work_archive_path():
    """归档文件跟着 WORKING_FILE 的目录走（--home 切换后自动同迁）。"""
    return WORKING_FILE.parent / "working-archive.jsonl"


def _sweep_locked(rows: list) -> int:
    """把做完超过 WORK_DONE_TTL 的条目提出并追加到归档，返回归档条数。

    调用方必须已持有 WORKING_FILE 的写锁，并自行写回 rows。
    归档逐行追加（core._append_jsonl 是单行语义，别在这层再包一个同名函数）。
    """
    now = now_ts()
    keep, arch = [], []
    for r in rows:
        if not r.get("open", True):
            done_at = _num(r.get("done_at"), _num(r.get("ts"), 0))
            if now - done_at >= WORK_DONE_TTL:
                r = dict(r)
                r["archived_at"] = now
                arch.append(r)
                continue
        keep.append(r)
    # LS-017（v5.59）：归档失败时保留工作记忆原记录！
    actually_archived = []
    failed_arch = []
    if arch:
        path = _work_archive_path()
        for r in arch:
            try:
                _append_jsonl(path, r)
                actually_archived.append(r)
            except OSError as exc:
                log_event("working", f"工作记忆归档单条失败，保留在原工作区：{exc}", level="warn")
                failed_arch.append(r)
        rows[:] = keep + failed_arch
    return len(actually_archived)


def work_sweep() -> int:
    """物理归档做完超过一天的条目（幂等；读多写少，随时可调）。

    从原始文件读：load_working 会把 ≥24h 的已完成条目直接过滤掉，
    用过滤后的视图永远看不见该归档的行。
    """
    if READONLY:
        return 0
    with _locked(WORKING_FILE):
        raw = [r for r in read_jsonl(WORKING_FILE) if isinstance(r, dict)]
        moved = _sweep_locked(raw)
        # 顺带按原口径丢掉过期的未完成项，避免文件里攒一堆看不见的僵尸行
        now = now_ts()
        kept = [r for r in raw if now - _num(r.get("ts"), 0) < WORKING_TTL]
        dropped = len(raw) - len(kept)
        if moved or dropped:
            write_jsonl(WORKING_FILE, kept)
    return moved


def work_done(idx: int) -> list:
    """把暂存里第 idx 条（从 1 起）标记为已完成。

    蔡格尼克效应：没做完的事会在脑子里反复冒出来；一旦做完，
    动机满足了，它就迅速退场——"完成"本身就是一种释放。
    完成时间记在 done_at 上：24 小时后由 work_sweep 物理归档。
    """
    with _locked(WORKING_FILE):
        rows = load_working()
        if 1 <= idx <= len(rows):
            rows[idx - 1]["open"] = False
            rows[idx - 1]["done_at"] = now_ts()
            write_jsonl(WORKING_FILE, rows)
    return rows


def work_clear() -> None:
    with _locked(WORKING_FILE):
        if WORKING_FILE.exists():
            write_jsonl(WORKING_FILE, [])


def work_flush(why: str = "会话结束前决定留下", skip_done: bool = False) -> dict:
    """把暂存里还值得留的条目一次性转成真正的记忆（海马体），然后清空暂存。

    skip_done=True 时，已经 `work done` 标记完成的条目直接丢弃、不落盘——
    做完的事就该放下，不必再占长期记忆。返回 {"saved": [...], "dropped": n}。
    """
    # 读-转-清 一次加锁完成：不加锁的话，两个终端同时 flush / add，
    # 后 flush 的会拿旧快照把并发新增的暂存条目一起清掉（静默丢失）。
    with _locked(WORKING_FILE):
        rows = load_working()
        saved, dropped = [], 0
        for r in rows:
            if skip_done and not r.get("open", True):
                dropped += 1
                continue
            tags = ["工作记忆"] + ([r["tag"]] if r.get("tag") else [])
            rec, how = remember(r["text"], kind="episode", tags=tags, source="ai")
            saved.append({"id": rec["id"], "text": rec["text"], "how": how})
        # 已持锁：直接清空，不能再调 work_clear()（它会重复抢同一把锁→自锁超时）
        write_jsonl(WORKING_FILE, [])
    # 审核闭环：work flush 是 AI 自动整理的写入路径，产出的记忆默认进待审池；
    # 已有 review 的不覆盖（用户手动 remember 不经过这里，不受影响）。
    try:
        mark_auto_review_pending([s["id"] for s in saved], "work-flush")
    except Exception as exc:  # noqa: BLE001
        log_event("memory", f"work flush 标待审失败（不影响已转记忆）：{exc}", level="warn")
    if saved:
        try:
            import growth
            growth.log_evolution("self", "把工作记忆转成长期记忆",
                                 f"{why}；共 {len(saved)} 条", [s["id"] for s in saved])
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    return {"saved": saved, "dropped": dropped}


# ---------------------------------------------------------------- 话题栈（拟人闲聊）
# 话题栈已拆到 mem_topic.py（v3.69），下方由文件末尾的 star-import 提供。
# ---------------------------------------------------------------- 上下文封存（capture）


# ---------------------------------------------------------------- 上下文封存（capture）

VERBATIM_DIR = HOME / "verbatim"
CAPTURE_MIN_LEN = 4


# 说话人前缀（v3.72）：即记即存写进来的是插件的 `user：` / `assistant：`（小写英文），
# 原正则只认 `User`/`Assistant` 大写开头 + 中文，导致小写前缀既不断段、也无归属，
# 整段对话混成一条，AI 的话随整段去重被吞——真库里于是"只有用户说的话"。
# 借鉴 Graphiti 的 role→speaker mapping / dual-mem 的 L1 完整对话层：
# 用大小写不敏感匹配 + 中英文角色词，且**保留角色前缀**到段落文本里（谁说的可追溯）。
_SPEAKER_RE = re.compile(
    r"^(user|human|me|assistant|ai|bot|model|tool|system|用户|我|助手|灵枢|AI)\s*[:：]",
    re.IGNORECASE,
)

# 宿主注入的样板文本（P9 #58）：不是对话内容，存成记忆只会污染库与审核队列。
# 真库实测 244 条记忆里 23 条（9.4%）是这类噪音。session_import 早有同类过滤，
# 但 capture（即记即存）路径没有——这里补上共享判据。
_NOISE_MARKERS = (
    "system-reminder",
    "current coding agent web gui url",
    "current coding agent implementation checkout",
    "current app file policy",
    "approval prompts are disabled",
    "actions that require approval are rejected automatically",
    "current deepseek",
    "available_skills",
    "the following information describes your current session",
    "sandbox_permissions",
)


# LS3-148（v6.22.1）：主题级剥离。
# 为什么不满足于 _is_noise_text 的"整段判"：混合段（样板 + 真实内容）会被整段保留，
# 样板照样进库。这里按**块**剥离——system-reminder 整个标签块、含噪音标记的整行、
# 宿主样例式长段，逐块删掉，只留真实对话。
_NOISE_BLOCK_RE = re.compile(
    r"<(system-reminder|available_skills|session-context|tool-manual)(?:\s[^>]*)?>"
    r".*?"
    r"</\1>",
    re.IGNORECASE | re.DOTALL,
)


def strip_noise_blocks(text: str) -> tuple:
    """把宿主注入样板逐块剥掉，返回 (干净文本, 剥掉的行数)。

    剥离顺序：
      1. 整个 XML 式样板块（<system-reminder>...</system-reminder> 等）
      2. 整行含噪音标记的单行（"Current DSH file policy: ..." 这类）
      3. 收尾清理多余空行
    """
    s = str(text or "")
    if not s.strip():
        return "", 0

    removed = 0

    # 1. 整块标签
    def _drop_block(m):
        nonlocal removed
        removed += m.group(0).count("\n") + 1
        return "\n"

    s = _NOISE_BLOCK_RE.sub(_drop_block, s)

    # 2. 含噪音标记的整行（但不要一刀切掉含标记却仍有真实内容的行）
    out_lines = []
    for line in s.splitlines():
        low = line.lower()
        # LS3-148：整行以样板句式开头 -> 直接丢（这条比"剔完看剩余"更准，
        # 因为译文式样板允许后面跟很长的英文解释，剔标记也剔不干净）
        if _NOISE_LINE_HEAD.match(line):
            removed += 1
            continue
        hit = any(m in low for m in _NOISE_MARKERS)
        if not hit:
            out_lines.append(line)
            continue
        # 命中了：把标记和常见样板片段剔掉，看剩下的够不够一条真实内容
        rest = line
        for m in _NOISE_MARKERS:
            rest = re.sub(re.escape(m), " ", rest, flags=re.IGNORECASE)
        rest = re.sub(r"</?[a-zA-Z_][\w-]*[^>]*>", " ", rest)
        rest = re.sub(r"https?://\S+", " ", rest)
        rest = _strip_residue(rest)      # LS3-148：再剔一轮样板残渣
        # 中文按字算（1 字=1），英文按词算——13 个字母的 "harness web" 算不上真内容
        _cjk = len(re.findall(r"[\u4e00-\u9fff]", rest))
        _words = len(re.findall(r"[A-Za-z]{2,}", rest))
        if _cjk >= 6 or _words >= 5:
            out_lines.append(rest)       # 剔完还有真内容 -> 保留精华
        else:
            removed += 1                 # 剔完只剩空壳 -> 整行丢

    s = "\n".join(out_lines)

    # 3. 收尾：压缩连续空行
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s, removed


# LS3-148：剥离后仍会残留的样板专属词（"Current X Harness Web GUI URL" 剥掉
# "current deepseek" 后剩下 "harness web gui url"）。再扫一遍这些词。
_NOISE_RESIDUE = (
    "harness web gui url", "web gui url", "implementation checkout",
    "app file policy", "file policy", "danger-full-access",
    "sandbox", "approval prompts", "require approval", "butterfly",
    "web gui", "gui url", "checkout",
)


# LS3-148：整行以这些句式开头的，就是宿主样板整句，直接丢（不必再算剩余词数）。
_NOISE_LINE_HEAD = re.compile(
    r"^\s*(current\s+(dsh|deepseek|app|session)|the\s+following\s+information"
    r"|approval\s+prompts|actions\s+that\s+require|you\s+are\s+(the\s+)?root\s+agent"
    r"|browser\s+time\s+zone|to\s+message\s+other\s+agents"
    r"|current\s+working\s+directory)",
    re.IGNORECASE,
)


def _strip_residue(line: str) -> str:
    """把样板残留词从一行里剔掉，返回剩下的实质内容。"""
    out = line
    for w in _NOISE_RESIDUE:
        out = re.sub(re.escape(w), " ", out, flags=re.IGNORECASE)
    return out.strip(" \t·—-,:：;／/")


def _is_noise_text(text: str) -> bool:
    """判断一段文本是否基本全是宿主注入样板（无对话价值）。

    规则：命中任一噪音标记后，把标记片段剔掉再看剩余有效字符——剩余不足 40
    字符判为纯噪音（整段都是样板）；剩余够多说明是"样板+真实内容"的混合段，
    保留（宁多存不漏存，真实内容别丢）。
    """
    s = str(text or "").strip()
    if not s:
        return True
    low = s.lower()
    if not any(m in low for m in _NOISE_MARKERS):
        return False
    rest = s
    for m in _NOISE_MARKERS:
        rest = re.sub(re.escape(m), "", rest, flags=re.IGNORECASE)
    # 剔掉标记后剩余的实质字符（去掉尖括号标签、URL、空白）
    rest = re.sub(r"</?[a-zA-Z_][\w-]*[^>]*>", " ", rest)
    rest = re.sub(r"https?://\S+", " ", rest)
    rest = re.sub(r"[\s\W_]+", "", rest)
    return len(rest) < 40


# 做梦机械聚合条目：`最近关于「X」的一组事情（N 条）：原文；原文；…`
# 它不是结论，只是把 N 条原文用「；」连起来——对"以前做过吗"没有增量信息
# （原文各自还在库里，recall 能单独取到），却会占满注入预算。真库实测占 6%。
_AGG_RE = re.compile(r"^最近关于「[^」]*」的一组事情（\d+\s*条）[:：]")


def _is_dream_aggregate(text: str) -> bool:
    """是否是做梦机械拼接的聚合条目（低信息量，不该进注入/prior）。"""
    return bool(_AGG_RE.match(str(text or "").lstrip()))


# ---------------------------------------------------------------- 乱码检测与清洗（LS2-152）
# 来源：PowerShell/stderr 工具输出被 capture 进记忆时，中文是 GBK 字节被 UTF-8
# 解码后的置换乱码（U+FFFD）或私用区字符（U+E000-F8FF）。这类记忆既污染召回
# 又在注入里占预算（实测 2 条 373 字节全是乱码）。做梦合并不改写原文，所以
# 乱码一路合并下去——必须在**写入入口**拦截。
_MOJIBAKE_RE = re.compile(
    r"[\uFFFD\uE000-\uF8FF"        # 替换符 + 私用区
    r"\u0400-\u04FF"                # GBK 误码高频落点：西里尔扩展（Ѵ ȫ ҵ է）
    r"\uA000-\uA4CF"                # 彝文区（GBK 尾字节误码）
    r"\u0500-\u052F]")              # 西里尔补充
_GBK_SENTINEL = re.compile(
    r"(?:[\uFFFD\uE000-\uF8FF]\s*){3,}"          # 连续 3+ 个置换/私用区字符
    r"|\ufffd.*\ufffd.*\ufffd"                    # 分散出现但 ≥3 个
)
# LS2-152 增强：GBK 双字节被 UTF-8 解码后的典型落点还有西里尔扩展/彝文区合法字符
#（如 Ѵ ȫ ҵ）——它们不是 FFFD 而是"合法但不可能出现在中文语境"的字符，
# 高密度出现即判乱码（实测 autotag 输出 70 个这类字符）。


def mojibake_ratio(text: str) -> float:
    """乱码字符占**非 ASCII 部分**的比例——纯 ASCII 前后缀（Output:/tag v5.83）
    会稀释整段占比，乱码判定只看非 ASCII 字符内部的污染度。"""
    s = str(text or "")
    non_ascii = [c for c in s if ord(c) > 127]
    if not non_ascii:
        return 0.0
    return len(_MOJIBAKE_RE.findall(s)) / len(non_ascii)


def sanitize_mojibake(text: str, max_ratio: float = 0.25) -> str:
    """清洗乱码段落：整段乱码比例超阈值时把连续乱码块替换为占位说明。

    不是全删（可能前半是有效内容），而是把乱码块折叠成 `〔乱码省略N字〕`，
    保住可读部分。比例 <10% 且总数 <3 个时不处理（个别字符不影响阅读）。
    """
    s = str(text or "")
    if not s:
        return s
    ratio = mojibake_ratio(s)
    bad_n = len(_MOJIBAKE_RE.findall(s))
    if ratio < 0.10 and bad_n < 3:
        return s   # 个别乱码字符不折腾
    if ratio > max_ratio:
        # 整段基本全乱码：只保留无乱码的行
        lines = [ln for ln in s.splitlines()
                 if ln.strip() and not _GBK_SENTINEL.search(ln) and mojibake_ratio(ln) < 0.3]
        if lines:
            return "\n".join(lines) + f"\n〔原输出含乱码已省略，坏行 {len(_MOJIBAKE_RE.findall(s))} 处〕"
        return f"〔乱码输出已省略 {len(s)} 字（GBK/UTF-8 解码错位），无有效内容〕"
    # 中等比例：折叠连续乱码块
    def _collapse(m):
        return f"〔乱码省略{len(m.group(0))}字〕"
    return _GBK_SENTINEL.sub(_collapse, s)


def _is_mojibake_noise(text: str) -> bool:
    """整段基本是乱码 → 视为噪音，capture/remember 拒收（宁缺毋滥）。
    LS2-152：阈值按**非 ASCII 内部占比** 0.25——stderr 工具输出的典型形态是
    ASCII 框架（Output:/tag v5.83）+ 乱码中文，全段稀释比会低估污染。"""
    s = str(text or "").strip()
    if not s:
        return True
    return mojibake_ratio(s) > 0.25


def _agg_like(rec: dict) -> bool:
    """记录（记忆/知识/笔记）是否本质是做梦聚合条目——标题或正文命中都算。"""
    if not isinstance(rec, dict):
        return False
    return any(_is_dream_aggregate(rec.get(k, "")) for k in ("text", "title", "body"))



# LS3-150（v6.22.1）：超长段的语义边界切分。
# 为什么不能只按字符数硬切：硬切会把一句话劈成两半，两条记忆各持半句，
# 召回时都"不完整"，做梦合并也拼不回来。所以优先在句末标点处断。
_SENT_END = "。！？；!?;…"
_CLAUSE_END = "，、,:："


def _split_long_segment(seg: str, max_len: int) -> list:
    """把超长的一段按语义边界切成不超过 max_len 的几段。

    优先级：句末标点 > 子句标点 > 硬切（最后手段，尽量不触发）。
    """
    s = str(seg or "").strip()
    if max_len <= 0 or len(s) <= max_len:
        return [s] if s else []

    parts = []
    buf = ""
    i = 0
    n = len(s)
    while i < n:
        buf += s[i]
        i += 1
        if len(buf) < max_len:
            # 还没到上限，继续攒
            continue
        # 到上限了：往回找最近的句末标点（最多回退 40% 的长度，避免切得太碎）
        cut = -1
        for back in range(len(buf) - 1, max(0, int(len(buf) * 0.6)) - 1, -1):
            if buf[back] in _SENT_END:
                cut = back + 1
                break
        if cut < 0:
            # 退而求其次：找子句标点
            for back in range(len(buf) - 1, max(0, int(len(buf) * 0.75)) - 1, -1):
                if buf[back] in _CLAUSE_END:
                    cut = back + 1
                    break
        if cut < 0:
            cut = len(buf)          # 实在找不到，硬切
        piece = buf[:cut].strip()
        if piece:
            parts.append(piece)
        buf = buf[cut:]
    if buf.strip():
        parts.append(buf.strip())
    return parts


def _split_segments(text: str) -> list:
    """把一段会话原文切成可独立成条的片段：空行 / 分隔线 / 说话人切换。

    v3.72：说话人切换保留角色前缀（如 `assistant：…`），使每条记忆可归因；
    大小写不敏感，兼容插件写入的 `user：` / `assistant：` 与中文 `我：`。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    # LS3-148（v6.22.1）：必须先剥离宿主样板，再切分。
    # 因为下面用 " ".join(cur) 把多行压成单行——压完就没有换行，
    # 按行剥离（_NOISE_LINE_HEAD）永远匹配不上，样板会整段进库。
    text, _stripped_lines = strip_noise_blocks(text)
    if not text.strip():
        return []
    # 分隔线（---、***、===）当成硬边界
    text = re.sub(r"\n\s*(?:-{3,}|\*{3,}|={3,})\s*\n", "\n\n", text)
    segs, cur = [], []
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            if cur:
                segs.append(" ".join(cur))
                cur = []
            continue
        # 说话人切换：保留前缀到新段落（speaker attribution）
        if cur and _SPEAKER_RE.match(s):
            segs.append(" ".join(cur))
            cur = [s]
        else:
            cur.append(s)
    if cur:
        segs.append(" ".join(cur))
    out = []
    for s in segs:
        s = re.sub(r"\s+", " ", s).strip()
        # P9 #58：跳过宿主注入样板（system-reminder / GUI URL / 审批提示）——
        # 它们不是对话内容，存成记忆只会污染库与审核队列。verbatim 原文归档
        # 不经过这里，仍完整保留（可追溯性不受影响）。
        if len(s) >= CAPTURE_MIN_LEN and not _is_noise_text(s):
            # LS3-150（v6.22.1）：超长段按语义边界再切（默认 800，正常对话不会触发）
            _cap = 800
            try:
                _v = load_config().get("capture_seg_max")
                if isinstance(_v, int) and _v > 0:
                    _cap = _v
            except Exception:
                _cap = 800
            if _cap and len(s) > _cap:
                out.extend(_split_long_segment(s, _cap))
            else:
                out.append(s)
    return out


def capture(payload: str, tag: str = "", kind: str = "episode",
            importance: float | None = None, raw_only: bool = False,
            source: str = "ai", correction: bool = False) -> dict:
    """把当前上下文原样封存进记忆库，保证 70%→100% 之间的话不会随滚动丢掉。

    与 remember 的区别：remember 是提炼后的结论；capture 是"原文搬运"，
    允许粗糙、允许啰嗦，目的只有一个——先保住，别丢。之后做梦再压缩。
    """
    ensure_home()
    payload = (payload or "").strip()
    if not payload:
        raise ValueError("封存内容为空")
    # v3.02 #1：先脱敏再落盘——verbatim 归档与海马体两个去向都必须是脱敏后的文本
    payload = redact(payload)
    # LS2-152（v5.93）：capture 同样拦截乱码——工具 stderr 的 GBK 乱码不许进库
    payload = sanitize_mojibake(payload)
    if _is_mojibake_noise(payload):
        raise ValueError("封存内容基本全是乱码（GBK/UTF-8 解码错位），已拒收。")
    # LS7-001（v6.15.1）：capture 是"原文搬运"通道，退化的重复污染最容易从这里进来。
    # 整段退化拒收；局部退化折叠（保住真实上下文）。
    _sig2 = loop_signature(payload)
    if _sig2["is_loop"]:
        _folded2 = _compact_degenerate(payload)
        if loop_signature(_folded2)["is_loop"] or not _has_residual_value(payload, _folded2):
            raise ValueError(
                f"封存内容疑似模型重复退化（{_sig2['reason']}），已拒收。")
        payload = _folded2
    if READONLY:
        raise PermissionError("记忆库当前只读，无法封存。用 --home 指向可写目录。")

    ts = now_ts()
    # 1) 原文归档：无论如何先留一份完整快照，一个字都不改
    VERBATIM_DIR.mkdir(parents=True, exist_ok=True)
    archive = VERBATIM_DIR / f"{datetime.fromtimestamp(ts).strftime('%Y%m%d_%H%M%S')}.md"
    k = 1
    while archive.exists():
        archive = VERBATIM_DIR / f"{datetime.fromtimestamp(ts).strftime('%Y%m%d_%H%M%S')}_{k}.md"
        k += 1
    head = [f"# 上下文封存 · {fmt_time(ts)}", ""]
    if tag:
        head.append(f"标签：{tag}")
    head.append(f"字符数：{len(payload)}")
    head.append("")
    write_text_atomic(archive, "\n".join(head) + payload + "\n")

    # 2) 逐段进海马体（--raw-only 时跳过：只留原文快照，不污染记忆库）
    if raw_only:
        return {"saved": [], "skipped": 0, "archive": archive, "chars": len(payload)}
    # 读-去重-写整体加锁：不加锁时两个并发 capture 会各自拿到同一份旧快照，
    # 互相看不出对方刚存的段，结果同一句话被存两遍。
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        existing = [terms(m.get("text", "")) for m in records if m.get("layer") != "dust"]
        tags = ["封存"] + ([tag] if tag else [])
        saved, skipped = [], 0
        for seg in _split_segments(payload):
            t = terms(seg)
            if any(jaccard(t, e) >= _SIM_EXACT for e in existing):
                skipped += 1
                continue
            rec = make_record(seg, kind=kind, importance=importance, tags=tags,
                              source=source, layer="hippo")
            rec["verbatim"] = True
            # P5 #21 verbatim 召回：记下这条原文出自哪个封存快照，让
            # `recall --verbatim <id>` 能按 id 直接展开逐字原文（老记忆无此字段，
            # 召回时用文本匹配兜底）。归档文件名唯一，不含绝对路径，换机器也能用。
            rec["verbatim_path"] = archive.name
            rec["detail"] = 1.0
            # #41 correction 语义：封存的改口原文同样打标，合并/提炼路径会特殊对待
            if correction:
                rec["correction"] = True
            records.append(rec)
            existing.append(t)
            saved.append(rec)
        if saved:
            # 封存段也建联想链：capture 是原文搬运，段落之间/与历史记忆的关联照挂
            for rec in saved:
                try:
                    relink(rec, records)
                except Exception as _e:
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
            save_all(records)
    # LS3-137（v6.25.1）：LLM 辅助增量事实抽取（opt-in，默认关闭）。
    # 关闭时 extract_facts 直接返回 []，这里等价于什么都不做。
    try:
        import mem_extract as _mx137
        if _mx137.is_enabled():
            _facts = _mx137.extract_facts(payload)
            for _f in _mx137.facts_to_memories(_facts):
                try:
                    _r2, _how2 = remember(_f["text"], kind="insight",
                                          tags=_f.get("tags") or [])
                    if _how2 == "created":
                        saved.append(_r2)
                except Exception as _e2:
                    log_event("memory", f"抽取结果入库失败：{_e2}", level="warn")
    except Exception as _e137:
        log_event("memory", f"事实抽取跳过：{_e137}", level="warn")
    return {"saved": saved, "skipped": skipped, "archive": archive, "chars": len(payload)}


def verbatim_source(mem_id: str) -> dict:
    """按记忆 id 取回它对应的**逐字原文快照**（P5 #21 / foldkeep 借鉴）。

    压缩/做梦是有损的，AI 可能合并改写；每条 verbatim 记忆都该能追溯到原始
    封存文件。取法两步：
      1) 新记忆有 `verbatim_path` → 直接读那个文件；
      2) 老记忆没有 path → 在 verbatim/*.md 里搜包含该记忆 text 的文件
         （取最长片段匹配，避免短句命中多个快照）。

    返回 {ok, path, text, via}；失败返回 {ok: False, reason: ...}，绝不抛异常。
    """
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "reason": "缺少记忆 id"}
    try:
        target = None
        for m in load_all() + load_archive():
            if str(m.get("id") or "") == mid:
                target = m
                break
        if target is None:
            return {"ok": False, "reason": f"没有这条记忆：{mid}"}
        if not target.get("verbatim"):
            return {"ok": False, "reason": "这条记忆不是原文封存（无 verbatim 标记）"}
        files = []
        vp = target.get("verbatim_path")
        if vp:
            p = VERBATIM_DIR / Path(str(vp)).name   # 只取文件名，防路径穿越
            if p.is_file():
                files.append(p)
        if not files and VERBATIM_DIR.is_dir():
            files = sorted(VERBATIM_DIR.glob("*.md"))
        text = str(target.get("text") or "").strip()
        if not files:
            return {"ok": False, "reason": "没有找到 verbatim 原文快照"}
        if vp and len(files) == 1:
            return {"ok": True, "path": files[0].name,
                    "text": files[0].read_text(encoding="utf-8"), "via": "path"}
        # 文本兜底：找包含记忆原文的文件（用最长片段，短句用前 24 字）
        needle = text[:40] if len(text) >= 40 else text
        for p in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True):
            body = p.read_text(encoding="utf-8", errors="replace")
            if needle and needle in body:
                return {"ok": True, "path": p.name, "text": body, "via": "text-match"}
        # 连片段都匹配不上：返回最新那份（并注明是猜测）
        p = max(files, key=lambda f: f.stat().st_mtime)
        return {"ok": True, "path": p.name,
                "text": p.read_text(encoding="utf-8"), "via": "fallback-latest"}
    except Exception as exc:
        return {"ok": False, "reason": f"读取原文失败：{exc}"}


# ---------------------------------------------------------------- 教训库（#36 lessons.jsonl）
# 失败闭环的落点：做梦从「被取代的旧记忆 + conflict 记录 + correction 改口」里提炼出
# 可复用的教训，先入 pending 待审（与 knowledge/persona 的一致审核闸同约定），
# review confirm 后转 active 开始注入。教训靠 validate 反复校准：
# 教训库已拆到 mem_lesson.py（v3.70），下方由文件末尾的 star-import 提供。
# injectable_lessons 依赖关联图（_assoc_file），仍留在本文件。


def injectable_lessons(query: str = "", k: int = 5) -> list:
    """注入用教训：active 且未 retired，按 confidence 取前 k 条。
    有 query 时把词面命中的教训排到最前（提示「已有教训：xxx」）。"""
    cand = [l for l in load_lessons()
            if l.get("status") == "active" and not l.get("retired")]
    if not cand:
        return []
    if query:
        q_terms = terms(query)
        hit, other = [], []
        for l in cand:
            l_terms = terms(l.get("text", ""))
            if q_terms & l_terms or jaccard(q_terms, l_terms) >= _SIM_TERM:
                l["_hit"] = True
                hit.append(l)
            else:
                other.append(l)
        # LS2-019（v5.80）：支持教训链条两级级联检索——主教训命中后，将其 links 关联的延伸教训级联拉入候选
        cascaded_ids = set()
        for hl in hit:
            for lid in (hl.get("links") or []):
                if lid and isinstance(lid, str):
                    cascaded_ids.add(lid)
        if cascaded_ids:
            by_id_map = {l.get("id"): l for l in cand if l.get("id")}
            for cid in cascaded_ids:
                cl = by_id_map.get(cid)
                if cl and cl not in hit:
                    cl["_cascaded"] = True
                    hit.append(cl)

        # 命中按 confidence 排前，其余补足到 k
        hit.sort(key=lambda l: -_num(l.get("confidence"), 0.5))
        other.sort(key=lambda l: -_num(l.get("confidence"), 0.5))
        # 针对真实命中的教训，后台异步累积命中次数
        for hl in hit:
            if hl.get("id"):
                try:
                    bump_lesson_hit(hl["id"])
                except Exception as _e:
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
        return (hit + other)[:k]
    return sorted(cand, key=lambda l: -_num(l.get("confidence"), 0.5))[:k]


# ---------------------------------------------------------------- 开工前查（P9 #61）
# 借鉴 ShellBrain 的 CBR"开工前 recall"+ mem0 的 proactive memory：
# 光有记忆不够，必须在**行动前自动检索并注入**，否则就是"有记忆但没搜"
# （reactive agent）——模型会从零重新调研已经做过的事。

_PRIOR_MEM_SCORE = 0.35      # 记忆综合分下限（相关度+新鲜度+重要性，仅作次要排序）
_PRIOR_MAX_ITEMS = 3         # 每类最多展示几条


def _prior_need(q_terms: set) -> int:
    """要判定"相关"至少得命中几个查询词。

    为什么不能只看 recall 的综合分：它是 相关度+**新鲜度**+**重要性** 的加权，
    最近/重要的记忆天然拿 0.35+，于是"完全无关但很新"的条目也能过线
    （实测某次注入命中两条覆盖仅 3% 的垃圾）。改按"查询关键词实际命中数"卡：
    短查询要 2 个，长查询按 30% 递增（封顶 4），不够就**弃权不注入**
    （CBR 的"无适用案例"原则——强行复用错误案例比不给更糟）。
    """
    n = len(q_terms)
    if n <= 3:
        return 2
    return min(4, max(2, int(n * 0.3 + 0.999)))


def _prior_hits(q_terms: set, text: str) -> int:
    return len(q_terms & terms(text))


def _is_weak_text(text: str) -> bool:
    """标题碎片/极短片段不适合当"以前做过"的证据（如只有 ## 七、崩溃与检查）。"""
    s = str(text or "").strip()
    body = re.sub(r"^#{1,6}\s*", "", s)
    body = re.sub(r"[\s\W_]+", "", body)
    if len(body) < 12:
        return True
    return bool(re.match(r"^#{1,6}\s", s)) and len(body) < 40


def prior_work(task: str, k: int = 6) -> dict:
    """开工前先查：这件事以前做过 / 调研过吗。

    聚合三处并按价值排序：知识（已确认结论，最该复用）> 教训（踩过的坑）>
    记忆（过程记录）。**只读**：recall 用 strengthen=False，避免每轮自动查询
    把 access_count 写爆。

    返回 {task, knowledge, lessons, memories, total, latest_ts, summary}。
    """
    task = str(task or "").strip()
    out = {"task": task, "knowledge": [], "lessons": [], "notes": [], "memories": [],
           "total": 0, "latest_ts": None, "summary": ""}
    if not task:
        return out
    # 相关性门槛（v3.96，v3 版）：用**查询词覆盖率**（命中数 / 查询词数）判定。
    # 为什么不看 recall 综合分：它含新鲜度/重要性，最近记忆天然 0.35+，等于没筛。
    # 为什么不用"命中词数"：中文 terms() 是字符二元组，"有没/没有/查下/研下"这类
    # 跨词碎片能凑够好几个"命中"，无关旧对话也能过线。
    # 实测区分度（真库）：真命中覆盖率 60~100%，垃圾 13~17% → 门槛 35% 且命中≥2。
    # 不够就**弃权不注入**（CBR 的"无适用案例"原则：给错案例比不给更糟）。
    _COV_MIN = 0.35
    _HIT_MIN = 2
    q_terms = {x for x in terms(task) if len(x) >= 2}
    out["gate"] = {"query_terms": len(q_terms), "min_coverage": _COV_MIN, "min_hits": _HIT_MIN}

    def _cov(text: str) -> float:
        if not q_terms or not text:
            return 0.0
        return len(q_terms & terms(text)) / max(1, len(q_terms))

    def _relevant(text: str) -> bool:
        if not q_terms or not text or _is_weak_text(text):
            return False
        hit = len(q_terms & terms(text))
        return hit >= _HIT_MIN and (hit / max(1, len(q_terms))) >= _COV_MIN

    def _pass_text(text: str) -> bool:
        return bool(text) and not _is_weak_text(text)

    # 1) 知识：已确认的结论优先复用（pending 的标出来，提醒"还没定论"）
    try:
        import growth as _growth
        for rec, score in _growth.search_knowledge(task, k=k * 2):
            if len(out["knowledge"]) >= _PRIOR_MAX_ITEMS:
                break
            if _agg_like(rec):
                continue
            if not _relevant(f"{rec.get('title') or ''} {rec.get('body') or ''}"):
                continue
            out["knowledge"].append({
                "id": rec.get("id", ""),
                "title": str(rec.get("title") or "")[:120],
                "body": str(rec.get("body") or "")[:300],
                "status": str(rec.get("status") or ""),
                "created": int(_num(rec.get("created"), 0)),
            })
        # 1b) 笔记：交接笔记/日记里常有"这轮做了什么、结论是什么"的浓缩
        for rec, score in _growth.search_notes(task, k=k * 2):
            if len(out["notes"]) >= 2:
                break
            if _agg_like(rec):
                continue
            if not _relevant(f"{rec.get('title') or ''} {rec.get('body') or ''}"):
                continue
            out["notes"].append({
                "id": rec.get("id", ""),
                "title": str(rec.get("title") or "")[:100],
                "body": str(rec.get("body") or "")[:260],
                "created": int(_num(rec.get("created"), 0)),
            })
    except Exception as exc:  # noqa: BLE001
        log_event("prior", f"查知识/笔记失败（不影响其它来源）：{exc}", level="warn")

    # 2) 教训：只留 injectable_lessons 自己判为真命中的（它用词面交集/jaccard 打
    #    _hit 标记）；没打标记的是它"补足到 k"塞进来的无关条目。
    try:
        for les in injectable_lessons(task, k=k * 2):
            if len(out["lessons"]) >= _PRIOR_MAX_ITEMS:
                break
            if not les.get("_hit") or _agg_like(les):
                continue
            if not _relevant(str(les.get("text") or "")):
                continue
            out["lessons"].append({
                "id": les.get("id", ""),
                "text": str(les.get("text") or "")[:200],
                "confidence": round(_num(les.get("confidence"), 0.5), 2),
                "created": int(_num(les.get("created"), 0)),
            })
    except Exception as exc:  # noqa: BLE001
        log_event("prior", f"查教训失败：{exc}", level="warn")

    # 3) 记忆：过程记录（strengthen=False 只读；mode="fast" 强制词面——
    # 这是每轮开工前的钩子，auto 会去调 embedding（实测 4.1s vs 37ms），
    # 每轮多 4 秒的延迟换那点语义收益不值。）
    # 门槛看 parts['relevance']（纯相关度），**不看** recall 的综合分——后者含
    # 新鲜度/重要性，最近记忆天然 0.35+，等于没筛。
    try:
        for m, score, _parts in recall(task, k=k * 3, strengthen=False, mode="fast"):
            if len(out["memories"]) >= _PRIOR_MAX_ITEMS:
                break
            rel = _num((_parts or {}).get("relevance"), 0.0)
            if _agg_like(m) or not _relevant(str(m.get("text") or "")):
                continue
            out["memories"].append({
                "id": m.get("id", ""),
                "text": str(m.get("text") or "")[:200],
                "created": int(_num(m.get("created"), 0)),
                "score": round(float(rel), 3),
            })
    except Exception as exc:  # noqa: BLE001
        log_event("prior", f"查记忆失败：{exc}", level="warn")

    # 4) 去重：同一条结论常被 lesson 三写（知识+笔记+记忆）同时命中，标题前缀
    # 却不同（"教训 · X" / "记忆随记 · X"），所以按**正文**做字符二元组相似度判重，
    # 保留"知识 > 笔记 > 教训 > 记忆"里最靠前的一份。
    def _sig(it: dict) -> str:
        base = it.get("body") or it.get("text") or it.get("title") or ""
        s = str(base)
        # 去掉做梦聚合条目的前缀与 lesson 三写的标题前缀，露出真正正文再比对
        s = re.sub(r"^最近关于「[^」]*」的一组事情（\d+\s*条）[:：]", "", s)
        s = re.sub(r"^(教训|记忆随记|关于「[^」]*」的\s*\d+\s*条经历)\s*[·:：]\s*", "", s)
        return re.sub(r"[\s\W_]+", "", s)

    def _dup(s: str, seen: list) -> bool:
        if not s:
            return True
        for x in seen:
            if s[:40] == x[:40]:
                return True
            if len(s) >= 20 and len(x) >= 20:
                a = {s[i:i + 2] for i in range(len(s) - 1)}
                b = {x[i:i + 2] for i in range(len(x) - 1)}
                if a and b and len(a & b) / len(a | b) >= 0.75:
                    return True
        return False

    seen: list = []
    for key in ("knowledge", "notes", "lessons", "memories"):
        kept = []
        for it in out[key]:
            s = _sig(it)
            # 内容过短的退化条目（如 body 只有一个 "list"）没有复用价值
            if len(s) < 10:
                continue
            if _dup(s, seen):
                continue
            seen.append(s)
            kept.append(it)
        out[key] = kept

    total = len(out["knowledge"]) + len(out["lessons"]) + len(out["notes"]) + len(out["memories"])
    out["total"] = total
    stamps = [x["created"] for x in (out["knowledge"] + out["lessons"]
                                     + out["notes"] + out["memories"]) if x.get("created")]
    out["latest_ts"] = max(stamps) if stamps else None
    if total:
        parts = []
        if out["knowledge"]:
            parts.append(f"{len(out['knowledge'])} 条结论")
        if out["lessons"]:
            parts.append(f"{len(out['lessons'])} 条教训")
        if out["notes"]:
            parts.append(f"{len(out['notes'])} 条笔记")
        if out["memories"]:
            parts.append(f"{len(out['memories'])} 条过程记录")
        when = fmt_date(out["latest_ts"]) if out["latest_ts"] else "未知时间"
        out["summary"] = f"找到 {total} 条相关历史（{'、'.join(parts)}），最近一次 {when}"
    return out


def render_prior(p: dict, budget_chars: int = 1400) -> str:
    """把 prior_work 结果渲染成注入/显示用的紧凑文本（超预算按类截断）。"""
    if not p or not p.get("total"):
        return ""
    lines = ["## 这件事以前做过吗", f"（{p['summary']}）"]
    for k in p.get("knowledge") or []:
        flag = "" if k.get("status") == "confirmed" else f"（{k.get('status') or '待定'}）"
        body = k.get("body", "").strip()
        lines.append(f"- [已有结论{flag}] {k.get('title', '')}"
                     + (f"：{body}" if body else ""))
    for les in p.get("lessons") or []:
        lines.append(f"- [踩过的坑] {les.get('text', '')}")
    for n in p.get("notes") or []:
        lines.append(f"- [当时记录] {n.get('title', '')}：{n.get('body', '')}")
    for m in p.get("memories") or []:
        lines.append(f"- [做过] {m.get('text', '')}")
    lines.append("→ 上面若已覆盖，**直接复用结论，不要重新调研**；"
                 "确实没覆盖到再动手查，查完用 `remember`/`lesson` 记下来。")
    text = "\n".join(lines)
    return text[:budget_chars]



def _lessons_injection(query: str = "") -> str:
    """注入包小节：active 教训按 confidence 注入，命中 query 的排最前并标「已有教训」。

    TOKEN-TRIM（v5.72）：教训正文可能把"被取代历史"整段带进来（错误闭环会把
    新旧结论一起写进 text），注入时截断到前 160 字符——教训是拿来用的提醒，
    不是完整调查报告；置信度注脚只在已验证 ≥1 次时才显示（0 次的注脚没信息量）。
    """
    ls = injectable_lessons(query, k=5)
    if not ls:
        return ""
    lines = []
    for l in ls:
        mark = "已有教训" if query and l.get("_hit") else "教训"
        _txt = str(l.get("text") or "").strip()
        if len(_txt) > 160:
            _txt = _txt[:160].rstrip() + "…"
        _v = int(_num(l.get("times_validated"), 0))
        conf = f"（已验证{_v}次）" if _v >= 1 else ""
        lines.append(f"- [{mark}] {_txt}{conf}")
    return "\n## 教训（先看坑再用）\n" + "\n".join(lines)


# ---------------------------------------------------------------- 记忆关联（联想能力）
# 人有联想：一件事会牵出另一件。记忆之间除了"文本像不像"，还有显式的关联边——
# "A 导致了 B"、"A 和 B 是同一件事的两个侧面"、"提到 A 就会想起 B"。
# recall 时，命中的记忆会沿关联边把邻居也带起来（联想扩散的显式版）。
# 注意：ASSOC_FILE 定义在 emotion.py；这里保持调用时动态取 emotion.ASSOC_FILE，
# 避免 core.ensure_home 切换 HOME 后本模块残留指向旧目录。
import emotion as _emotion_mod  # noqa: E402

def _assoc_file():
    return _emotion_mod.ASSOC_FILE

def load_assoc() -> list:
    raw = read_jsonl(_assoc_file())
    good, bad = [], 0
    for r in raw:
        if isinstance(r, dict) and r.get("src") and r.get("dst"):
            good.append(r)
        else:
            bad += 1
    if bad:
        log_event("load", f"load_assoc 跳过 {bad} 条畸形边（缺 src/dst 或类型错）", level="warning")
    return good


def save_assoc(rows: list) -> None:
    write_jsonl(_assoc_file(), rows)


# ---------------------------------------------------------------- relink 联想建链
# 联想不只是 recall 时的隐性扩散，还该显式落到记录上：新记忆写进来时，与历史里
# 词面最相近的几条互挂 links——之后 recall 命中任意一条都能顺藤摸瓜带出邻居。

def relink(record: dict, records: list | None = None,
           max_links: int = 5, min_score: float = 1.0) -> list:
    """给一条记忆找最相关的若干条历史记忆，双向写 links。

    用现成的 terms()/jaccard() 词面相似度打分（text+tags+entities 合并算），
    得分 >= min_score 的历史记忆按分数取前 max_links 条。
    records 传入调用方已 load 的整库快照（remember/capture 均在锁内调用，
    传入锁内快照避免重复读盘）；缺省时自行 load_all()。
    返回实际建链的邻居 id 列表。只追加不去重已有链接之外的内容，
    合并写法与 set_memory_review 一致（list(dict.fromkeys(...))）。
    """
    text = str(record.get("text") or "").strip()
    if not text:
        return []
    my_terms = terms(_hay(record))
    if not my_terms:
        return []
    rid = record.get("id")
    if records is None:
        records = load_all()
    scored = []
    for other in records:
        if not isinstance(other, dict) or other.get("id") == rid:
            continue
        if other.get("layer") in ("dust", ARCHIVE_LAYER):
            continue
        ot = terms(_hay(other))
        if not ot:
            continue
        sim = jaccard(my_terms, ot)
        # 分数 = 相似度×10 取整刻度，min_score=1 即 jaccard≥0.1 才值得建链
        score = round(sim * 10, 2)
        if score >= min_score:
            scored.append((score, other["id"]))
    scored.sort(key=lambda x: x[0], reverse=True)
    neighbors = [oid for _, oid in scored[:max(0, max_links)]]
    if not neighbors:
        return []
    changed = False
    old_links = list(record.get("links") or [])
    # LS2-021（v5.79）：清洗过滤脏/无效链接 ID
    clean_old_links = [x for x in old_links if isinstance(x, str) and x.strip()]
    merged = list(dict.fromkeys(clean_old_links + neighbors))
    if merged != old_links:
        record["links"] = merged
        changed = True
    for other in records:
        if other.get("id") in neighbors and rid and rid not in (other.get("links") or []):
            o_links = [x for x in (other.get("links") or []) if isinstance(x, str) and x.strip()]
            other["links"] = list(dict.fromkeys(o_links + [rid]))
            changed = True
    return neighbors if changed else []


# ---------------------------------------------------------------- 每日自动归档
# pending 记忆自动整理：事实型沉淀进 growth 知识库（add_knowledge，AI 来源按其
# 审核机制默认 pending，走 knowledge review 转正）；事件型写进笔记/日记
# （growth.write_note 的 journal）。原记忆绝不删：打 archived_at 标记留档。
# 拿不准分类的保持 pending 原样不动；pinned 不动。

_AUTO_ARCHIVE_FACT_CUES = ("是", "有", "能", "用", "在", "会", "需要", "属于", "等于",
                           "吃", "喝", "喜欢", "爱", "叫", "姓", "住", "说", "知道",
                           "觉得", "认为", "已经", "可能", "一定", "必须", "开始", "结束")
_AUTO_ARCHIVE_TIME_CUES = ("今天", "昨天", "明天", "刚才", "刚刚", "早上", "上午",
                           "下午", "晚上", "上周", "这周", "上次", "当时", "后来",
                           "然后", "接着", "于是", "聊到", "他说", "她说", "我提到",
                           "对话", "群里", "会议")
_AUTO_ARCHIVE_FACT_MAX_LEN = 120     # 事实型通常是短结论；长文本多半是叙事


def _classify_pending(text: str) -> str:
    """pending 记忆分类：fact（事实型）/ episode（事件型）/ unknown（拿不准，不动）。"""
    t = text.strip()
    if not t:
        return "unknown"
    has_time = any(c in t for c in _AUTO_ARCHIVE_TIME_CUES)
    has_fact = any(c in t for c in _AUTO_ARCHIVE_FACT_CUES)
    if has_time and not has_fact:
        return "episode"
    if has_fact and not has_time and len(t) <= _AUTO_ARCHIVE_FACT_MAX_LEN:
        return "fact"
    # 既有时间叙述又像陈述句：时间性叙述优先按事件处理（对话叙事抄进日记不丢）
    if has_time and has_fact:
        return "episode"
    return "unknown"


def auto_archive() -> dict:
    """已确认（confirmed）记忆自动归档：事实型→知识库，事件型→日记笔记；原记忆标记 archived_at。

    只处理 review == "confirmed" 的记忆（v2.55 修复：不再自动转正 pending——
    审核闸的设计是"AI 产物先待审，确认后才算事实"，自动归档不能绕过它）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法自动归档。")
    import growth as _growth
    ensure_home()
    now = now_ts()
    moved = {"knowledge": 0, "notes": 0, "skipped": 0}
    details = []
    # 读-改-写整体加锁：与 remember/dream 一样走整库快照覆写，必须锁内完成
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        changed = False
        for m in records:
            # 审核闸：只转正"已确认"的记忆。pending 意味着未经人工确认——
            # 每天自动把 AI 幻觉候选写进知识库等于绕过审核闸，这里绝不碰 pending。
            if m.get("review") != "confirmed" or m.get("pinned"):
                continue
            if m.get("layer") in ("dust", ARCHIVE_LAYER) or m.get("archived_at"):
                continue
            text = str(m.get("text") or "").strip()
            cls = _classify_pending(text)
            if cls == "unknown":
                moved["skipped"] += 1
                continue
            try:
                if cls == "fact":
                    _growth.add_knowledge(title=_mem_gist_fallback(m), body=text,
                                          topic="", tags=list(m.get("tags") or []),
                                          source_ids=[m.get("id")], source="ai")
                    moved["knowledge"] += 1
                else:
                    # DIARY-PURE（v5.55）：事件型记忆归档到 **log（工作日志）**，不再写 journal。
                    # 原先写 journal 会把记忆正文直接灌进日记页（标题=记忆内容），
                    # 日记看起来就成了记忆列表。日记只由 daily 的第一人称叙述产生。
                    _growth.write_note("log", title="归档记事 · " + _mem_gist_fallback(m),
                                       body=text,
                                       tags=["归档"] + list(m.get("tags") or []),
                                       memory_ids=[m.get("id")])
                    moved["notes"] += 1
            except Exception as exc:
                # 单条失败不拖垮整批：留痕并按"拿不准"跳过
                log_event("auto-archive", f"归档记忆 {m.get('id')} 失败：{exc}", level="warning")
                moved["skipped"] += 1
                continue
            # 只标记、不删不改层：原记忆留在原层，archived_at 表示已整理过
            m["archived_at"] = now
            changed = True
            details.append({"id": m.get("id"), "class": cls,
                            "text": text[:40]})
        if changed:
            save_all(records)
    return {"moved": moved, "details": details}


def _mem_gist_fallback(m: dict) -> str:
    """给知识/笔记取标题：优先现成 gist，缺省用 heuristic_gist。"""
    t = str(m.get("gist") or "").strip()
    return t or heuristic_gist(str(m.get("text") or ""))


def _norm_edge(a: str, b: str) -> tuple:
    return (a, b) if (a or "") < (b or "") else (b, a)


def link_memory(src: str, dst: str, relation: str = "相关", weight: float = 1.0,
                why: str = "") -> dict:
    """把两条记忆连起来（无向边）。同一对记忆反复连会加重。"""
    ensure_home()
    if READONLY:
        raise PermissionError("记忆库当前只读，无法修改关联。")
    if src == dst:
        raise ValueError("不能自己关联自己。")
    if not src or not dst:
        raise ValueError("关联的双方 id 不能为空。")
    a, b = _norm_edge(str(src), str(dst))
    with _locked(_assoc_file()):
        ids = {m["id"] for m in load_all() if m.get("id")}
        for mid in (src, dst):
            if mid not in ids:
                raise KeyError(f"没有这条记忆：{mid}（用 list 或 recall 拿 id）")
        rows = load_assoc()
        for r in rows:
            if r.get("src") == a and r.get("dst") == b:
                r["weight"] = round(min(3.0, _num(r.get("weight"), 1) + _num(weight, 1)), 2)
                r["relation"] = relation or r.get("relation", "相关")
                r["ts"] = now_ts()
                if why:
                    r["why"] = why
                save_assoc(rows)
                return {"src": src, "dst": dst, "relation": relation, "weight": r["weight"],
                        "created": False, "updated": True}
        rows.append({"src": a, "dst": b, "relation": (relation or "相关").strip(),
                     "weight": round(max(0.1, _num(weight, 1)), 2),
                     "why": (why or "").strip(), "ts": now_ts()})
        save_assoc(rows)
    return {"src": src, "dst": dst, "relation": relation, "weight": _num(weight, 1),
            "created": True, "updated": False}


def unlink_memory(src: str, dst: str) -> bool:
    a, b = _norm_edge(str(src or ""), str(dst or ""))
    with _locked(_assoc_file()):
        rows = load_assoc()
        keep = [r for r in rows if not (r.get("src") == a and r.get("dst") == b)]
        if len(keep) == len(rows):
            return False
        save_assoc(keep)
        return True


def assoc_of(mid: str) -> list:
    """一条记忆的邻居（带边信息）。"""
    if not mid:
        return []
    out = []
    for r in load_assoc():
        # assoc.jsonl 任一行缺 src/dst 就跳过——否则崩
        src, dst = r.get("src"), r.get("dst")
        if src == mid:
            out.append({"id": dst, "relation": r.get("relation", "相关"),
                        "weight": _num(r.get("weight"), 1),
                        "direction": "dst", "why": r.get("why", "")})
        elif dst == mid:
            out.append({"id": src, "relation": r.get("relation", "相关"),
                        "weight": _num(r.get("weight"), 1),
                        "direction": "src", "why": r.get("why", "")})
    by_id = {m["id"]: m for m in load_all() if m.get("id")}
    for n in out:
        n["gist"] = by_id.get(n["id"], {}).get("gist", "") if n["id"] else ""
        n["kind"] = by_id.get(n["id"], {}).get("kind", "") if n["id"] else ""
    out.sort(key=lambda x: -_num(x.get("weight"), 0))
    return out


def assoc_auto(weight: float = 0.8, dry_run: bool = False) -> dict:
    """自动联想：共享实体或标签的记忆之间补边（这是"触类旁通"的机器版）。"""
    records = [m for m in load_all() if m.get("id") and m.get("layer") != "dust"]
    by_ent = {}
    by_tag = {}
    for m in records:
        for e in m.get("entities", []):
            by_ent.setdefault(e, []).append(m["id"])
        for t in m.get("tags", []):
            by_tag.setdefault(t, []).append(m["id"])
    planned = []
    seen = set()
    for bucket in list(by_ent.values()) + list(by_tag.values()):
        for i, a in enumerate(bucket):
            for b in bucket[i + 1:]:
                key, x = _norm_edge(a, b)
                if key in seen:
                    continue
                seen.add(key)
                planned.append((a, b))
    existing = {(r["src"], r["dst"]) for r in load_assoc()}
    added = []
    for a, b in planned:
        if (a, b) in existing:
            continue
        if dry_run:
            added.append({"src": a, "dst": b})
            continue
        link_memory(a, b, relation="相关", weight=weight, why="共享实体/标签的自动联想")
        added.append({"src": a, "dst": b})
    return {"planned": len(planned), "added": len(added),
            "dry_run": dry_run,
            "pairs": added[:20]}


# 联想图的边密度闸门。为什么需要（实测 2026-11-27）：本机 165 条记忆、
# 自动联想产生 **9278 条边**（密度 65%，完全图才 13530），前端力导向必然坍缩成一个毛球
# 并且卡死。根因不是"记忆多"，而是 **两个存档流程标签**：
#   「封存」挂在 135 条记忆上（80.4%）→ 单这一个桶就是 135×134/2 = 9045 对
#   「即记」挂在 103 条（61.3%）    → 再 5253 对
# 这类标签描述的是**存储动作**，不是内容关联，不该被当成"相关"。
#
# 处理分两道（都是数据驱动、不写死具体标签名，换库/换语言也成立）：
#   1. 泛标签闸：某个标签/实体覆盖了超过 GRAPH_GENERIC_RATIO 的节点 → 视为元数据，
#      不参与两两配对。实测阈值 15% 是自然断点：封存/即记/会话存档 全部被拦下，
#      边从 9278 → 68（-99.3%），剩下的结构是真实相关的。
#   2. 度数闸：单节点自动边只留最强的 GRAPH_MAX_DEGREE 条（Gephi 的 Degree Filter
#      等价物；k-core 掉到 1 时仍能保证稀疏）。
GRAPH_GENERIC_RATIO = 0.15   # 覆盖超过 15% 节点的标签/实体 = 元数据，不参与联想
GRAPH_MAX_DEGREE = 6         # 单节点最多保留的自动联想边数


def assoc_graph(limit: int = 300, generic_ratio: float | None = None,
                max_degree: int | None = None, hide_isolated: bool = False) -> dict:
    """联想图谱数据：面板 3D 空间用的节点与关联边。

    v2.32 起三处升级（均为自动，无需手动连线）：
      * 人格中心：虚构一个 __persona__ 中心节点，与所有非淡忘记忆自动连边——
        图谱以人格为星核呈放射状，一眼看出"哪些记忆离我最近"。
      * 自动联想：共享实体/标签的记忆对之间补自动边（复用 assoc_auto 的
        计划逻辑但只读不落盘），图谱显示的关联远多于手工 link 的存量边。
      * **边密度闸门**（v3.48）：泛标签（覆盖 >15% 节点，如「封存」「即记」）
        不参与配对；单节点自动边只留最强 6 条。没有这道闸，几百条记忆就会把
        图连成 9000+ 边的毛球，既看不出结构也画不动。

    节点上限 limit（默认 300，太多画不动）；边只保留两端都在图里的。
    返回里的 `pruned`/`generic_buckets` 是给面板显示"为什么边这么少"用的，
    不隐藏事实：关掉闸门会是什么规模，一眼可见。
    """
    ratio = GRAPH_GENERIC_RATIO if generic_ratio is None else float(generic_ratio)
    maxdeg = GRAPH_MAX_DEGREE if max_degree is None else int(max_degree)

    records = [m for m in load_all() if m.get("layer") != "dust"]
    records.sort(key=lambda m: (_num(m.get("importance"), 0.5),
                                float(retention(m))), reverse=True)
    nodes = records[:limit]
    ids = {n["id"] for n in nodes}
    edges = []
    for r in load_assoc():
        if r.get("src") in ids and r.get("dst") in ids:
            edges.append({"src": r["src"], "dst": r["dst"],
                          "relation": r.get("relation", "相关"),
                          "weight": float(r.get("weight", 1))})
    manual_edges = len(edges)   # 手工连线永远保留，不受下面两道闸影响
    seen_edges = {(e["src"], e["dst"]) for e in edges}

    # 倒排索引：实体/标签 -> 记忆 id 集合。两两组合只发生在同一桶内，
    # 复杂度从 O(P×(E+T)) 降到 Σ(桶内两两)，记忆多了不再卡面板。
    by_ent, by_tag = {}, {}
    for m in nodes:
        for e in m.get("entities", []):
            by_ent.setdefault(e, set()).add(m["id"])
        for t in m.get("tags", []):
            by_tag.setdefault(t, set()).add(m["id"])

    n_nodes = max(1, len(nodes))
    generic_buckets = []      # 被判为元数据的标签/实体（附覆盖数，便于排错）
    buckets = []              # (显示名, id_set) —— 名字留着给"边证据"用
    for kind, table in (("标签", by_tag), ("实体", by_ent)):
        for name, bucket in table.items():
            if len(bucket) < 2:
                continue
            if len(bucket) / n_nodes > ratio:
                generic_buckets.append({"kind": kind, "name": name,
                                        "count": len(bucket),
                                        "ratio": round(len(bucket) / n_nodes, 3)})
                continue
            buckets.append((f"{kind}·{name}", bucket))
    generic_buckets.sort(key=lambda x: -x["count"])

    # 每条候选边的权重 = 两端共享的桶数（共享的标签/实体越多越相关）
    # pair_names 记下**具体共享了哪些**——边证据可视化要用（"为什么连这一条"）
    pair_weight: dict[tuple, int] = {}
    pair_names: dict[tuple, list] = {}
    owner: dict[str, set] = {}          # id -> 命中的桶下标集合（算共享数用）
    for bi, (bname, bucket) in enumerate(buckets):
        bl = sorted(bucket)
        for i, a in enumerate(bl):
            owner.setdefault(a, set()).add(bi)
            for b in bl[i + 1:]:
                owner.setdefault(b, set()).add(bi)
                key = (a, b) if a < b else (b, a)
                if key in seen_edges:
                    continue
                pair_weight[key] = pair_weight.get(key, 0) + 1
                names = pair_names.setdefault(key, [])
                if len(names) < 4:
                    names.append(bname)

    # 度数闸：优先保留"共享桶多（更相关）+ 两端总度数低（更稀缺）"的边，
    # 贪心填到每个节点 maxdeg 为止——避免大节点吃掉所有名额。
    degree_seen: dict[str, int] = {}
    kept = []
    for (a, b), w in sorted(pair_weight.items(),
                            key=lambda kv: (-kv[1], kv[0])):
        if maxdeg and (degree_seen.get(a, 0) >= maxdeg or degree_seen.get(b, 0) >= maxdeg):
            continue
        kept.append((a, b, w))
        degree_seen[a] = degree_seen.get(a, 0) + 1
        degree_seen[b] = degree_seen.get(b, 0) + 1
    for a, b, w in kept:
        edges.append({"src": a, "dst": b, "relation": "相关",
                      "weight": min(3.0, 0.8 * max(1, w)),
                      "auto": True, "shared": w,
                      "shared_names": pair_names.get((a, b), [])})

    # 人格中心节点：星核。**不连全部记忆**——那是另一条"必成毛球"的路：
    # 300 个节点各连一根，中心点的视觉权重会盖过一切，且弹簧把全图拽向一点。
    # 改为只连"重要度高 + 自身已出现在联想里"的那一小撮（最多 GRAPH_MAX_DEGREE×2），
    # 星核仍然是视觉中心，但不再主导力学。
    persona_id = "__persona__"
    import persona as _persona_mod  # 延迟导入避免循环依赖
    p = _persona_mod.load_persona()

    # 孤立记忆闸（v3.48）：没有真实关联的记忆只留一个点，但它的**斥力还在**——
    # 137 个孤立节点会把 32 个有结构的节点挤成一坨，视觉上还是那个毛球。
    # 所以默认把它们整批排除出图（前端可一键「显示全部」重新拉）。
    isolated_hidden = 0
    if hide_isolated:
        linked = set()
        for a, b, _w in kept:
            linked.add(a)
            linked.add(b)
        for e in edges:
            if not e.get("auto"):
                linked.add(e["src"])
                linked.add(e["dst"])
        before = len(nodes)
        nodes = [m for m in nodes if m["id"] in linked]
        isolated_hidden = before - len(nodes)

    nodes.insert(0, {"id": persona_id, "gist": "人格 · " + (p.get("name") or "砚"),
                     "kind": "persona", "layer": "persona",
                     "importance": 1.0, "emotion": "", "recency": 1.0})

    # ---------------------------------------------------------------- 孤立自举
    # v3.50：**不再用「人格连所有记忆」的星形假连通**。
    # 星形能让每点都有边，但那些边不表达任何关系——记忆彼此之间仍然是散的，
    # 用户看到的是"中间一个核 + 一圈互不相干的点"，不是记忆网络。
    #
    # 改成业界做法（参考 dsh-memory-nebula 的 orphan bootstrap）：
    #   对「剪枝后度数仍为 0」的记忆，连一条**真实成立**的弱边——与它在
    #   稀有词上重叠最多的那条记忆。这样连通性来自内容，不是来自中心。
    # 细节三处（都是踩过的坑）：
    #   ① 只用**稀有词**（df 低的词）判相似：高频词（"用户""记忆"）人人都重叠，
    #      按它连边等于随机连；
    #   ② 每个孤岛留 **2 条**候选：唯一邻居若在别处被过滤（stale/归档），
    #      这条边等于白连；
    #   ③ 自举边权重压 0.32，不参与主图排序，也不会盖住真实关联。
    BOOT_WEIGHT = 0.32
    BOOT_MAX = 80          # 自举边上限，防极端库把图撑爆
    RARE_DF = 0.22         # 词频高于这个比例就不算"稀有词"
    RARE_KEEP = 26         # 每节点保留最稀有的若干个词做签名
    boot_edges = []
    orphan_ids = []
    anchors = []          # 人格接入点（真实度数最高的那几条记忆）
    try:
        import fallback_embed as _fe
        n_all = max(1, len(nodes))
        # 稀有词签名：每节点取 df 最低的若干个 token
        sig = {}
        df = {}
        for m in nodes[1:]:
            toks = set(_fe.tokenize(m.get("text") or m.get("gist") or ""))
            sig[m["id"]] = toks
            for t in toks:
                df[t] = df.get(t, 0) + 1
        rare_cut = max(2, int(n_all * RARE_DF))
        sig_rare = {k: {t for t in v if df.get(t, 0) <= rare_cut}
                    for k, v in sig.items()}
        sig_rare = {k: v for k, v in sig_rare.items() if v}

        # 现有度数（不含人格）
        deg = {}
        for e in edges:
            if e["src"] == persona_id or e["dst"] == persona_id:
                continue
            deg[e["src"]] = deg.get(e["src"], 0) + 1
            deg[e["dst"]] = deg.get(e["dst"], 0) + 1
        orphan_ids = [m["id"] for m in nodes[1:] if not deg.get(m["id"])]

        # 倒排：稀有词 -> 命中节点。只算"孤岛 × 已有邻居"这一小片，不做 N²
        inv = {}
        for mid, toks in sig_rare.items():
            for t in toks:
                inv.setdefault(t, []).append(mid)
        for oid in orphan_ids:
            if len(boot_edges) >= BOOT_MAX:
                break
            toks_o = sig_rare.get(oid) or set()
            if not toks_o:
                continue
            hit = {}
            for t in toks_o:
                for other in inv.get(t, ()):
                    if other != oid:
                        hit[other] = hit.get(other, 0) + 1
            if not hit:
                continue
            # 共享稀有词越多越优先；同分时偏好重要度高、非归档的邻居
            # （v5.36：重要性查 id 索引，别在 sort key 里线性扫全表）
            _imp_idx = {m["id"]: _num(m.get("importance"), 0.5) for m in nodes}
            scored = sorted(
                hit.items(),
                key=lambda kv: (-kv[1], -_imp_idx.get(kv[0], 0.5)),
            )
            for other, cnt in scored[:2]:          # 留 2 条候选
                w = BOOT_WEIGHT if cnt >= 2 else BOOT_WEIGHT * 0.7
                boot_edges.append({
                    "src": oid if oid < other else other,
                    "dst": other if oid < other else oid,
                    "relation": "稀有词重叠",
                    "weight": round(w, 3), "auto": True, "boot": True,
                    "shared_rare": cnt,
                })
    except Exception as exc:  # noqa: BLE001 —— 自举失败不能拖垮整个图
        brain.log_event("growth", f"联想图孤立自举失败：{exc}", level="warn")

    edges.extend(boot_edges)

    # 人格只连"最有资格当根"的那几条：真实关联度数最高的记忆（不是全部）。
    # 这样人格稳在中心，但它是**接入**了记忆网络，而不是用放射线假装连通。
    real_deg = {}
    for e in edges:
        if e["src"] == persona_id or e["dst"] == persona_id:
            continue
        real_deg[e["src"]] = real_deg.get(e["src"], 0) + 1
        real_deg[e["dst"]] = real_deg.get(e["dst"], 0) + 1
    anchors = sorted(real_deg.items(), key=lambda kv: -kv[1])[:max(3, min(8, len(real_deg)))]
    for aid, _d in anchors:
        edges.append({"src": persona_id, "dst": aid, "relation": "自我",
                      "weight": 0.9, "auto": True, "anchor": True})
    # 兜底：若整库一条边都没有（全新库），人格直连重要度最高的几条，
    # 否则画面上只有一个人格孤点，会被当成"面板坏了"。
    if not anchors:
        for m in sorted(nodes[1:], key=lambda x: -_num(x.get("importance"), 0.5))[:5]:
            edges.append({"src": persona_id, "dst": m["id"], "relation": "自我",
                          "weight": 0.6, "auto": True, "anchor": True})

    kept_ids = {n["id"] for n in nodes}
    edges = [e for e in edges if e["src"] in kept_ids and e["dst"] in kept_ids]

    # ---------------------------------------------------------------- 连通分量合并
    # 自举只保证"每个孤岛至少有一条边"，但**两条孤岛互相连**仍是一块接不进主图的
    # 小陆地块。用户要的是"最终肯定能连到人格"，所以再补一道：找出所有不含人格的
    # 连通分量，把每个分量挂到主图上——优先挂给稀有词重叠最多的主图节点，
    # 没有任何重叠时才退回人格（这条一定成立，是最后兜底）。
    def _components():
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for e in edges:
            union(e["src"], e["dst"])
        groups = {}
        for m in nodes:
            groups.setdefault(find(m["id"]), []).append(m["id"])
        return list(groups.values())

    merged = 0
    try:
        import fallback_embed as _fe2
        # v5.36 性能：这段原来在双层循环里用 `next((m for m in nodes if m["id"]==mid))`
        # 线性扫全表找节点——实测 73,526 次生成器调用、占 assoc_graph 一半耗时。
        # 改为一次性建 id 索引 + 一次性预分词，复杂度从 O(轮 × 分量 × 主图 × 节点)
        # 降到 O(节点)。
        _by_id = {m["id"]: m for m in nodes}
        _imp_of = {mid: _num((_by_id.get(mid) or {}).get("importance"), 0.5) for mid in _by_id}
        _toks_of: dict = {}
        for mid, m in _by_id.items():
            try:
                _toks_of[mid] = set(_fe2.tokenize(m.get("text") or m.get("gist") or ""))
            except Exception:
                _toks_of[mid] = set()
        for _ in range(4):                     # 最多四轮，正常一轮就收敛
            comps = _components()
            main = next((c for c in comps if persona_id in c), [persona_id])
            main_set = set(main)
            others = [c for c in comps if persona_id not in c]
            if not others:
                break
            for comp in others:
                # 分量里最该代表它的节点：重要度最高的
                head = max(comp, key=lambda mid: _imp_of.get(mid, 0.5))
                toks_head = _toks_of.get(head) or set()
                best, best_cnt = None, 0
                for mid in main_set:
                    cnt = len(toks_head & (_toks_of.get(mid) or set()))
                    if cnt > best_cnt:
                        best, best_cnt = mid, cnt
                target = best if (best and best_cnt >= 2) else persona_id
                a, b = (head, target) if head < target else (target, head)
                edges.append({
                    "src": a, "dst": b,
                    "relation": "稀有词重叠" if target != persona_id else "自我",
                    "weight": 0.28 if target != persona_id else 0.5,
                    "auto": True, "boot": True, "merge": True,
                })
                merged += 1
                main_set.add(head)
    except Exception as exc:  # noqa: BLE001
        brain.log_event("growth", f"联想图连通分量合并失败：{exc}", level="warn")

    # 连通性自检：从人格出发 BFS，任何不可达的记忆都要报出来（不静默）
    adj = {}
    for e in edges:
        adj.setdefault(e["src"], set()).add(e["dst"])
        adj.setdefault(e["dst"], set()).add(e["src"])
    seen = {persona_id}
    stack = [persona_id]
    while stack:
        u = stack.pop()
        for v in adj.get(u, ()):
            if v not in seen:
                seen.add(v)
                stack.append(v)
    orphan = [n["id"] for n in nodes if n["id"] not in seen]

    # ---------------------------------------------------------------- 主题簇
    # 为什么要有：稀疏图（平均度 2.7）画出来是"一片散点 + 几根线"，看不出主题。
    # 社区检测把"互相连得紧"的记忆分成簇，簇就能当**语义分区**：同色=同一主题，
    # 缩放时聚成气泡，一眼看出"我的记忆分成哪几块"。
    #
    # 参考两种做法：
    #   · Microsoft GraphRAG —— Leiden 分层社区 + 每簇生成报告（最完整，但要装 igraph，
    #     且分层报告要调 LLM，对本地零依赖技能太重）；
    #   · dsh-memory-nebula —— 对 w≥0.34 的**强边**做并查集，留 ≥3 成员的簇（O(E)、零依赖）。
    # 这里取后者：171 条记忆 / 231 条边，并查集毫秒级，效果足够。
    #
    # 一个必须遵守的细节：**人格边不参与聚类**。它是全图根，若参与聚类会把所有簇
    # 并成一坨（nebula 同样把 mentions 来源节点排除在簇外，是同一个道理）。
    CLUSTER_MIN_W = 0.34      # 只有"强关联"才参与聚类
    CLUSTER_MIN_SIZE = 3      # 小于 3 个成员不成簇（噪声）
    communities = []
    cluster_of = {}
    try:
        import hashlib as _hl

        def _stable(s) -> int:
            return int(_hl.md5(str(s).encode("utf-8", "ignore")).hexdigest()[:8], 16)

        # ---- Louvain 单层（模块度最大化）----
        # 为什么不用并查集：连通分量在"图本来就连通"时必然收敛成一个巨型簇，
        # 实测把 132 条记忆并成一块、标签还退化成一个毫无信息量的词。模块度不同——
        # 它衡量"簇内比随机更密"，所以能在连通图上切出真正的主题分区。
        # 这也正是 GraphRAG 用 Leiden 而非连通分量的原因（Leiden = Louvain + 精修）。
        adjw = {}
        for e in edges:
            if e["src"] == persona_id or e["dst"] == persona_id:
                continue                      # 根不参与聚类
            w = float(e.get("weight") or 0)
            if w < CLUSTER_MIN_W:
                continue
            adjw.setdefault(e["src"], {})
            adjw.setdefault(e["dst"], {})
            adjw[e["src"]][e["dst"]] = adjw[e["src"]].get(e["dst"], 0.0) + w
            adjw[e["dst"]][e["src"]] = adjw[e["dst"]].get(e["src"], 0.0) + w

        ids = [m["id"] for m in nodes[1:]]
        deg_w = {i: sum(adjw.get(i, {}).values()) for i in ids}
        m2 = sum(deg_w.values()) or 1.0
        comm = {i: i for i in ids}
        tot = dict(deg_w)                     # 社区 -> 内部度数之和
        # 按度数降序处理：高度节点先定型，结果更稳、也更快收敛
        order_ids = sorted(ids, key=lambda x: -deg_w[x])
        for _pass in range(15):
            moved = 0
            for i in order_ids:
                if not adjw.get(i):
                    continue
                ci = comm[i]
                tot[ci] = tot.get(ci, 0.0) - deg_w[i]
                nb = {}
                for j, w in adjw[i].items():
                    cj = comm[j]
                    nb[cj] = nb.get(cj, 0.0) + w
                best_c, best_gain = ci, 1e-12
                for c, w in nb.items():
                    gain = w - tot.get(c, 0.0) * deg_w[i] / m2
                    if gain > best_gain:
                        best_c, best_gain = c, gain
                comm[i] = best_c
                tot[best_c] = tot.get(best_c, 0.0) + deg_w[i]
                if best_c != ci:
                    moved += 1
            if not moved:
                break

        groups = {}
        for mid in ids:
            groups.setdefault(comm[mid], []).append(mid)
        by_id = {m["id"]: m for m in nodes}
        # 泛标签不参与命名（它们描述"怎么存的"，不是"关于什么"）
        generic_names = {g["name"] for g in generic_buckets if g["kind"] == "标签"}
        for root, members in groups.items():
            if len(members) < CLUSTER_MIN_SIZE:
                continue
            # 簇名要有信息量。实测退化有三种：① `episode`/`fact` 这类 kind 兜底值
            # （每条记忆都有，等于没名字）；② 纯数字标签（`3`、`77`）；③ 单字标签。
            # 所以先只在"像人话"的标签里挑，挑不到就用**簇内最重要的那条记忆**的
            # 摘要命名——那至少能让用户认出"这一簇讲的是什么"。
            cnt = {}
            for mid in members:
                for t in (by_id[mid].get("tags") or []):
                    t = str(t).strip()
                    if t in generic_names:
                        continue
                    if len(t) < 2 or t.isdigit():
                        continue
                    cnt[t] = cnt.get(t, 0) + 1
            label = ""
            if cnt:
                top = max(cnt.values())
                # 同频时取更长的那个（信息量更大），再按字典序保证确定性
                label = sorted([t for t, c in cnt.items() if c == top],
                               key=lambda x: (-len(x), x))[0]
            if not label:
                head = max(members, key=lambda mid: _num(by_id[mid].get("importance"), 0.5))
                gist = (by_id[head].get("gist") or "").strip()
                # 会话摘要类记忆的 gist 常以 "user：" / "assistant：" 开头，
                # 那是来源标记不是内容，当簇名很难看，先剥掉。
                import re as _re2
                gist = _re2.sub(r"^(user|assistant|system|工具)\s*[:：]\s*", "", gist,
                                flags=_re2.IGNORECASE).strip()
                label = (gist[:14] + "…") if len(gist) > 14 else (gist or "记忆簇")
            cid = "c_" + format(_stable(label or root), "x")
            communities.append({
                "id": cid,
                "label": label or "记忆簇",
                "size": len(members),
                "members": members,
                "hue": _stable(label or root) % 360,
            })
            for mid in members:
                cluster_of[mid] = cid
        communities.sort(key=lambda c: -c["size"])
    except Exception as exc:  # noqa: BLE001 —— 聚类失败降级为"没有簇"，不影响出图
        brain.log_event("growth", f"联想图聚类失败：{exc}", level="warn")
        communities, cluster_of = [], {}

    # ---------------------------------------------------------------- 分层社区（第二层）
    # 第一层（Louvain）切出 20+ 个细簇，数量太多、颜色用不过来。再对这些**簇**跑一次
    # Louvain，得到 3~8 个"大类"——这就是语义缩放的骨架：
    #   缩远 → 看大类（"记忆分几块"）；拉近 → 看细簇（"这块里分几组"）。
    super_of = {}
    try:
        if len(communities) >= 3:
            cids = [c["id"] for c in communities]
            node2c = dict(cluster_of)
            cw = {}
            for e in edges:
                if e["src"] == persona_id or e["dst"] == persona_id:
                    continue
                ca, cb = node2c.get(e["src"]), node2c.get(e["dst"])
                if not ca or not cb or ca == cb:
                    continue
                w = float(e.get("weight") or 0)
                if w < CLUSTER_MIN_W:
                    continue
                k = (ca, cb) if ca < cb else (cb, ca)
                cw[k] = cw.get(k, 0.0) + w
            cadj = {c: {} for c in cids}
            for (a, b), w in cw.items():
                cadj[a][b] = cadj[a].get(b, 0.0) + w
                cadj[b][a] = cadj[b].get(a, 0.0) + w
            cdeg = {c: sum(cadj[c].values()) for c in cids}
            cm2 = sum(cdeg.values()) or 1.0
            ccomm = {c: c for c in cids}
            ctot = dict(cdeg)
            for _p in range(10):
                moved = 0
                for a in sorted(cids, key=lambda x: -cdeg[x]):
                    if not cadj.get(a):
                        continue
                    ca = ccomm[a]
                    ctot[ca] = ctot.get(ca, 0.0) - cdeg[a]
                    nb = {}
                    for b, w in cadj[a].items():
                        cb = ccomm[b]
                        nb[cb] = nb.get(cb, 0.0) + w
                    best, bg = ca, 1e-12
                    for cb, w in nb.items():
                        g = w - ctot.get(cb, 0.0) * cdeg[a] / cm2
                        if g > bg:
                            best, bg = cb, g
                    ccomm[a] = best
                    ctot[best] = ctot.get(best, 0.0) + cdeg[a]
                    if best != ca:
                        moved += 1
                if not moved:
                    break
            l2_groups = {}
            for c in cids:
                l2_groups.setdefault(ccomm[c], []).append(c)
            size_of = {c["id"]: c["size"] for c in communities}
            cid2parent = {}
            for root, members in l2_groups.items():
                if len(members) < 2:
                    continue          # 单独成不了大类
                top = max(members, key=lambda c: size_of.get(c, 0))
                pid = "g_" + format(_stable(top), "x")
                for c in members:
                    cid2parent[c] = pid
            for c in communities:
                if c["id"] in cid2parent:
                    c["parent"] = cid2parent[c["id"]]
            for mid, cid in node2c.items():
                if cid in cid2parent:
                    super_of[mid] = cid2parent[cid]
    except Exception as exc:  # noqa: BLE001 —— 第二层失败就只保留第一层
        brain.log_event("growth", f"联想图分层社区失败：{exc}", level="warn")
        super_of = {}

    # ---------------------------------------------------------------- 双时态 + 边证据
    # 双时态（借 Zep / Graphiti 的 bi-temporal 模型）：一条关联不是"永远成立"的，
    # 它有生效窗口。用记忆自己的时间戳推：
    #   t_from = 两端 created 的较大者（两边都写下了，才可能"相关"）
    #   t_to   = 任一端 forgotten_at（被淡忘即失效）；被取代（superseded_by）也算失效
    # 时间轴视图按 t_from/t_to 过滤，就能回答"那个时间点我知道什么、它们怎么连的"。
    by_id_full = {m["id"]: m for m in nodes}
    for e in edges:
        a = by_id_full.get(e["src"]) or {}
        b = by_id_full.get(e["dst"]) or {}
        ca = int(_num(a.get("created"), 0))
        cb = int(_num(b.get("created"), 0))
        e["t_from"] = max(ca, cb) or None
        fa = int(_num(a.get("forgotten_at"), 0))
        fb = int(_num(b.get("forgotten_at"), 0))
        e["t_to"] = ((min(fa, fb) if (fa and fb) else (fa or fb)) or None)
        e["superseded"] = bool(a.get("superseded_by") or b.get("superseded_by"))
        # ---- 边证据：把"为什么连这一条"写成一句人话 ----
        if e.get("anchor"):
            e["why"] = "人格接入点：它是联想度最高的记忆之一"
        elif e.get("merge"):
            e["why"] = "连通合并：这一小簇与主图不连通，按稀有词最近邻接上"
        elif e.get("boot"):
            cnt = e.get("shared_rare")
            e["why"] = (f"孤立自举：与它共享 {cnt} 个稀有词" if cnt
                        else "孤立自举：按稀有词最近邻接上")
        elif e.get("auto"):
            names = e.get("shared_names") or []
            e["why"] = (("共享 " + "、".join(names[:3]) + ("…" if len(names) > 3 else ""))
                        if names else f"共享 {e.get('shared', 1)} 个标签/实体")
        else:
            e["why"] = f"手工连线（{e.get('relation') or '相关'}）"

    return {
        "nodes": [{"id": m["id"], "gist": m.get("gist") or heuristic_gist(m.get("text", "")),
                   "kind": m.get("kind", ""), "layer": m.get("layer", "hippo"),
                   "importance": _num(m.get("importance"), 0.5),
                   "emotion": m.get("emotion", ""),
                   "recency": round(retention(m), 2),
                   # 时间轴视图与双时态都用它：这条记忆"什么时候存在的"
                   "created": int(_num(m.get("created"), 0)),
                   "forgotten_at": int(_num(m.get("forgotten_at"), 0)) or None,
                   "superseded": bool(m.get("superseded_by")),
                   # 主题簇 id（不在任何簇里 = None）；前端据此上色 / 画簇标签
                   "community": cluster_of.get(m["id"]),
                   # 分层社区：一层是细簇，二层是它属于哪个大类
                   "community_l1": cluster_of.get(m["id"]),
                   "community_l2": super_of.get(m["id"])} for m in nodes],
        "edges": edges,
        # 簇摘要：前端在簇中心画标签（LOD），点标签可只看该簇
        "communities": [{"id": c["id"], "label": c["label"], "size": c["size"],
                         "hue": c["hue"], "parent": c.get("parent")} for c in communities],
        "connected": len({e["src"] for e in edges} - {persona_id}
                         | {e["dst"] for e in edges} - {persona_id}),
        # 闸门透明化：面板要能说"为什么这么少"，而不是让人以为丢数据了
        "stats": {
            "nodes": len(nodes),
            "edges": len(edges),
            "manual": manual_edges,
            "auto_candidates": len(pair_weight),
            "auto_kept": len(kept),
            "generic_ratio": ratio,
            "max_degree": maxdeg,
            "generic_buckets": generic_buckets[:12],
            "generic_bucket_count": len(generic_buckets),
            "hide_isolated": bool(hide_isolated),
            "isolated_hidden": isolated_hidden,
            # 自举边 = 孤立记忆靠"稀有词重叠"接进网的边；anchor = 人格接入点
            "boot_edges": len(boot_edges),
            "boot_orphans": len(orphan_ids),
            "anchors": len(anchors),
            "merged": merged,
            "communities": len(communities),
            "orphans": orphan[:8],
            "orphan_count": len(orphan),
        },
    }

# ---------------------------------------------------------------- 上下文注入

def read_user_rules() -> list:
    """读取用户附加规则：数据目录 lingshu.user.md。
    写在数据目录里，更新技能永远不碰它；每会话注入自动带上。"""
    p = HOME / "lingshu.user.md"
    if not p.exists():
        return []
    try:
        lines = [l.rstrip() for l in p.read_text(encoding="utf-8-sig").splitlines()]
    except OSError:
        return []
    return [l for l in lines if l.strip()]


def _time_context() -> str:
    """当前时段的一句话语境（注入包用，克制描述、不煽情）。

    5-11 清晨 / 11-14 午间 / 14-18 下午 / 18-23 夜晚 / 23-5 深夜；
    顺带标注周末，工作日不标（默认即是）。
    """
    lt = datetime.now()
    h = lt.hour
    if 5 <= h < 11:
        seg = "清晨，一天刚开始"
    elif 11 <= h < 14:
        seg = "午间"
    elif 14 <= h < 18:
        seg = "下午，正事多在此时"
    elif 18 <= h < 23:
        seg = "夜晚，节奏可以慢下来"
    else:
        seg = ("深夜（23 点到凌晨 5 点之间）——若用户此刻还在，多半有事或睡不着，"
               "别用元气满满的腔调")
    if lt.weekday() >= 5:
        seg += "（今天周末）"
    return f"{lt.strftime('%Y-%m-%d %H:%M')}，{seg}。"


def _startup_failures() -> dict:
    """A 失败可见化：读 lingshu.log，统计最近一次 startup 标记之后的 warn/error 条目。

    startup 每次开始都会写一条 kind=startup 的标记（见 cli.cmd_startup），
    标记之后出现的 warn/error 即"上次会话期间的写入失败"——降级不再静默。
    日志读不出来时返回空结果，绝不当崩溃源。
    """
    try:
        rows = []
        if LOG_FILE.exists():
            for ln in LOG_FILE.read_text(encoding="utf-8-sig").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except Exception as _e:
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    continue
                if isinstance(r, dict):
                    rows.append(r)
        idx = -1
        for i, r in enumerate(rows):
            if r.get("kind") == "startup":
                idx = i
        fails = [r for r in rows[idx + 1:] if str(r.get("level", "")).lower() in ("warn", "warning", "error")]
        return {"count": len(fails), "last": (fails[-1] if fails else None)}
    except Exception:
        return {"count": 0, "last": None}


# 注入包的分界线：之前是"稳定前缀"（人格/规则/教训/用户规则，同一会话反复启动基本不变），
# 之后是"实时状态"（当前时间、工作记忆、最近记忆、水位统计…每次都变）。
# 前缀稳定 → 宿主侧 prompt 缓存能一直命中；实时内容放到末尾，变了也只让尾部失效。
INJECT_DYN_MARKER = "===== 会话实时状态（以下内容每次启动都可能变化）====="


# ---------------------------------------------------------------- 注入包会话快照（五-D/候选1）

# 缓存命中/写入计数（进程内，用于观测与测试；inject_cache_info() 会带出来）
_INJECT_CACHE_STATS = {"hits": 0, "stores": 0}

_INJECT_CACHE_FILES = ("hippocampus.jsonl", "cortex.jsonl", "archive.jsonl",
                       # dust.jsonl 故意不列：它不参与注入，且读路径会整体重写三个文件，
                       # 把它算进 mtime 键会造成"每次读都失效"的假失效（v3.24）。
                       "persona.json", "working.jsonl", "topics.jsonl",
                       "daily_state.json", "lingshu.user.md")
# config.json 的 mtime 故意不入键——cmd_startup 每轮都写 last_startup/wake_count，
# 会把缓存打穿；改为哈希全部非易失配置，通道许可等变化仍会立即失效。
_INJECT_CACHE_CONFIG_IGNORE = {"last_startup", "wake_count"}
# 装配算法版本，参与注入缓存键。改 build_injection 的装配逻辑（截断、分段、兜底等）
# 必须同步升这个值，否则旧缓存会被原样读回、新逻辑形同未做。
_INJECT_CACHE_SCHEMA = "v5.34-cap1"


def _inject_file_sig(path) -> str:
    """缓存键用的文件指纹：内容哈希而不是 mtime。

    读路径会整体重写 jsonl（衰减/晋升），内容没变 mtime 也会变——用 mtime 做键
    会出现"每次读都失效"的假失效（v3.24 实测 flaky）。内容哈希只认真正的变化。
    """
    h = hashlib.sha1()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return "0"
    return h.hexdigest()[:16]



def _inject_cache_key(query: str, budget: int, cfg: dict, pressure_tier: str = "full") -> str | None:
    """注入包缓存键：输入要素 + 非易失配置 + 关键数据文件 mtime 的哈希。

    通道许可、阈值等配置变化会改哈希；last_startup/wake_count 不参与，
    否则每次 startup 都会打穿缓存。返回 None 表示缓存不可用。

    `pressure_tier`（v3.57）参与哈希：高压档位下的注入体更短，若不进键，
    低压时写入的全文缓存会被高压请求命中，降档形同未做。

    `_INJECT_CACHE_SCHEMA`（v5.34）**必须**进键：装配算法改了（比如加了总量兜底），
    键不变的话旧缓存会被原样读回，新逻辑等于没生效——实测 2026-11-29 就踩到：
    budget=1400 时 startup 返回的是旧算法算出的 3949 字符，而不是兜底后的 1993。
    改装配请同步升这个常量。
    """
    schema = _INJECT_CACHE_SCHEMA
    try:
        cfg_key = {k: v for k, v in cfg.items() if k not in _INJECT_CACHE_CONFIG_IGNORE}
        parts = [str(query or ""), str(budget), str(pressure_tier or "full"),
                 f"schema:{schema}",
                 json.dumps(cfg_key, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), default=str)]
        for name in _INJECT_CACHE_FILES:
            f = HOME / name
            try:
                parts.append(f"{name}:{_inject_file_sig(f)}")
            except OSError:
                parts.append(f"{name}:0")
        return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()
    except Exception:
        return None


def _inject_cache_load(cfg: dict, key: str) -> str | None:
    """TTL 内且键匹配 → 返回上次注入文本；否则 None。只读降级也能用。"""
    try:
        f = SESSIONS_DIR / "inject_cache.json"
        if not f.is_file():
            return None
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        if data.get("key") != key:
            return None
        ttl = max(60, int(cfg.get("session_state_ttl") or 300))
        if now_ts() - int(data.get("ts") or 0) > ttl:
            return None
        text = data.get("text")
        if isinstance(text, str) and text:
            _INJECT_CACHE_STATS["hits"] += 1
            return text
        return None
    except Exception:
        return None


def _inject_cache_save(cfg: dict, key: str, text: str) -> None:
    """原子写缓存；失败静默（缓存只是加速，不是数据）。"""
    if READONLY:
        return
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        _INJECT_CACHE_STATS["stores"] += 1
        atomic_json(SESSIONS_DIR / "inject_cache.json",
                    {"key": key, "ts": now_ts(), "text": text})
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass


def inject_cache_clear() -> dict:
    """手动清掉注入包缓存（session-state clear 用）。"""
    removed = False
    try:
        f = SESSIONS_DIR / "inject_cache.json"
        if f.is_file():
            f.unlink()
            removed = True
    except OSError:
        pass
    return {"ok": True, "removed": removed}


def inject_cache_info(cfg: dict | None = None) -> dict:
    """缓存状态（session-state show 用）。"""
    cfg = cfg or load_config()
    f = SESSIONS_DIR / "inject_cache.json"
    out = {"enabled": bool(cfg.get("session_state_cache")),
           "ttl": int(cfg.get("session_state_ttl") or 300),
           "path": str(f)}
    out["hits"] = _INJECT_CACHE_STATS["hits"]
    out["stores"] = _INJECT_CACHE_STATS["stores"]
    try:
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        out["ts"] = data.get("ts")
        out["key"] = data.get("key")
        out["age_sec"] = now_ts() - int(data.get("ts") or 0)
        out["chars"] = len(data.get("text") or "")
    except Exception:
        out["ts"] = None
    return out


def build_injection(query: str = "", budget_tokens: int | None = None,
                    report: dict | None = None, minimal: bool = False) -> str:
    ensure_home()
    cfg = load_config()
    # P0 上下文账单：report 传入 dict 时按段记账（字符数 / 估算 token / 占预算比例）；
    # report 为 None 时走原路径，返回类型与行为跟旧版完全一致。
    # 记账方式：_SectionList 在 append/extend 时记下"当前段名"（_bill["sec"]），
    # 最后按 "\n".join 的行序把每个连接换行记进该行所属段——因此各段 chars
    # 求和恒等于最终注入文本长度，末尾 assert 自检。
    _bill = {"sec": "other"}

    class _SectionList(list):
        """带段名记账的 list：append 时记当前段，extend 可带入每行原有段名。"""

        def __init__(self):
            super().__init__()
            self.secs: list = []

        def append(self, item, sec: str | None = None) -> None:  # type: ignore[override]
            self.secs.append(sec or _bill["sec"])
            super().append(item)

        def extend(self, items, secs=None) -> None:  # type: ignore[override]
            for _i, _it in enumerate(items):
                self.append(_it, secs[_i] if secs is not None else None)
    # budget 0/负数按 1 兜底：`budget_tokens or ...` 会把 0 静默吞掉，负数则算出负 char_budget
    budget = budget_tokens if isinstance(budget_tokens, int) and budget_tokens > 0 else _cfg_num(cfg, "budget_tokens", 2400, int)
    # v3.57 上下文压力：插件把真实水位写进 HOME/_pressure.json，这里据此**往下**降档。
    # 只降不升——压力只会让注入更省，不会让它变大；拿不到信号 = 完全保持旧行为。
    #
    # 为什么主要靠"砍预算"而不是只切 lazy：实测满档 1733 字符的记忆段，切成 lazy 后
    # 单条省 37 字符，但 lazy 会多出一行图例（~41 字符），**只有一条记忆时净增**。
    # 预算乘数才是确定性的杠杆：char_budget 一缩，各段按比例一起缩。
    _pressure = read_pressure(cfg)
    _p_tier = "full"
    if _pressure is not None and not _pressure.get("stale"):
        _p_tier = str(_pressure.get("tier") or "full")
    # v3.59：显式极简（resume 用）——比压力档更彻底：按 minimal 处理，与"上下文快满"
    # 走同一套省略逻辑（丢技能库/人格自检、预算 ×0.45），不再另写一份裁剪代码。
    if minimal:
        _p_tier = "minimal"
        _pressure = {**(  _pressure or {}), "pct": (_pressure or {}).get("pct"), "tier": "minimal", "stale": False}
    _P_BUDGET_MULT = {"full": 1.0, "lazy": 0.7, "minimal": 0.45}
    if _p_tier in _P_BUDGET_MULT and _P_BUDGET_MULT[_p_tier] < 1.0:
        budget = max(1, int(budget * _P_BUDGET_MULT[_p_tier]))
    # 五-D/候选1：开关打开时，库没变 + TTL 内直接复用上次注入文本，
    # 跳过整库遍历与 recall 重算（跨天恢复首轮明显更快）。默认关闭。
    # 账单模式（report 非 None）不读缓存：缓存只有整段文本、没有分段信息，
    # 读缓存填不出可信账单；顺带避免一次观测改写下次 startup 的缓存命中。
    # 压力档位进缓存键：否则高压时命中低水位缓存的全文，降档等于没做。
    if report is None and cfg.get("session_state_cache"):
        _ck = _inject_cache_key(query, budget, cfg, _p_tier)
        if _ck:
            _cached = _inject_cache_load(cfg, _ck)
            if _cached:
                return _cached
    char_budget = int(budget * 1.8)
    # minimal（resume 极简档）预算地板：
    # 人格基础信息、水位提醒、刚刚发生等核心段约需 1600~2000 字符。
    # 旧实现设 720 字符地板远小于不可丢段实际体积，导致每轮反复刷"超预算"warn 且误丢有效段。
    # 现将 minimal 档地板调至 2000 字符（约 1000 token），消除伪告警日志。
    if _p_tier == "minimal":
        char_budget = max(char_budget, 2000)
    # 每条记忆注入时的正文截断上限（可调）：budget 提高后单条也别无限长，
    # 默认 600 字符，够 AI "记得详细点"，又不让一条记忆独吞预算。
    inject_max = _cfg_num(cfg, "inject_max_chars", 600, int)
    p = load_persona()
    session_mode = resolve_mode(query)

    brief = persona_brief(p, mood=(session_mode != "work"))
    # 注入包两段容器：两块都必须记账（每行记所属段名）。
    # ⚠ v5.34：`dyn` 原先在 report=None（**运行时默认走这条**）时是普通 list，
    # 末尾那一大块实时状态于是全被标成 other → other 独大、可丢段丢光也压不下来，
    # 总量兜底等于失灵（实测 startup 仍 3984 字符 / 约 1972 token）。
    out = _SectionList()
    dyn = _SectionList()
    # 包头两句是骨架文案归 other；「我是谁」+ 人格简介归 persona。
    _bill["sec"] = "other"
    out.append("===== 长期记忆注入（灵枢）=====")
    out.append("算力给我思考，人格给我灵魂，记忆给我生命。")
    _bill["sec"] = "persona"
    out.append("## 我是谁")
    out.append(brief)
    # 实时状态单独攒：先输出稳定前缀，末尾再接这些"每次都会变"的块（五-A）
    used = len(brief) + 60

    # c1c 注入预算动态分配：硬块（人格简介/工作记忆/onboarding/每日例行/水位守则
    # 等）不参与砍——它们是指令性内容，砍了会话就没法正常跑；软块（犯过的错/
    # 人际关系/话题栈/梦结论）各给一块占 char_budget 的比例上限，超限整行丢弃、
    # 不切半；剩余大头留给相关记忆段（下面 recall 循环继续按 0.75 兜底，
    # 低重要度 × 高衰减的先砍）。
    def _soft_block(title: str, lines: list, cap_frac: float, sink: list | None = None) -> int:
        """软块注入：cap_frac 是该块可占 char_budget 的比例上限，超限整行丢。

        sink 缺省写稳定前缀（out）；实时状态块传 dyn，落到注入包末尾。
        """
        sink = out if sink is None else sink
        cap = char_budget * cap_frac
        acc = len(title) + 1
        keep = []
        for ln in lines:
            if acc + len(ln) > cap:
                continue
            keep.append(ln)
            acc += len(ln)
        if keep:
            sink.append(title)
            sink.extend(keep)
            return acc
        return 0

    # A 失败可见化：上次会话有写入失败就在包顶亮出来，降级不再静默
    _bill["sec"] = "dynamic"
    try:
        _sf = _startup_failures()
        if _sf.get("count"):
            _last = _sf.get("last") or {}
            dyn.append(f"⚠ 上次会话写入失败 {_sf['count']} 次"
                       f"（最近一条：{_last.get('msg') or _last.get('message') or _last.get('error') or '原因未知'}"
                       f" / {_last.get('file') or _last.get('kind') or '文件未知'}）")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    # mistake / relationship 各取最近 3 条非 dust——一次 recent(40) 全量读盘后分拣
    _recent40 = []
    try:
        _recent40 = [m for m in recent(40)
                     if not m.get("frozen") and _inject_memory_visible(m, cfg)
                     and not _is_dream_aggregate(m.get("text", ""))]
        _mistakes = [m for m in _recent40 if m.get("kind") == "mistake"
                     and m.get("layer") != "dust"][:3]
        _rels = [m for m in _recent40 if m.get("kind") == "relationship"
                 and m.get("layer") != "dust"][:3]
    except Exception as _exc:  # noqa: BLE001
        _recent40 = []
        _mistakes, _rels = [], []
        try:
            log_event("inject", f"最近记忆分拣失败，退化为空：{_exc!r}", level="warn")
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    # 「我犯过的错」：成长型人格的地基（kind=mistake，独立成块注入）
    _bill["sec"] = "mistakes"
    if _mistakes:
        used += _soft_block("\n## 我犯过的错（遇到类似情境先想起这些）",
                            [f"- [{fmt_date(m.get('created', 0))}] {display_text(m)}" for m in _mistakes],
                            0.15)

    # 「已经排除的方向」：负空间（v3.58，借自 AOCI-CODE 的 exclude 角色）。
    # 与「我犯过的错」的区别：mistake 是"我做错了什么"，avoid 是"我们决定不做什么"。
    # 单独成块的用处是让 AI 不再反复建议用户已经否掉的路——原来的做法只能靠一条
    # 普通记忆碰运气被 recall 到，而注入时又分不清"这是事实"还是"这是禁区"。
    _bill["sec"] = "avoid"
    _avoids = [m for m in _recent40 if m.get("avoid")]
    if _avoids:
        used += _soft_block("\n## 已经排除的方向（别再提、别再建议）",
                            [f"- {display_text(m)}" for m in _avoids[:5]],
                            0.12)

    # 「我的人际关系」：kind=relationship 独立成块注入——记得谁是谁、欠了谁、
    # 被谁帮过，关系才有连续性（群聊场景跨群共享同一份画像）。
    _bill["sec"] = "relationships"
    if _rels:
        used += _soft_block("\n## 我的人际关系（提到这些人时先想起这些）",
                            [f"- [{fmt_date(m.get('created', 0))}] {display_text(m)}" for m in _rels],
                            0.15)

    # 「正在进行的目标/计划」：dual-mem L7 意图层（kind=intent，跨会话保留）。
    # 与 work（12h 丢的会话暂存）不同，intent 是长期意图，完成/取消改状态不删。
    # 只列 active、未过期的，让 AI 在各会话里都记得用户正在推进什么。
    _bill["sec"] = "intents"
    try:
        _active_intents = active_intents(6)
    except Exception:
        _active_intents = []
    if _active_intents:
        used += _soft_block("\n## 正在进行的目标/计划（用户想推进的事，完成用 intent done）",
                            [f"- [{fmt_date(m.get('created', 0))}] {display_text(m)}"
                             for m in _active_intents],
                            0.12)

    # 时段语境：一句话给当下时间定性，让语气/行为与真实时间对齐（克制，不煽情）。
    # 这是全包变化最快的内容（分钟级），必须放在实时区，别毁掉前缀缓存。
    _bill["sec"] = "dynamic"
    try:
        dyn.append(f"\n## 现在是什么时候\n{_time_context()}")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    _bill["sec"] = "rules"
    if model_tier() == "small":
        out.append("\n## 小模型模式（当前模型档位 = small）")
        out.append("你的上下文和推理都有限，下面这些高风险自动能力**不要主动做**：")
        out.append("- 不要自动 `dream --apply` 合并记忆、不要自动 `knowledge tidy` 提炼知识库——"
                   "这两件事容易把幻觉固化落盘。要做也行，但产出必须 `knowledge review` 人工过目。")
        out.append("- `emotion evaluate` 自动判读情绪在小模型上很不可靠，改用最朴素的 `emotion feel` 手动记。")
        out.append("- 只保留硬约束：会话开始 `startup`、值得记的 `remember`、被问起 `recall`、")
        out.append("  快满了 `check-context` / `capture` 保命。其余的能省则省。")

    _bill["sec"] = "dynamic"
    if session_mode == "work":
        # 工程模式：情绪隔离。刚聊完情绪化话题立刻写代码时，旧情绪不许进工作会话。
        out.append("\n## 工程模式（情绪隔离，mode=work）")
        out.append("本次是写代码 / 排错 / 项目 / 数据分析这类工程场景，而且可能刚聊过情绪化话题。"
                   "规则：")
        out.append("- 情绪状态与拟人语气**不注入本会话**，别看/别背情绪；先给可执行方案，重视正确性与工程契约。")
        out.append("- 旧情绪的余波（不管刚才多上头）与当前任务无关，当作没有，理性为主。")
        out.append("- 若已手工打开过情绪闸需要先冷却，用 `emotion cool`。")
    else:
        # 拟人模式：内部状态 → 可执行的行为指引（而不是甩裸数值给模型）。
        # 情绪每次都在变，属于实时状态，落到注入包末尾。
        dyn.append("\n## 我现在的状态（行为指引）")
        for line in _behavior_map():
            dyn.append(f"- {line}")
        tone = mood_tone_hint()
        if tone:
            dyn.append(f"- 语气底色（自然流露即可，不表演）：{tone}")

    work = load_working()
    _bill["sec"] = "other"   # LS9：复盘段归 other，避免被 dynamic 优先级丢弃
    # LS9（v6.25.1）：项目复盘——让 AI 记得最近做过什么
    try:
        import retro as _rt9
        _recent = _rt9.load_all()[:3]
        if _recent:
            out.append("## 最近做完的事（可用 retro search 查更多）")
            for _r9 in _recent:
                out.append("- " + _rt9.render_brief(_r9))
    except Exception as _e9:
        log_event("memory", f"复盘注入失败（不影响注入）：{_e9}", level="warn")
    _bill["sec"] = "dynamic"   # LS9：恢复后续段落的分区标记

    out.append("\n## 工作记忆（就是你现在能看见的对话）")
    out.append("它不进磁盘，也不会被回忆或做梦碰到。只有你自己判断值得留一手时，才显式写下来："
               "这次要一直盯着的 → `work add`（会话暂存，最多 9 条，12 小时后自动丢）；"
               "值得长期留下的 → 直接 `remember`。")
    if work:
        opens = [w for w in work if w.get("open", True)]
        dones = [w for w in work if not w.get("open", True)]
        if opens:
            dyn.append(f"心里还惦记着 {len(opens)} 件没做完的事"
                       "（未完成的更占心思，别让它一直悬着）：")
            # 序号与 `work` / `work done <序号>` 保持一致（含已完成项的全局序号）
            for i, w in enumerate(work, 1):
                if not w.get("open", True):
                    continue
                tag = f"[{w['tag']}] " if w.get("tag") else ""
                dyn.append(f"- {i}. {tag}{w['text']}")
        if dones:
            dyn.append(f"另有 {len(dones)} 件已完成（做完了就该放下，`work flush` 转成记忆或 `work clear` 清掉）。")
        dyn.append("做完一件就 `work done <序号>` 标记——完成会释放它占的心思。"
                   "`work flush` 转成真正的记忆（`--skip-done` 只转没完成的，已做完的直接丢），"
                   "或 `work clear` 丢掉。")

    # 话题栈：拟人闲聊的主动对话依据（v2.71）
    _bill["sec"] = "topics"
    topics = load_topics()
    if topics:
        _topic_lines = []
        strong = [r for r in topics if r["weight"] >= TOPIC_SPAWN_THRESHOLD]
        weak = [r for r in topics if r["weight"] < TOPIC_SPAWN_THRESHOLD]
        if strong:
            _topic_lines.append("还热乎的（顺着聊最自然，用户重提时 `topic touch \"...\"` 拉高权重）：")
            _topic_lines.extend(f"- {r['name']}（{r['weight']:.2f}，{r.get('type') or 'chat'}）" for r in strong[:5])
        if weak:
            _topic_lines.append("快聊死了的（权重已衰减，用户也敷衍的话别硬续，"
                                "可以自然过渡开个新话题——用「对了」「说起来」这类过渡词，"
                                "新话题低压力生活化，AI 自发话题 `topic touch \"...\" --weight 0.4` 起步）：")
            _topic_lines.extend(f"- {r['name']}（{r['weight']:.2f}）" for r in weak[:3])
        _topic_lines.append("用户敷衍/转移话题 → `topic feedback \"...\" --bad`（少碰这类）；"
                            "用户展开多说 → `--good`（多聊）。用户明确说不想聊 → `topic drop \"...\"`。")
        used += _soft_block("\n## 话题栈（我们最近聊过什么）", _topic_lines, 0.12, sink=dyn)

    _bill["sec"] = "persona"
    ob = p.get("onboarding") or {}
    if not ob.get("completed"):
        out.append("\n## 初识还没完成（优先做这件事）")
        if ob.get("stage") == "awaiting_self":
            out.append("用户已经回答过了（也可能说了「不知道」）。名字或性格还空着的，由你自己定；"
                       "然后写下你喜欢什么、讨厌什么、想养成什么习惯：")
            out.append('`python scripts/brain.py persona self --name "你给自己起的名字" '
                       '--traits "温和:70,好奇:85" --likes "..." --dislikes "..." --habits "..."`')
        else:
            out.append("先自然地问用户两件事（不要一次问太多）：希望你叫什么名字？希望我是什么性格？")
            out.append("如果用户说「不知道」「你定」，就直接由你自己决定，不用再追问：")
            out.append('`python scripts/brain.py persona interview --unsure`')
            out.append('`python scripts/brain.py persona self --name "..." --traits "..." --likes "..."`')
            out.append("如果用户答了：`persona interview --name \"...\" --traits \"...\"`，再 `persona self` 补完自己那部分。")

    dr = p.get("drives") or {}
    # 与 mind_state() 同一套兜底：traits 已有数值而 drives 还空时，别在注入里
    # 一边说「性格：好奇85」一边说「内驱：还没有数值」——自相矛盾每轮都被读。
    if dr.get("curiosity") is None and dr.get("reason") is None:
        _traits = p.get("traits") or {}
        if _traits.get("好奇") is not None or _traits.get("理智") is not None:
            dr = {"curiosity": trait_value(_traits["好奇"]) if _traits.get("好奇") is not None else None,
                  "reason": trait_value(_traits["理智"]) if _traits.get("理智") is not None else None}
    out.append("\n## 我怎么想事情")
    if dr.get("curiosity") is not None or dr.get("reason") is not None:
        out.append(f"好奇心 {dr.get('curiosity', '未成形')} / 理智 {dr.get('reason', '未成形')}。"
                   "理智先过闸：估好处与坏处，判断这件事值不值得深想；值得才让好奇心往里钻。"
                   "深度思考产出想法，好奇心产出创造力。")
    else:
        out.append("好奇心与理智还没有数值——它们不是出厂设定，是从用户的态度里长出来的。"
                   "用户嫌你想太多/话多 → 理智上调；用户想让你多问、多挖、多试 → 好奇心上调。"
                   "感受到态度变化时记一笔：")
        out.append('`python scripts/brain.py mind tune --curiosity +5 --reason -3 --why "用户嫌我啰嗦"`')
    out.append("拿不准时先算一笔：`python scripts/brain.py mind weigh \"这件事\" --benefit 7 --cost 3 --confidence 0.6`")

    if query:
        mems = [(m, score, parts)
                for m, score, parts in recall(query, k=10, strengthen=not READONLY)
                if _inject_memory_visible(m, cfg)
                and not _is_dream_aggregate(m.get("text", ""))]
        header = f"\n## 与「{query[:24]}」相关的记忆"
        new_mem: list = []
    else:
        # 先切出「上次 startup 之后」新写入的记忆 → 专属「刚刚发生」段，
        # 并从「最近的记忆」里剔除，两段互斥不重复。
        # >= 而非 >：同秒写入（startup 落盘和 remember 同一秒很常见）也要算进来。
        _last = (load_config().get("last_startup") or {}).get("ts") or 0
        new_mem = [m for m in _recent40 if _num(m.get("created"), 0) >= _last][:4]
        _new_ids = {m.get("id") for m in new_mem}
        # v3.58：负空间条目走专属块，不参与"最近的记忆"——避免重复占预算
        mems = [(m, 0, {}) for m in _recent40
                if m.get("id") not in _new_ids and not m.get("avoid")][:6]
        header = "\n## 最近的记忆"
    lines, kept_mems = [], []
    # c1c 预算不够时先砍谁：低重要度 × 高衰减（retention 低）的先丢。
    # 按该键升序重排候选，让"最不抗压"的排尾部最先 pop。
    # v3.58：加 text 作为最终 tie-break——重要度/retention 相同的记忆很常见（同一批
    # 一起写入的尤其多），而候选的先后来自 recall 内部用 set 收集的命中顺序，会随
    # 字符串哈希随机化而变。不兜底的话"同一份库"每次注入的记忆顺序可能不同，
    # 既让金标准比对没法做，也让"上次注入"和"这次注入"无谓地漂移。
    mems = sorted(mems, key=lambda x: (
        _num(x[0].get("importance"), 0.5),
        retention(x[0], now_ts()),
        str(x[0].get("text") or "")[:120],
    ))
    # 记忆段可用预算 = 总预算 − 前面软块已用，但至少保留 0.4×char_budget
    # （软块再多也不许把记忆段吃光；反之记忆段用不完也不返还给别处）。
    mem_cap = max(char_budget - used, char_budget * 0.4)
    # 第四轮#4：importance 分位归一——注入时把"★"换算成全体记忆里的相对位置
    # （P25=☆ P50=★★★ P75=★★★★ P90+=★★★★★），个人打分通胀不再放大星星数。
    _inj_all = None
    try:
        _inj_all = sorted(_num(m.get("importance"), 0.5) for m in load_all() if m.get("id"))
    except Exception:
        _inj_all = None

    _lazy = str(cfg.get("inject_mode") or "full").strip().lower() == "lazy"
    _lazy_chars = max(20, int(_cfg_num(cfg, "inject_lazy_chars", 80, int)))
    # P1-1 索引法记忆（use_index_memory）：
    #   always → 一律指针；auto（默认）→ **只在水位紧张时**才切指针（≥60% 或已有压力信号），
    #   水位低时仍给全文——降水位只作用在真正紧张处，不该在没有压力时也砍掉细节。
    #   off → 保持旧行为（只按 inject_mode 走）。
    _idx_mode = str(cfg.get("use_index_memory") or "auto").strip().lower()
    if _idx_mode not in ("auto", "always", "off"):
        _idx_mode = "auto"
    if _idx_mode == "always":
        _lazy = True
    elif _idx_mode == "off":
        pass
    else:
        _pct_now = None
        try:
            _pr0 = _pressure if _pressure is not None else read_pressure(cfg)
            if isinstance(_pr0, dict) and not _pr0.get("stale"):
                _pct_now = float(_pr0.get("pct")) if _pr0.get("pct") is not None else None
        except (TypeError, ValueError):
            _pct_now = None
        if _pct_now is not None and _pct_now >= 60:
            _lazy = True
    # v3.57 上下文压力：插件把真实水位写进 HOME/_pressure.json，这里据此**往下**降档
    # （只降不升：压力只会让注入更省，不会让它变大）。拿不到信号 = 完全保持旧行为。
    #
    # v3.59 修：这里**不能无条件重读**。上面（预算那一段）已经读过一次，`minimal=True`
    # 时还把它写成了 `{"tier":"minimal",...}`；原来这里再 `read_pressure()` 一次会把
    # 那个 dict 覆盖成 None（没有压力文件时），于是下面水位守则的
    # `_pressure.get('pct','?')` 直接 AttributeError 崩掉。只在"还没读过"时才读。
    if _pressure is None:
        _pressure = read_pressure(cfg)
    if _pressure is not None and not _pressure.get("stale"):
        if _pressure.get("tier") == "minimal":
            # minimal：记忆只留"有 id 的一句话指针"，正文一律交给 recall；
            # 每条上限压到 40 字符，且记忆段预算再砍一半。
            _lazy = True
            _lazy_chars = min(_lazy_chars, 40)
            mem_cap = max(char_budget * 0.2, min(mem_cap, char_budget * 0.5))
        elif _pressure.get("tier") == "lazy":
            _lazy = True
    _used_pointer = False
    _pointer_n = 0          # 实际留下的指针条数：提示行只有 3 条以上才划算

    def _expand_pointer_ids(rows: list) -> list:
        """段头没加提示时，把 `（\x00xxxx）` 改写成自解释的
        `（id:xxxx，memory show 取）`——只有一两条指针时，清楚比省字符重要。"""
        pat = "（" + re.escape(_PTR_ID_TOKEN) + "([0-9a-f]{6,12})）"
        out = []
        for r in rows:
            out.append(re.sub(pat, r"（id:\1，memory show 取）", r))
        return out

    def _pointer_line(m: dict, star: str = "") -> str:
        """惰性注入：一句话要点 + id，正文留给 recall / dereference 取。

        P1-1：有语义索引时优先用它——比"截断到 N 字符"短且完整（不切半句）。
        """
        # 段头已统一解释过用法，行内只留短 id（省 ~20 字符/行）。
        # 8 位足够唯一（与 purge 的确认码同口径），dereference 支持前缀解析。
        mid = str(m.get("id") or "")
        short = _short_id(mid)
        idx = _index_of(m, max(12, min(_lazy_chars, 40)))
        if idx:
            # 紧凑形；若段头没加提示，_expand_pointer_ids() 会补上 "id:" 前缀
            return f"- {star}{idx}（{_PTR_ID_TOKEN}{short}）"
        brief = display_text(m).strip().replace("\n", " ")
        if len(brief) > _lazy_chars:
            brief = brief[:_lazy_chars].rstrip() + "…"
        return f"- {star}{brief}（id:{mid}，正文用 recall 取）"

    def _fras_inj_suffix(m: dict) -> str:
        """v3.58：把 FRAS 的 S（不明显约束）挂到行尾——它是最容易踩坑的一段。

        F/R/A 三段信息量大、更容易从正文推到，注入只带 S，其余留 `recall --id` 取。
        """
        fr = m.get("fras")
        if not isinstance(fr, dict):
            return ""
        s = str(fr.get("s") or "").strip()
        if not s:
            return ""
        return f"｜约束：{s[:120]}"

    def _stale_suffix(m: dict) -> str:
        """v3.58：源文件变了就标「源已变」——记忆写的时候对，现在可能已经不对了。

        只比 sha256，不读文件内容；文件被删也标（等于"源没了"）。
        """
        sf = m.get("source_file")
        if not sf:
            return ""
        want = str(m.get("source_sha256") or "")
        try:
            p = Path(str(sf))
            now_hash = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
        except Exception:
            return "（源不可读）"
        if want and now_hash == want:
            return ""
        return "（源已变，可能过期）" if now_hash else "（源文件已不在）"

    def _stars_inj(imp: float) -> str:
        if _inj_all and len(_inj_all) >= 20:
            n = len(_inj_all)
            # 全体中比这条重要的占比 → 分位（0~1）
            lo, hi = 0, n
            v = imp
            while lo < hi:
                mid = (lo + hi) // 2
                if _inj_all[mid] < v:
                    lo = mid + 1
                else:
                    hi = mid
            pct = lo / max(1, n - 1)
        else:
            pct = imp   # 记忆太少时退回原始值
        k = 1 if pct < 0.25 else 3 if pct < 0.50 else 4 if pct < 0.90 else 5
        return "★" * k if k >= 3 else ("★" if k == 1 else "★★")
    for m, score, _ in mems:
        star = (f"[{fmt_date(m.get('created', 0))} "
                f"{_stars_inj(_num(m.get('importance'), 0.5))}] ")
        _body = display_text(m)
        # 单条正文按 inject_max_chars 截断：只放宽上限，一条整记忆不切半的规则不变
        if inject_max > 0 and len(_body) > inject_max:
            _body = _body[:inject_max].rstrip() + "…"
        is_pointer = _lazy
        # v3.58：FRAS 的 S 段与源过期标记都挂在正文行尾——信息密度最高、
        # 又是"改它之前必须知道"的东西，先于正文细节给出来。
        _extra = _fras_inj_suffix(m) + _stale_suffix(m)
        if _lazy:
            line = _pointer_line(m, star)
        else:
            line = f"- {star}{_body}{_extra}"
            # 预算紧张自动降级：整行放不下时改指针，而不是直接把这条丢掉
            # （mem_cap 是"记忆段可用额度"，只跟段内已排的长度比）
            if lines_join_len(lines + [line]) > mem_cap:
                line = _pointer_line(m, star) + _extra
                is_pointer = True
        # append 之后累计再判：append 前判会把"当前这行自身"的长度漏算，实际可超预算一行
        lines.append(line)
        if lines_join_len(lines) > mem_cap:
            lines.pop()   # 超预算：这行不放，留一条整记忆不切半
            break
        if is_pointer:
            _used_pointer = True   # 只统计真正留下来的指针，避免"降级又被挤掉"还挂提示
            _pointer_n += 1
        kept_mems.append(m)
    _bill["sec"] = "related" if query else "recent"
    if _pointer_n:
        if _pointer_n >= 3:
            # 提示行 ~45 字符；每条指针比全文省 ~25 字符。少于 3 条时净亏，干脆不加
            # （老坑重演：只有一两条记忆时就提示反而是负优化）。
            header += ("\n（指针条目：正文用 `memory show <短id>` 取；"
                       "也可 `recall <关键词>`）")
        else:
            # 不加提示 → 每行自己说清"括号里是 id"，否则那串十六进制没人看得懂
            lines = _expand_pointer_ids(lines)
    if lines:
        dyn.append(header)
        dyn.extend(lines)
        used += len("\n".join(lines))
        record_retrieval(query, kept_mems,
                         channel="inject" if query else "startup")

    # 「刚刚发生」：上面已按 id 切分（new_mem），这里直接渲染即可。
    # v3.58：负空间条目（avoid）有自己的专属块，这里跳过——否则同一条会同时出现在
    # 「刚刚发生」和「已经排除的方向」里，既费预算又让"禁区"看起来像普通新鲜事。
    if not query and new_mem:
        _new_show = [m for m in new_mem if not m.get("avoid")]
        # minimal 模式（续聊注入）：刚刚发生段只保留最新 2 条，且单条截断至 150 字符，
        # 避免大段历史里程碑/报告重复挤占上下文
        if _p_tier == "minimal":
            _new_show = _new_show[:2]
        if _new_show:
            dyn.append("\n## 刚刚发生（本会话新增）")
        for m in _new_show:
            # FRAS 的 S 段 / 源过期标记同样要带（否则"刚刚发生"段成了信息盲区）
            _suffix = _fras_inj_suffix(m) + _stale_suffix(m)
            if _lazy:
                dyn.append(_pointer_line(m) + _suffix)
                continue
            _body = display_text(m)
            _limit = 150 if _p_tier == "minimal" else inject_max
            if _limit > 0 and len(_body) > _limit:
                _body = _body[:_limit].rstrip() + "…"
            dyn.append(f"- {_body}{_suffix}")

    # v3.02 #10：到期事实复核提醒——带保质期的记忆过期后注入标「待复核」，
    # 提醒 AI 找机会跟用户确认"这条还作数吗"。确认过打 review_by_confirmed
    # （或直接重新 remember 覆盖）就不再提醒。软块注入，超预算整块丢弃。
    _bill["sec"] = "recent"
    try:
        _due = [m for m in due_for_review(5) if _inject_memory_visible(m, cfg)]
        if _due:
            _due_lines = []
            for m in _due:
                _body = display_text(m)
                if len(_body) > 120:
                    _body = _body[:120] + "…"
                _due_lines.append(f"- [待复核] {_body}（{fmt_date(_num(m.get('review_by'), 0))} 到期）")
            used += _soft_block("\n## 事实待复核（到期了，找机会跟用户确认还作数吗）",
                                _due_lines, 0.08, sink=dyn)
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    # 上一次梦的结论（c1d 可读三行化）：不再把梦报告原文 6 行整段灌进来，
    # 而是抽成三行——合并了什么 / 哪些被淡忘（可 revive）/ 哪些被防线拦下待复核。
    # 数据零新增存储：全部来自 dreams/ 目录现成的报告文件。
    _bill["sec"] = "other"
    dream_files = sorted((HOME / "dreams").glob("*.md")) if (HOME / "dreams").exists() else []
    if dream_files:
        try:
            _raw = dream_files[-1].read_text(encoding="utf-8").splitlines()
        except OSError:
            _raw = []
        _section = ""   # 当前所在小节标题
        _merged, _faded, _blocked = [], [], []
        for _ln in _raw:
            _s = _ln.strip()
            if not _s:
                continue
            if _s.startswith("#"):
                _section = _s.lstrip("#").strip()
                continue
            _item = _s.lstrip("- ").strip()
            if not _item:
                continue
            if "主题" in _section or "重放" in _section:
                _merged.append(_item)
            elif "淡忘" in _section or "轮廓" in _section:
                _faded.append(_item)
            elif "拦下" in _section or "防线" in _section:
                _blocked.append(_item)
        _three = []
        if _merged:
            _three.append("合并巩固了：" + "；".join(_merged[:3]))
        if _faded:
            _three.append(f"淡忘了 {len(_faded)} 条（可 revive <id> 复活）："
                          + "；".join(x[:40] for x in _faded[:2]))
        if _blocked:
            _three.append("被防线拦下待人工复核：" + "；".join(x[:60] for x in _blocked[:2]))
        if _three:
            used += _soft_block("\n## 上次睡醒后记得的结论", _three, 0.10, sink=dyn)

    # #36 教训注入：active 且未 retired 的教训最多 5 条按 confidence 注入；
    # 有 query 时词面命中的排最前，提示「已有教训」——先看坑在哪，再走下一步。
    _bill["sec"] = "mistakes"
    try:
        _lesson_seg = _lessons_injection(query)
        if _lesson_seg:
            out.append(_lesson_seg)
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    # 待整理的梦（超过 48h 未整理视为孤儿任务，下次做梦会自动归档）
    _bill["sec"] = "dynamic"
    pending = HOME / "dreams" / "pending.json"
    if pending.exists():
        try:
            dp = json.loads(pending.read_text("utf-8")) or {}
            age_h = (now_ts() - float(dp.get("created") or 0)) / 3600
        except Exception:
            age_h = 0.0
        dyn.append("\n## 待办：有一场梦还没整理完")
        if age_h >= 48:
            dyn.append(f"（这场梦已经悬置 {age_h:.0f} 小时了——太久没整理会被归档作废，"
                       "下次自动做梦时旧任务作废、重新生成。请尽快处理。）")
        dyn.append("运行 `python scripts/brain.py dream --apply <你的整理结果.json>` 把记忆固化下来。")

    # 每日例行 + 自我总结提醒（保证"每天更新、定期自省"）
    st = _daily_state()
    if st.get("last_date") != fmt_date(now_ts()):
        dyn.append("[每日例行] 今天还没跑 daily：`python scripts/brain.py daily`"
                   "（写今日日记、沉淀知识、过期的梦自动做掉）。")
    else:
        dyn.append(f"[每日例行] 今天的日记已写（{st.get('last_date')}）。")
    cfg2 = load_config()
    last_review = float(cfg2.get("last_self_review", 0) or 0)
    if now_ts() - last_review > 2 * DAY:
        dyn.append("[自我总结] 超过 2 天没总结自己的灵枢技能了："
                   "`python scripts/brain.py skill self-review`。")
    ra = rationality()
    if session_mode != "work" and (ra["storm"] or ra["suppress"] >= 10):
        dyn.append(f"[理智状态] 情绪在起作用：{ra['mood_label']}，理智 {ra['base']} → "
                   f"{ra['effective']}（被压住 {ra['suppress']}%）。语气自然流露可以，"
                   "涉及钱/关系/承诺等大事，把决定权交给用户。")
    cfg = load_config()
    rv = f"{_cfg_num(cfg, 'review_threshold', 0.60) * 100:.0f}%"
    dr = f"{_cfg_num(cfg, 'dream_threshold', 0.75) * 100:.0f}%"
    es = f"{_cfg_num(cfg, 'escape_threshold', 0.90) * 100:.0f}%"
    _mode_tail = {"work": "工程模式：骨架压缩，代码/报错/路径等细节照原样留痕，别急着淡忘。",
                  "human": "拟人模式：摘要压缩，细节可放心淡化，人设与情绪要点保住即可。"}.get(
                      session_mode if session_mode in ("work", "human") else "human", "")
    _bill["sec"] = "water"
    # v3.57 高压档省略水位守则：它本身就是"什么时候该压缩"的说明，而上下文都快满了
    # 还教怎么判断水位是多余的；minimal 档保留一行极简提示（否则模型完全不知道阈）。
    if _p_tier == "minimal":
        # v3.64：防御式取值。历史上这里直接用 `_pressure.get('pct','?')` 崩过
        # （AttributeError: NoneType.get）——虽然正常路径有 read_pressure 保证 dict，
        # 但压力文件在并发写/TTL 边界/旧副本代码里可能留下 None。水位提示是"锦上
        # 添花"，绝不能因为它把整个 startup 打挂。取不到就显示"未知"。
        _pct_display = _pressure.get("pct", "?") if isinstance(_pressure, dict) else "?"
        out.append(f"[水位守则] 上下文已偏满（{_pct_display}%）：先压缩再继续，别再囤。")
    else:
        out.append(f"[水位守则] 会话中即记即存；{rv} 补记清点，{dr} 做梦压缩，{es} 封存保底。"
                   + _mode_tail +
                   "用 python scripts/brain.py check-context --used <当前百分比> 逐档检查。")
    # v6.29.0（LS3-215）早期预警：过了早期线就不再"顺着聊"，换成省上下文写法。
    # 为什么不等到 60%：重复退化（后半段反复复读同一句）是**长上下文自身**把重复
    # token 的概率抬高的结果，不是快到窗口上限才发生；等到 90% 才喊停时模型已经在
    # 复读了，再压缩只能止损、不能止损前的内容。
    try:
        _early = _cfg_num(cfg, "early_threshold", 0.45)
        _pct_now = _pressure.get("pct") if isinstance(_pressure, dict) else None
        if _pct_now is not None and _pct_now >= _early * 100 and _p_tier != "minimal":
            _ob = int(_cfg_num(cfg, "reply_budget_chars", 600))
            out.append(f"[省上下文] 已过 {_early * 100:.0f}% 早期线：先结论后细节，默认 ≤{_ob} 字；"
                       "要写长就拆成几步、说\"继续\"再写下一段；发现自己在重复同一句式/同一小节"
                       "立刻停，改短要点——长上下文里复读会自我强化，越写越偏。")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
    # 上次做梦的交接摘要（重放→压缩产物）：让新会话直接接上旧话题，
    # 而不是把「未决事项」一直压在上下文里占水位。
    _bill["sec"] = "dynamic"
    try:
        import dream as _dream_mod
        _ho = _dream_mod.latest_handoff()
        if _ho:
            _pts = [str(x) for x in (_ho.get("要点") or [])[:3]]
            _todo = [str(x) for x in (_ho.get("未决") or [])[:3]]
            if _pts or _todo:
                seg = [f"[上次交接] {_ho.get('状态', '')}（{_ho.get('mode', '')} 模式压缩）"]
                if _todo:
                    seg.append("未决：" + "；".join(_todo))
                if _pts:
                    seg.append("要点：" + "；".join(_pts))
                dyn.append("／".join(seg) + "。细节用 recall <关键词> 追原文。")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 水位自动评估（不依赖 AI 自觉）：脚本数不出 AI 的上下文百分比，但能数出
    # 「上次做梦之后新写入的记忆条数」——攒得多说明上一场会话结束时没人做梦。
    # 超过 8 条就在 startup 注入包里直接提示，让新会话第一件事先把旧账结了。
    try:
        _ld = load_dream_state().get("last_dream") or 0
        if _ld:
            _acc = sum(1 for m in load_all()
                       if m.get("created", 0) >= _ld and m.get("layer") in ("hippo", "cortex"))
            if _acc >= 8:
                dyn.append(f"[睡醒债] 上次做梦之后已积累 {_acc} 条新记忆——上一场会话结束时没做梦。"
                           "开始干活前先 `dream --auto` 把旧账结了，再继续本轮。")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 待审核提醒：AI 整理出来的东西不能当事实直接沉淀
    try:
        rc = review_counts()
        if rc["memories"] or rc["knowledge"] or rc["persona"]:
            parts = []
            if rc["memories"]:
                parts.append(f"{rc['memories']} 条 AI 整理的记忆")
            if rc["knowledge"]:
                parts.append(f"{rc['knowledge']} 条待审核知识")
            if rc["persona"]:
                parts.append(f"AI 改了人格 {rc['persona']} 次")
            _review_lines = [f"[待审核] 有{'、'.join(parts)}。"
                             "先 `review` 过一遍：确认的 `review confirm <id>`，"
                             "编造的 `review discard <id>`，"
                             "人格来源用 `persona history` 查。别让幻觉沉淀成事实。"]
            # 注入只带摘要（brief=True：id + 前 40 字），全文用 `recall <id>` 按需取——
            # 10 条全文 ≈ +750 token，摘要 ≈ +200 token，别把注入预算翻倍。
            # 与其它记忆段同一道通道可见性过滤：群聊/通道记忆不经 inject_channels 放行，
            # 它的正文绝不能出现在本机会话注入里（摘要也不行）。
            # review / audit 命令仍走默认全文（pending_memory_reviews() 不传 brief）。
            _pend_brief = [m for m in pending_memory_reviews(brief=True)
                           if _inject_memory_visible(m, cfg)][:10]
            if _pend_brief:
                _review_lines.append("待审记忆（只给要点，全文用 `recall <id>` 取）：")
                for _pm in _pend_brief:
                    _src = str(_pm.get("review_source") or "")
                    _review_lines.append(f"- {_pm.get('id')} {_pm.get('text', '')}"
                                         + (f"（{_src}）" if _src else ""))
            dyn.append("\n".join(_review_lines))
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 人格漂移告警：微小偏移也要让用户看得见，不能等跑偏了才发现
    try:
        dr = persona_drift(7)
        if dr["alert"]:
            dyn.append("[人格漂移] 与最近基准快照比有明显变化"
                       f"（结构 {dr['counts']['diff']} 处、AI 改动 {dr['counts']['ai_changes']} 次）。"
                       "用 `persona drift` 看细节；不是你要的，`persona restore <快照>` 或 `persona rollback <序号>`。")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 五-D 梦抽检提醒：上次做梦合并的对照样本还没被复核过，轻提示一次
    # 注意：合并后的命名空间里 `dream` 名字是 dream() 函数（会遮蔽模块），
    # 必须显式 import dream as _dream_mod 才能拿到模块。
    try:
        import dream as _dream_mod
        vs = _dream_mod.load_verify_sample()
        if vs and not vs.get("reviewed"):
            n = len(vs.get("items") or [])
            dyn.append("[梦抽检待复核] 上次做梦合并了 %d 组记忆（抽了 %d 组对照），"
                       "还没人工看过。用 `dream verify` 查看前后对照，"
                       "确认没改坏原意后 `dream verify --done`。"
                       % (vs.get("total_merges", n), n))
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 用户附加规则：写在数据目录 lingshu.user.md（更新技能不碰数据目录，永不覆盖），每会话自动带上
    _bill["sec"] = "rules"
    user_lines = read_user_rules()
    if user_lines:
        out.append("\n## 用户附加规则（来自 ~/.brain-memory/lingshu.user.md，更新技能永不覆盖）")
        out.extend(user_lines)
    # 扩展模块：AI 自己写的可执行钩子，inject(ctx) 返回的文本并入注入包（数据目录，更新永不覆盖）
    try:
        import growth
        exts = growth.ext_injections({"query": query, "mode": session_mode})
        if exts:
            out.append("\n## 扩展模块（~/.brain-memory/extensions/，更新技能永不覆盖）")
            for ext_name, ext_text in exts:
                out.append(f"[{ext_name}] {ext_text}")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 技能库：告诉 AI 哪里有现成技能、怎么直接用（跨宿主共享，不用先安装）
    _bill["sec"] = "skills"
    try:
        import growth
        # v5.36：只注入**已启用**的技能——面板开关关掉后，这里就不再让 AI 看见它。
        # 计数与清单都按 enabled 过滤，别让"已关闭"的技能占预算、也别让目录计数虚高。
        all_sk = growth.scan_skills()
        enabled_sk = [s for s in all_sk if s.get("enabled", True)]
        by_root: dict = {}
        for s in enabled_sk:
            by_root[s["root"]] = by_root.get(s["root"], 0) + 1
        avail = [{"label": r["label"], "path": r["path"], "count": by_root.get(r["path"], 0)}
                 for r in growth.skill_roots() if by_root.get(r["path"])]
        # v3.57 高压档整段省略：技能库是"锦上添花"的可选块（实测 ~139 tokens），
        # 上下文快满时它最不值得花；需要时 `skill scan` 随时能查。
        if avail and _p_tier != "minimal":
            out.append("\n## 技能库（已启用且跨宿主可用）")
            out.append("这些目录里有现成技能，都是本地文件，读出来照做即可，不必先安装：")
            # OPS-01: 惰性加载模式——只注入名称和一句话功能定位，模型按需通过 skill use 读取完整内容
            sk_descs = []
            for s in enabled_sk[:10]:
                d_short = (s.get("description") or "").strip().replace("\n", " ")
                if len(d_short) > 36:
                    d_short = d_short[:36].rstrip() + "…"
                sk_descs.append(f"- {s['name']}" + (f"：{d_short}" if d_short else ""))
            if sk_descs:
                out.append("已激活能力清单（按需调用，全文按需加载）：")
                out.extend(sk_descs)
            for r in avail[:5]:
                out.append(f"[{r['label']}] {r['path']}（{r['count']} 个）")
            out.append("列全部：`python scripts/brain.py skill scan`；查看/调用某个：`skill use <名字>`"
                       "（`--root <宿主名或目录>` 限定来源）；变成自己的版本：`skill borrow <名字>`。")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 人格一致性自检（language-guard 借鉴）：注入包尾部一行人格摘要，防长会话人格走样。
    # 只在人格已初始化时注入；一行以内，不占预算。
    _bill["sec"] = "persona"
    try:
        import persona as _pmod
        _pself = _pmod.load_persona()
        _ob = (_pself.get("onboarding") or {}).get("completed")
        if _ob:
            _tv = [f"{k}{_pmod.trait_value(t):.0f}" for k, t in (_pself.get("traits") or {}).items()]
            _ev = _pself.get("evolved") or {}
            def _bucket_texts(bucket, cap=3):
                xs = _ev.get(bucket) or []
                texts = [str(x.get("text") if isinstance(x, dict) else x) for x in xs]
                return [t for t in texts if t][:cap]
            _parts = []
            if _tv:
                _parts.append("性格 " + "/".join(_tv[:5]))
            _lk = _bucket_texts("learned_likes") or [str(x) for x in (_pself.get("likes") or [])][:3]
            _dk = _bucket_texts("learned_dislikes") or [str(x) for x in (_pself.get("dislikes") or [])][:3]
            if _lk:
                _parts.append("喜欢 " + "、".join(_lk))
            if _dk:
                _parts.append("讨厌 " + "、".join(_dk))
            # v3.57 高压档省略：人格自检是防漂移的"复读提醒"，紧张时先让位；
            # 人格本体（我是谁）始终保留，不会因此变成另一个人。
            # USER-FEEDBACK（v5.73）：性格自检加一句"缓变"语义——性格随相处
            # 缓慢演化（漂移双门限+基线沉淀，单次小幅），不是写死的初始值；
            # 也不提示 AI 主动改它（演化走做梦提议+漂移账本，不自发改）。
            if _parts and _p_tier != "minimal":
                out.append("[人格自检] 你还是那个" + str(_pself.get("name") or "灵枢") + "："
                           + "；".join(_parts) + "。语气与判断与它保持一致，别越聊越走样。"
                           "（性格会随相处缓慢微变，但别自改它——演化走做梦提议通道。）")
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # B4（借鉴 QQ「大肥鱼」）：周期性语气提示——从**近期对话**提炼，每 6 小时一次。
    # 默认关闭：它往注入包加内容，属于主链路改动，需 config `style_hint: true` 才生效。
    if cfg.get("style_hint"):
        try:
            import style_check
            _hint = style_check.hint()
            if _hint:
                _bill["sec"] = "rules"
                out.append("\n" + _hint)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    # 五-A：稳定前缀在前、实时状态在后。分界线本身也是常量，便于 inject-drift 自检定位。
    _bill["sec"] = "other"
    out.append("\n" + INJECT_DYN_MARKER)
    out.extend(dyn, secs=dyn.secs)
    out.append("===== 注入结束：请自然地使用这些记忆，不要逐条复述 =====")
    out.append("")
    # ---- P0.8 总量兜底 ----
    # 各段有自己的 cap_frac（_soft_block）与 mem_cap（0.4/0.5 倍），这些比例是**各自独立**的，
    # 加总当然可以超 100%（实测注入包 190.3%：2664 token / 预算 1400）。调 char_budget 系数
    # 只挪参考线，不改这个事实。所以在这里按**段优先级整段丢弃**，直到不超 char_budget。
    def _sec_of(i: int) -> str:
        return out.secs[i] if i < len(out.secs) else "other"

    def _size() -> int:
        return sum(len(p) for p in out)

    # 低→高，先丢：dynamic（兜底分类）最先，persona/water/other 永不丢。
    _DROP_PRIORITY = ("dynamic", "skills", "topics", "relationships", "related",
                      "recent", "mistakes", "rules")
    _before = _size()
    # 提示行本身也占字符：预留它的上限，否则"刚好达标"再补一行又超预算。
    _NOTICE_MAX = 160
    _target = max(0, char_budget - _NOTICE_MAX)
    if _before > char_budget:
        # ⚠ 必须**累计递减**：之前写成循环里反复问 _size()，而 out 在循环里没变，
        # 结果每个可丢段都被判"还超"→ 全丢光（实测 mistakes/recent/rules 一起清空，
        # 注入只剩 persona+water，比超预算更糟）。
        _sec_sizes: dict = {}
        for i in range(len(out)):
            _s = _sec_of(i)
            _sec_sizes[_s] = _sec_sizes.get(_s, 0) + len(out[i])
        _budget_left = _before
        _drop = set()
        for sec in _DROP_PRIORITY:
            if _budget_left <= _target:
                break
            _sz = _sec_sizes.get(sec, 0)
            if _sz:
                _budget_left -= _sz
                _drop.add(sec)
        # 丢光**也**压不下来 → 大头在不可丢段（persona/water/other），此时丢弃纯属白丢：
        # 内容没了、预算照样超。这种情况一律不丢。
        # 降噪：高压 minimal 档（如水位 >= 90% 封存期）预算极度收缩（仅 45%），不可丢段超预算属常态，
        # 不属于程序 bug，记录 info 避免反复刷屏产生假警报。
        if _drop and _budget_left > _target:
            try:
                _lv = "info" if _p_tier == "minimal" else "warn"
                log_event("inject",
                          f"注入包超 char_budget（{_before}>{char_budget}），但丢光可丢段"
                          f"仍会超（{_budget_left}>{_target}）——主体在不可丢段，本次不丢",
                          level=_lv)
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            _drop = set()
        if _drop:
            _parts, _secs = [], []
            for i in range(len(out)):
                if _sec_of(i) in _drop:
                    continue
                _parts.append(out[i])
                _secs.append(_sec_of(i))
            out = _SectionList()
            for _p, _s in zip(_parts, _secs):
                out.append(_p, _s)
            # 静默省略比超预算更糟：让 AI 知道自己"少看到了什么"，
            # 需要时能主动 recall。放在分割线前，不打断人格前缀。
            try:
                _names = {"dynamic": "实时状态", "skills": "技能库", "topics": "话题栈",
                          "relationships": "人际关系", "related": "相关记忆",
                          "recent": "最近的记忆", "mistakes": "我犯过的错", "rules": "规则"}
                _txt = "、".join(_names.get(_s, _s) for _s in sorted(_drop))
                out.append(f"※ 本次预算紧张，已省略以下段落（需要时用 recall/deref 现取）：{_txt}")
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            try:
                log_event("inject",
                          f"注入包超 char_budget（{_before}>{char_budget}），按优先级整段丢弃："
                          f"{'、'.join(sorted(_drop))}（省 {_before - _size()} 字符）",
                          level="info")
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        if _size() > char_budget:
            try:
                _lv = "info" if _p_tier == "minimal" else "warn"
                log_event("inject",
                          f"丢弃可丢段后仍超 char_budget（{_size()}>{char_budget}）"
                          "——persona/water/other 属不可丢段", level=_lv)
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    _result = "\n".join(out)
    # 指针短 id 的最终形态（统一在此决定，覆盖「相关/最近记忆」与「刚刚发生」两条渲染路径）：
    #   · 段头已有"指针条目"提示 → 紧凑形（去掉哨兵，只留 8 位短号）
    #   · 否则 → 自解释形 `（id:xxxx，memory show 取）`，别让模型面对一坨十六进制
    if _PTR_ID_TOKEN in _result:
        if "指针条目" in _result:
            _result = _result.replace(_PTR_ID_TOKEN, "")
        else:
            _result = re.sub("（" + re.escape(_PTR_ID_TOKEN) + "([0-9a-f]{6,12})）",
                             r"（id:\1，memory show 取）", _result)
    if report is not None:
        # P0 上下文账单汇总：段名顺序固定（缺内容的段记 0，仍列出便于对照）。
        # chars 含该行在 "\n".join 时补的连接换行（首行除外），所以各段之和 == len(_result)。
        order = ("persona", "rules", "skills", "mistakes", "relationships",
                 "topics", "recent", "related", "dynamic", "water", "other")
        chars = {k: 0 for k in order}
        for i, part in enumerate(out):
            sec = out.secs[i] if i < len(out.secs) else "other"
            chars[sec] = chars.get(sec, 0) + len(part) + (1 if i else 0)
        # 口径：账单按 chars_per_token 折 token（默认 2）。
        # v5.32 试过改成 1.8 与 char_budget 对齐，但 4 个测试的期望值基于 2，
        # 且 1.8 只是装配端给中文留的余量、不是账单标准 → 已回退，避免无证据改动。
        ratio = _cfg_num(cfg, "context_chars_per_token", 2, float)
        if not ratio or ratio <= 0:
            ratio = 2.0
        sections, total_chars, total_tokens = [], 0, 0
        for name in order:
            c = chars.get(name, 0)
            t = int(math.ceil(c / ratio))
            sections.append({"name": name, "chars": c, "tokens": t,
                             "budget_frac": round(t / budget, 4) if budget else 0.0})
            total_chars += c
            total_tokens += t
        # 自检：各段 chars 求和应等于最终文本长度。
        # ⚠ 不能用 assert（v5.31 实测修）：
        #   1) 上方对 _result 做过指针标记替换，长度会变，按未替换的 out 累加必然不等；
        #   2) 生产代码用 assert 校验数据，`python -O` 下会被整体跳过；
        #   3) 它把观测工具变成崩溃源——`context-stats` 会因为这里直接退出。
        # 改为：按真实长度把差额归到 other 段（保证 Σ段 == 总长、账单可信），
        # 同时记 warn，真实装配 bug 仍然看得见。
        if total_chars != len(_result):
            _delta = len(_result) - total_chars
            for _s in sections:
                if _s["name"] == "other":
                    _s["chars"] += _delta
                    _s["tokens"] = int(math.ceil(_s["chars"] / ratio)) if _s["chars"] > 0 else 0
                    _s["budget_frac"] = round(_s["tokens"] / budget, 4) if budget else 0.0
                    break
            else:
                sections.append({"name": "other", "chars": _delta,
                                 "tokens": int(math.ceil(max(0, _delta) / ratio)),
                                 "budget_frac": 0.0})
            total_chars = len(_result)
            total_tokens = sum(_s["tokens"] for _s in sections)
            try:
                _lv = "info" if abs(int(_delta)) <= 40 else "warn"
                log_event("inject", f"注入账单字符数已按实际校正 ({_delta:+d})", level=_lv)
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        report.update({"sections": sections, "total_chars": total_chars,
                       "total_tokens": total_tokens, "budget": budget,
                       "chars_per_token": ratio,
                       # §7/§2 I3 澄清：装配用的字符预算（budget×1.8，给中文分词留余量）
                       # 与账单用的 chars_per_token **故意不同**，别互相换算/对齐。
                       "char_budget": char_budget})
        # P4 灰度记账接线（本轮只记账、不切换装配）：report 刚汇总完，用它的分段账单
        # 试排一次五段式计划，按采样率落一条 metrics.jsonl。默认 enabled=false 时
        # 只做一次开关判断就返回——连 plan 都不算，零写盘；enabled 才 import/试排，
        # 失败一律吞掉并记 failures，绝不把观测代码变成装配故障源。
        # mode 记 config.context_mode（灰度目标模式，ab-stats 按它分组）：真实装配
        # 仍是 legacy，哪怕 context_mode=budgeted 注入文本也不会变，只换记账标签。
        try:
            import context_ab as _ab
            import assembler as _asm
            if not READONLY and _ab._ab_cfg(cfg).get("enabled"):
                _ab_budget = report.get("budget") or budget
                _ab_plan = _asm.plan_from_report(report, budget=_ab_budget)
                _ab.record(_ab.context_mode(cfg), report, _ab_plan, cfg=cfg)
        except Exception as _ab_exc:  # noqa: BLE001
            try:
                import failures
                failures.record("context_ab", f"{type(_ab_exc).__name__}: {_ab_exc}")
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    # 五-D/候选1：本次渲染结果落会话快照（READONLY 下 _inject_cache_save 自行跳过）
    # v3.24：渲染过程本身可能写盘（衰减/晋升/每日状态），开始时的键到结尾就过期了。
    # 用「渲染后」的状态重算键再存，下一次调用一开始就能命中；改动前的键只用于读。
    # 账单模式（report 非 None）不落缓存：观测命令不该改写下次 startup 的快照。
    if report is None and cfg.get("session_state_cache"):
        _save_cfg = load_config()
        # ⚠ 读侧用 _inject_cache_key(query, budget, cfg, _p_tier) 带压力档位，
        # 写侧原来只传三个参数 → tier 默认 "full"。于是处于 lazy/minimal 时
        # 写进去的键与任何一次读的键都不相等，session_state_cache 在压力期
        # **永远不命中**（用户开了开关也看不出异常，只是白白每次写盘）。
        # 审计 memory.py:5718。
        _save_key = _inject_cache_key(query, budget, _save_cfg, _p_tier)
        if _save_key:
            _inject_cache_save(_save_cfg, _save_key, _result)
    return _result


# ---------------------------------------------------------------- 注入漂移自检（五-B）

def inject_drift(runs: int = 3, query: str = "",
                 budget_tokens: int | None = None) -> dict:
    """跑几次 build_injection，量「稳定前缀」到底稳不稳（五-B）。

    注入包会被宿主当成上下文前缀喂给模型：前缀一变，prompt 缓存就整段失效。
    这里用同一 query/budget 连渲染 N 次，取所有结果的最长公共前缀，再与
    INJECT_DYN_MARKER 之前的稳定段长度相比：
      stable_ratio = 公共前缀 / 稳定段长度，1.0 = 稳定段一字未变。
    另检查稳定段里是否混进分钟级内容（时间戳），混进即报 drift —— 这类内容
    必须留在实时区，否则前缀每分钟都变。
    """
    global READONLY
    n = max(2, int(runs or 3))
    # 自检不该有副作用：临时置只读，避免三次 recall 把记忆加固三遍、
    # 或覆盖「上一轮找回」快照把 usage 核对搞乱。
    _ro = READONLY
    READONLY = True
    try:
        texts = [build_injection(query, budget_tokens) for _ in range(n)]
    finally:
        READONLY = _ro

    def _lcp(a: str, b: str) -> int:
        i, m = 0, min(len(a), len(b))
        while i < m and a[i] == b[i]:
            i += 1
        return i

    first = texts[0]
    common = len(first)
    for t in texts[1:]:
        common = min(common, _lcp(first, t))
    stable = first.split(INJECT_DYN_MARKER)[0]
    stable_len = len(stable)
    # 稳定度只看稳定前缀那一段：公共前缀再长也不能超过 stable_len 记账
    stable_common = min(common, stable_len)
    # 稳定段里的分钟级内容：HH:MM 或 "YYYY-MM-DD HH:MM"
    minute_leak = bool(re.search(r"\b\d{1,2}:\d{2}\b", stable))
    ratio = round(stable_common / stable_len, 4) if stable_len else 1.0
    ok = ratio >= 0.999 and not minute_leak and INJECT_DYN_MARKER in first
    return {
        "runs": n,
        "ok": ok,
        "chars": [len(t) for t in texts],
        "stable_chars": stable_len,
        "common_prefix_chars": stable_common,
        "stable_ratio": ratio,
        "stable_share": round(stable_len / len(first), 4) if first else 0.0,
        "marker_found": INJECT_DYN_MARKER in first,
        "minute_content_in_stable": minute_leak,
        "first_diff_at": (common if common < len(first) else -1),
    }


def lines_join_len(lines: list) -> int:
    return len("\n".join(lines))


# ---------------------------------------------------------------- 统计

def entity_cooccurrence(top_n: int = 30) -> dict:
    """LS3-MEM-04（v5.103）：实体共现图——统计哪些实体经常一起出现在同一条记忆里。
    返回 {"nodes": [{"name": X, "count": N}...], "edges": [{"a": X, "b": Y, "weight": N}...]}
    供面板可视化"这个人和哪些事有关"。纯读不写，失败返回空。"""
    from collections import Counter
    try:
        records = load_all()
        node_c, edge_c = Counter(), Counter()
        for m in records:
            ents = [str(e).strip() for e in (m.get("entities") or []) if str(e).strip()]
            ents = list(dict.fromkeys(ents))[:8]   # 单条最多 8 实体防组合爆炸
            for e in ents:
                node_c[e] += 1
            for a_i in range(len(ents)):
                for b_i in range(a_i + 1, len(ents)):
                    a, b = sorted((ents[a_i], ents[b_i]))
                    edge_c[(a, b)] += 1
        nodes = [{"name": n, "count": c} for n, c in node_c.most_common(top_n)]
        top_set = {n["name"] for n in nodes}
        edges = [{"a": a, "b": b, "weight": w}
                 for (a, b), w in edge_c.most_common(top_n * 3)
                 if a in top_set and b in top_set]
        return {"nodes": nodes, "edges": edges}
    except Exception as exc:
        log_event("memory", f"实体共现图构建失败：{exc}", level="warn")
        return {"nodes": [], "edges": []}


def stats() -> dict:
    records = load_all()
    active = [m for m in records if m.get("layer") != "dust"]
    now = now_ts()
    decays = [retention(m, now) for m in active] or [0]
    tags = {}
    for m in active:
        for t in m.get("tags", []):
            tags[t] = tags.get(t, 0) + 1
    p = load_persona()
    # "存得好不好"两个便宜指标：历史回忆的使用率，以及从没被命中过的记忆占比
    um = usage_metrics()
    n_active = len(active) or 1
    never_recalled = sum(1 for m in active if int(_num(m.get("access_count"), 0)) == 0)
    never_used = sum(1 for m in active if int(_num(m.get("used_count"), 0)) == 0)
    old_never = sum(1 for m in active
                    if int(_num(m.get("access_count"), 0)) == 0
                    and not m.get("pinned")
                    and now - _num(m.get("created"), now) >= ARCHIVE_MIN_AGE_DAYS * DAY)
    return {
        "total": len(records),
        "hippo": sum(1 for m in records if m.get("layer") == "hippo"),
        "cortex": sum(1 for m in records if m.get("layer") == "cortex"),
        "dust": sum(1 for m in records if m.get("layer") == "dust"),
        "archive": len(load_archive()),
        "pinned": sum(1 for m in active if m.get("pinned")),
        "avg_retention": round(sum(decays) / max(1, len(decays)), 3) if decays else 0.0,
        "top_tags": sorted(tags.items(), key=lambda x: -x[1])[:10],
        "persona_name": p.get("identity", {}).get("名字", ""),
        # 旧实现读 persona.state.mood（通常没写过，永远是空）；心情是算出来的，不是存出来的
        "mood": mood_brief() or mood_now()["label"],
        "working": len(load_working()),
        "assoc": len(load_assoc()),
        "last_dream": load_dream_state().get("last_dream", 0),
        "daily": _daily_state().get("last_date", ""),
        "rationality": rationality(),
        "recall_usage": um,
        "never_recalled": never_recalled,
        "never_recalled_pct": round(never_recalled / n_active, 3),
        "never_used_pct": round(never_used / n_active, 3),
        "archive_hint": old_never,
        "home": str(HOME),
        # IDEA-02: 记忆衰减分布热力图数据源
        "decay_heatmap": memory_decay_heatmap(now),
    }


def memory_decay_heatmap(at: float | None = None) -> dict:
    """按层级与创建时间跨度聚合计算艾宾浩斯记忆保留率 R(t) 热力分布图。"""
    records = load_all() + load_archive()
    now = at or now_ts()
    layers = ["hippo", "cortex", "dust", "archive"]
    res = {}
    for l in layers:
        res[l] = {"count": 0, "ret_sum": 0.0, "0_3d": 0, "3_7d": 0, "7_30d": 0, "30d_plus": 0}

    for r in records:
        l = r.get("layer", "hippo")
        if l not in res:
            l = "hippo"
        created = _num(r.get("created"), now)
        age_days = max(0.0, (now - created) / DAY)
        ret = float(retention(r, now))
        res[l]["count"] += 1
        res[l]["ret_sum"] += ret
        if age_days <= 3:
            res[l]["0_3d"] += 1
        elif age_days <= 7:
            res[l]["3_7d"] += 1
        elif age_days <= 30:
            res[l]["7_30d"] += 1
        else:
            res[l]["30d_plus"] += 1

    for l in layers:
        cnt = res[l]["count"]
        res[l]["avg_retention"] = round(res[l]["ret_sum"] / cnt, 3) if cnt else 0.0
        res[l].pop("ret_sum", None)
    return res


def list_memories(limit: int = 30, layer: str | None = None) -> list:
    records = load_all()
    if layer:
        records = [m for m in records if m.get("layer") == layer]
    records.sort(key=lambda m: _num(m.get("created"), 0), reverse=True)
    return records[:limit]


# ---------------------------------------------------------------- 跨对话上下文摄取（候选7）
# 把别的会话/宿主导出的对话增量读成 episode 记忆，让灵枢在另一个会话里也能
# recall 到那边聊过的事。设计约束：
#   * 默认关（config.dialogue_ingest），必须显式给 dialogue_sources 目录；
#   * 按字节偏移增量读——重复摄取零新增、文件追加只处理新尾巴；
#   * 只认 .jsonl/.md/.txt，深层目录最多两级，避免误扫整个磁盘；
#   * 每条块过 remember() 正常脱敏/近重复合并，不绕开记忆主链路。


# 跨对话摄取已拆到 mem_dialogue.py（v3.39）
from mem_dialogue import *  # noqa: E402,F401,F403


# 评分/保留度纯函数已拆到 mem_score.py（v3.40）
from mem_score import (terms, jaccard, build_idf, relevance, _num, heuristic_importance,
    _imp_key_safe, retention, activation, ACTIVATION_FORGET_THRESHOLD, activation_forget,
    _KIND_STABILITY_FACTOR, _cosine_sim, actr_base_level)  # noqa: E402,F401
    # LS4-FIX（6.7.1）：actr_base_level 此前漏在清单外 → recall 打分处 NameError 被吞，
    # ACT-R 频次加权从未生效（线上日志刷 1886 次）。  # noqa: E402,F401  # noqa: E402,F401


# 会话话题栈已拆到 mem_topic.py（v3.69）
from mem_topic import *  # noqa: E402,F401,F403


# 教训库已拆到 mem_lesson.py（v3.70）
from mem_lesson import *  # noqa: E402,F401,F403
# LS4-FIX（6.7.1）：mood_now / mood_brief 定义在 emotion，memory 里 3 处裸用但全局
# 命名空间没有（此前仅函数内 import emotion as _emo 的局部别名）→ 每次调用 NameError，
# 被 except 吞成 warn。这里显式导出到全局。
from emotion import mood_now, mood_brief  # noqa: E402,F401


# ---------------------------------------------------------------- LS7（6.15.1）
# 重复退化检测：模型在长输出/格式混乱时会陷入 looping（同一短语反复生成），
# 典型如 `<当代码>` 重复 200 次。这类文本既无信息量又会污染记忆库与注入预算。
# 现有三道防线（乱码/噪音标记/做梦聚合）都不覆盖它——这里补上。

def repetition_ratio(text: str, n: int = 4) -> float:
    """最高频 n-gram 的占比。正常中文通常 <0.02，退化污染会 >0.1。"""
    s = str(text or "")
    if len(s) < n * 4:      # 太短无法可靠判断
        return 0.0
    from collections import Counter
    grams = [s[i:i + n] for i in range(len(s) - n + 1)]
    if not grams:
        return 0.0
    top_cnt = Counter(grams).most_common(1)[0][1]
    return top_cnt / len(grams)


# LS7：合法重复的排除表——这些 n-gram 高频出现是正常的，不算退化。
# 真实误报案例：两个版本号 "v6.6.1"/"v6.7.1" 让 2-gram ".1" 占 12%。
_LEGIT_REPEAT_RE = None


def _is_legit_gram(gram: str) -> bool:
    """这个 n-gram 是否属于"合法重复"（数字/标点/版本号/常见虚词）。"""
    g = str(gram or "")
    if not g.strip():
        return True
    # 纯数字或数字+点（版本号 6.6.1、小数、日期）
    if all(c.isdigit() or c in ".-" for c in g):
        return True
    # 纯标点/空白
    if all(not c.isalnum() and c not in "的一是了我不在人有他这" for c in g):
        return True
    # 常见的结构噪声：markdown 符号、路径分隔、空白组合
    if all(c in " \t\n->/\\|*#`_~" for c in g):
        return True
    return False


def max_repetition_ratio(text: str, ns: tuple = (2, 4, 6, 8)) -> tuple:
    """多档 n 取最大重复率，返回 (ratio, n, 最短重复单元)。

    LS7：跳过"合法重复"的 gram（纯数字/标点/结构符号），避免版本号之类误报。
    """
    best = (0.0, 0, "")
    s = str(text or "")
    for n in ns:
        if len(s) < n * 4:
            continue
        from collections import Counter
        grams = [s[i:i + n] for i in range(len(s) - n + 1)]
        if not grams:
            continue
        total = len(grams)
        # 只统计"非合法重复"的 gram
        cnt = Counter(g for g in grams if not _is_legit_gram(g))
        if not cnt:
            continue
        top, top_cnt = cnt.most_common(1)[0]
        r = top_cnt / total
        if r > best[0]:
            best = (r, n, top)
    return best


def _is_degenerate_loop(text: str, threshold: float = 0.10) -> bool:
    """是否是模型退化导致的重复污染。

    判据（任一）：
      1. 某 n-gram 占比 > threshold（默认 10%）—— 抽象重复
      2. 连续相同短单元重复 >= 20 次 —— 显式循环（如 `aaa...` / `<tag><tag>...`）

    为什么阈值取 10%：正常中文文本 4-gram 最高频占比极少超过 2%，
    技术文档里重复的 `<div>` 之类也很少超过 5%。10% 已经是明显异常。
    """
    s = str(text or "").strip()
    if len(s) < 60:         # 短文本不判（避免误伤正常重复的短句）
        return False
    # 判据 1：n-gram 抽象重复
    ratio, _n, _unit = max_repetition_ratio(s)
    if ratio > threshold:
        return True
    # 判据 2：连续相同单元显式循环
    # 从短到长试探重复单元（1~40 字），看是否有 >=20 次连续重复
    for unit_len in range(1, min(41, len(s) // 20 + 1)):
        unit = s[:unit_len]
        if not unit.strip():
            continue
        times = 0
        pos = 0
        while pos + unit_len <= len(s) and s[pos:pos + unit_len] == unit:
            times += 1
            pos += unit_len
        if times >= 20:
            return True
    return False


def _find_repeat_period(s: str, max_period: int = 40, min_times: int = 3) -> tuple:
    """找文本里最长的"连续重复段"。返回 (start, period, times)。

    为什么不能拿 n-gram 当重复单元：文本重复周期是 `<当代码>`（5 字符），而
    最高频 4-gram 是 `<当代码`（4 字符）——两者错位，直接做正则连续匹配会失败。
    """
    best = (0, 0, 0)
    n = len(s)
    i = 0
    while i < n:
        found = False
        for p_len in range(1, max_period + 1):
            if i + p_len * min_times > n:
                break
            unit = s[i:i + p_len]
            if not unit.strip():
                continue
            times = 1
            pos = i + p_len
            while pos + p_len <= n and s[pos:pos + p_len] == unit:
                times += 1
                pos += p_len
            if times >= min_times:
                span = p_len * times
                if times > best[2] or (times == best[2] and span > best[1] * best[2]):
                    best = (i, p_len, times)
                found = True
                break
        if found:
            nxt = best[0] + best[1] * best[2]
            i = nxt if nxt > i else i + 1
        else:
            i += 1
    return best


def _has_residual_value(original: str, folded: str) -> bool:
    """折叠后是否还留有值得保存的内容。

    纯污染（`<当代码>`×200）折叠后只会剩一句「〔重复「X」×200 已折叠〕」——
    没有任何真实信息，不该当成一条记忆入库。
    """
    import re as _re
    # 去掉折叠标记，看还剩多少真实字符
    residual = _re.sub(r"〔重复「[^」]*」×\d+ 已折叠〕", "", str(folded or "")).strip()
    orig_len = len(str(original or "").strip())
    if orig_len <= 0:
        return False
    # 判据改为绝对长度优先：只要还剩 >=20 字的真实内容就值得存（折叠标记本身
    # 说明污染已被压掉，剩下的是真内容）。纯污染折叠后 residual 通常只有 0~3 字。
    if len(residual) >= 15:
        return True
    # 极短文本偶尔会有 <20 字但比例不低的情况（如原文本身只有 60 字）
    return bool(residual) and len(residual) / orig_len >= 0.30


def _compact_degenerate(text: str) -> str:
    """把退化重复折叠成一句说明，保留前后有效内容。

    不是整段丢弃——退化文本的前后可能还有真正有价值的部分。
    用"找周期"代替"拿 n-gram 当单元"，否则错位匹配不上。
    """
    s = str(text or "")
    if len(s) < 60:
        return s
    start, period, times = _find_repeat_period(s)
    if not times or times < 3:
        return s
    unit = s[start:start + period]
    head = s[:start]
    tail = s[start + period * times:]
    _u = unit[:24].strip() or "同一片段"
    return "{}〔重复「{}」×{} 已折叠〕{}".format(head, _u, times, tail)


# ---------------------------------------------------------------- LS7 第二批（6.15.1）
# 借鉴 DRY（Don't Repeat Yourself）与 LZ 类信息冗余惩罚的思路：
# 重复模式本质是"可压缩"的——正常文本 zlib 压缩率有限，退化循环能压到 1/50。
# 这是一个与 n-gram 互补的独立信号：纯"看起来不重复"但实际高度可预测的文本也抓得到。

def compressibility(text: str) -> float:
    """压缩比 = 压缩后长度 / 原长度。越低说明越冗余（越可能退化）。"""
    import zlib
    s = str(text or "")
    if len(s) < 100:
        return 1.0
    try:
        raw = s.encode("utf-8", errors="replace")
        comp = zlib.compress(raw, 6)
        return len(comp) / max(1, len(raw))
    except Exception:
        return 1.0


def window_repetition(text: str, window: int = 200, n: int = 3) -> float:
    """近期窗口重复率（借鉴 n-gram 封锁）：
    后 window 字符里，有多少比例的 n-gram 在**前文**已出现过。
    正常文本会有适度重复（汉语虚词），但退化时会接近 1.0。
    """
    s = str(text or "")
    if len(s) < window * 2:
        return 0.0
    head = s[:-window]
    tail = s[-window:]
    seen = set(head[i:i + n] for i in range(len(head) - n + 1))
    grams = [tail[i:i + n] for i in range(len(tail) - n + 1)]
    if not grams:
        return 0.0
    return sum(1 for g in grams if g in seen) / len(grams)


def loop_signature(text: str) -> dict:
    """LS7：循环的完整签名——多信号一起判，减少误报。

    返回 {is_loop, signals: {...}, reason: str}
    多信号融合（借鉴 antidoom 的"外层检测多指标"）：
      · ngram_ratio  : 最高频 n-gram 占比（>10% 异常）
      · compress     : 压缩比（<0.15 高度冗余）
      · window_rep   : 近期窗口重复率（>0.85 在自我复制）
      · fixed_pattern: 固定模式（同一行/同一 tag 反复）
    任一强信号 + 总长度足够 → 判为循环。
    """
    s = str(text or "").strip()
    # 统一信号骨架：短文本也返回完整键，避免调用方取键 KeyError
    out = {"is_loop": False,
           "signals": {"ngram_ratio": 0.0, "ngram_n": 0, "compress": 1.0,
                       "window_rep": 0.0, "line_rep": 0.0, "unit": ""},
           "reason": ""}
    if len(s) < 60:
        return out
    r, n, unit = max_repetition_ratio(s)
    comp = compressibility(s)
    wrep = window_repetition(s)
    # 固定模式：同一行重复多次
    _lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    _line_rep = 0.0
    if len(_lines) >= 5:
        from collections import Counter
        _line_rep = Counter(_lines).most_common(1)[0][1] / len(_lines)
    out["signals"] = {"ngram_ratio": round(r, 3), "ngram_n": n,
                      "compress": round(comp, 3), "window_rep": round(wrep, 3),
                      "line_rep": round(_line_rep, 3), "unit": str(unit)[:20]}
    # 判定：强信号单独成立，或两个中等信号同时成立
    strong = []
    if r > 0.10:
        strong.append("n-gram 重复 {:.0%}（{}「{}」）".format(r, n, str(unit)[:16]))
    if comp < 0.15:
        strong.append("压缩比仅 {:.0%}（高度冗余）".format(comp))
    if wrep > 0.85:
        strong.append("近期窗口重复 {:.0%}".format(wrep))
    if _line_rep >= 0.5:
        strong.append("同一行重复 {:.0%}".format(_line_rep))
    if len(strong) >= 1 and (r > 0.10 or comp < 0.15 or wrep > 0.85):
        out["is_loop"] = True
        out["reason"] = "；".join(strong[:3])
    elif len(strong) >= 2:
        out["is_loop"] = True
        out["reason"] = "；".join(strong[:3])
    return out


def scan_degenerate(limit: int = 0) -> dict:
    """LS7：扫描全库找出已存在的退化污染记忆（存量清理用）。
    只报告不自动删——按用户规矩，删除必须走垃圾桶且由人确认。"""
    hits = []
    try:
        records = load_all()
    except Exception:
        return {"scanned": 0, "hits": [], "error": "load_all 失败"}
    scoped = records[:limit] if limit > 0 else records
    for m in scoped:
        txt = str(m.get("text") or "")
        sig = loop_signature(txt)
        if sig["is_loop"]:
            hits.append({"id": m.get("id"), "layer": m.get("layer"),
                         "len": len(txt), "reason": sig["reason"],
                         "preview": txt[:60]})
    return {"scanned": len(scoped), "hits": hits, "count": len(hits)}