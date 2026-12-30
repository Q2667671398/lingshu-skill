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
import subprocess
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
# v6.41.33：长期降级要用强度/判据函数，按既有风格逐个导入（不整模块 import，避免命名冲突）
from mem_score import (ladder_next as _ladder_next_of,  # noqa: E402
                       should_demote_layer as _should_demote_layer,  # noqa: E402
                       retention as _retention,  # noqa: E402
                       DEMOTE_MIN_IDLE_DAYS as _DEMOTE_MIN_IDLE_DAYS)  # noqa: E402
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

    返回 {"op": "ADD|UPDATE|DELETE|NOOP", "sim": float, "reason": str,
          "supersede": bool}

    判据顺序（先强后弱）：
      1. DELETE —— 新文本含改口信号，且与旧文本语义相近（在改同一件事）
      2. NOOP   —— 相似度 >= dup_exact 且没带来新信息（旧文本不短于新文本）
      3. UPDATE —— 相似度 >= dup_merge 且新文本带来了新信息（更长 / 有新词）
      4. ADD    —— 其余

    `supersede=True`（LS3-264 M2）表示"这条旧结论应当被时间性取代"：调用方拿到它
    就该调 `_mark_superseded(old, new_id)` 同时写 `superseded_by` 与 `valid_to`，
    而不是只改文本——「关系」和「时间边界」缺一个，召回就还是会给出过时结论。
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
    # LS3-264：**几乎一模一样的重复句不算改口**。
    # 旧句本来就带"改用/不再"时（"改用 MySQL 了"），再抄一遍 sim≈1.0，
    # 若直接走 DELETE 会把同义重复判成"旧结论被取代"。重复只该走 NOOP。
    _dup_like = sim >= 0.90 and not new_terms_extra

    # 判据顺序（阈值针对 bigram 分词实测校准，见函数 docstring）：
    # 1) DELETE：改口信号 + 有一定主题重合。改口往往换掉关键词，sim 天然偏低
    #    （实测 "用 MySQL" vs "不再用 MySQL 改用 PostgreSQL" 只有 0.33），
    #    所以这里门槛只要求 0.25，主要靠改口信号本身。
    if has_cue and sim >= 0.25 and not _dup_like:
        return {"op": "DELETE", "sim": round(sim, 3), "supersede": True,
                "reason": "含改口信号且与旧记忆主题相关，旧结论应被取代"}

    # 1b) 记录一条**已知边界**（LS3-264 实测，不改阈值）：0.25 这道门槛偏严。
    #   5 组真实改口实测 jaccard 只有 0.111~0.250（"数据库用 MySQL" →
    #   "不再用 MySQL 了，改成 PostgreSQL" = 0.111），一半落在门槛之下仍抓不到。
    #   为什么会这样：改口句必然引入新词（PostgreSQL/改成/不再），并集被撑大。
    #   为什么不顺手把门槛降到 0.12：试过「强替换词 + 共享技术锚词」这条不依赖
    #   jaccard 的补充判据，正例能过，但反例同样命中——"把 Redis 日志级别改成 debug"
    #   会把「Redis 端口是 6379」判成改口、直接藏起一条仍有效的记忆。
    #   冲突/取代是本仓一以贯之的"宁可漏不可误伤"，所以这里只**记录**边界、不扩判据；
    #   真要覆盖低重合改口，应该靠 mem_slot 这类结构化槽位，而不是继续放宽字面阈值。
    #   （顺带：DELETE 判据本身仍然保留，只是不擅自改它已校准的阈值。）

    # 2) NOOP：几乎完全重复，且没带来任何新信息
    #    bigram 分词下，完全一致是 1.0，加一个字就会掉到 0.9 以下——
    #    所以 0.90 实际等价于"一字不差"。
    if sim >= 0.90 and len(new_s) <= len(old_s) and not new_terms_extra:
        return {"op": "NOOP", "sim": round(sim, 3), "supersede": False,
                "reason": "几乎完全重复且无新信息，只强化旧记忆"}

    # 3) UPDATE：同主题 + 带来新信息（补充后缀实测 sim≈0.77）
    if sim >= 0.70 and (len(new_s) > len(old_s) or new_terms_extra):
        return {"op": "UPDATE", "sim": round(sim, 3), "supersede": False,
                "reason": "与旧记忆同主题但补充了新信息，应更新旧记录"}

    # 4) ADD：全新内容
    return {"op": "ADD", "sim": round(sim, 3), "supersede": False,
            "reason": "相似度不足，作为新记忆写入"}


# ---------------------------------------------------------------- 置顶两态（v6.41.30）
# 用户决策：置顶记忆**能被新证据推翻/降级**（见 v7 评估报告 §1.3 的产品决策）。
PINNED_MODE_REVIEW = "review"        # 置顶，但可被新证据取代（默认）
PINNED_MODE_PERMANENT = "permanent"  # 真永久：只有用户显式 unpin 能解
PINNED_MODES = (PINNED_MODE_REVIEW, PINNED_MODE_PERMANENT)
PINNED_DEFAULT_MODE = PINNED_MODE_REVIEW


def pinned_mode_of(rec: dict) -> str:
    """读一条记忆的置顶模式。老记录没有 `pinned_mode` → 按 `review`（可被推翻）。

    为什么默认是 review 而不是 permanent：用户明确要求"能被新证据推翻"。
    旧语义的"钉死"仍然可用，但要显式 `memory pin <id> --permanent`。
    """
    if not isinstance(rec, dict):
        return PINNED_DEFAULT_MODE
    m = str(rec.get("pinned_mode") or "").strip().lower()
    return m if m in PINNED_MODES else PINNED_DEFAULT_MODE


def is_pin_locked(rec: dict) -> bool:
    """这条置顶是否"锁死"（真永久）。review 模式不算锁死。"""
    return bool(rec.get("pinned")) and pinned_mode_of(rec) == PINNED_MODE_PERMANENT


def resolve_write_pin_mode(kind: str, pin_mode: str | None = None) -> str | None:
    """写入时决定"要不要顺带置顶"，返回要写入的 pinned_mode；None = 不置顶。

    优先级（低层写入的统一口径，勿在别处另写一份）：
      · 调用方显式给了 pin_mode → 以调用方为准：`permanent`/`review` 置顶；
        其它非空值（`none`/`off`/`false`…）表示**明确不想置顶** → 不置顶。
      · pin_mode 为 None（没显式要求）且 kind == identity → 自动 `permanent`
        （身份类记忆写一次就该钉死，除非调用方反对）。
      · 其余情况不置顶。
    """
    if pin_mode is not None:
        _m = str(pin_mode).strip().lower()
        return _m if _m in PINNED_MODES else None
    if str(kind or "").strip().lower() == "identity":
        return PINNED_MODE_PERMANENT
    return None


def _apply_write_pin(rec: dict, kind: str, pin_mode: str | None = None) -> str | None:
    """把 resolve_write_pin_mode 的结果落到记录上。

    字段与 `bulk_memory_action(action="pin")` 完全一致（pinned=True + pinned_mode），
    不新增任何字段名——两处置顶必须同一种存法，否则 show/召回各读一半。
    """
    if not isinstance(rec, dict):
        return None
    mode = resolve_write_pin_mode(kind, pin_mode)
    if mode:
        rec["pinned"] = True
        rec["pinned_mode"] = mode
    return mode


def _downgrade_pin(old: dict, new_id: str, now: int) -> bool:
    """新证据取代了置顶记忆 → 降级（取消 pinned 并留痕）。返回是否降过。

    **只在 review 模式下生效**；permanent 一律不动（返回 False），
    由调用方按原逻辑拒绝或留冲突待审。
    """
    if not isinstance(old, dict) or not old.get("pinned"):
        return False
    if pinned_mode_of(old) == PINNED_MODE_PERMANENT:
        return False
    old["pinned"] = False
    old["pinned_downgraded_at"] = int(now)
    old["pinned_downgraded_by"] = str(new_id or "")
    old["pinned_downgrade_reason"] = "被新证据取代（原为可复核置顶）"
    return True

def _mark_superseded(old: dict, new_id: str, now: int | None = None) -> dict:
    """LS3-264（M2）：把一条旧记忆标记为"已被新结论取代"——**关系 + 时间一起写**。

    为什么必须是一个函数而不是各处各写一行：库里表达"过时"有两个字段族，
    它们是互补的、不是重复的（v6.40.1 起的双时态）：

      · `superseded_by` = **被谁取代**（关系；mem_slot / dream / 人工裁决都在用）
      · `valid_to`      = **从什么时候起不算数**（时间边界；召回过滤与唤醒值折扣读它）

    只有 `superseded_by` 时，"翻旧账"（`recall(history=True)`、`show`、按时间段检索）
    拿不到时间边界，`activation` 也看不出"这条已经过期"；只有 `valid_to` 时，
    又无法沿链回溯"换成谁了"。所以两者必须在**同一个写入点**落地，避免两套口径打架。

    兼容性：`superseded_by` 的既有语义与消费方（mem_recall 过滤、dream 回溯、
    diagnose 死链检查、persona 的改口统计）全部保持不变——本函数只**追加** `valid_to`
    与 `valid_from`，不删不改任何既有字段。老记录没有 `valid_from`/`valid_to`，
    这里按 `created` 补齐（"从记下来那天起成立"），行为与改动前一致。
    """
    if not isinstance(old, dict):
        return old
    _now = int(now if now is not None else now_ts())
    old["superseded_by"] = str(new_id or "")
    old["valid_to"] = _now
    # v6.41.30：置顶两态——review 模式的置顶**允许被新证据推翻**（降级留痕）；
    # permanent 模式保持旧语义（不动 pin，由调用方拒绝或转冲突待审）。
    try:
        _downgrade_pin(old, new_id, _now)
    except Exception:
        pass
    # 双时态的起点：只有老记录缺这个字段（新记录 make_record 一定写）。
    if old.get("valid_from") is None:
        try:
            old["valid_from"] = int(_num(old.get("created"), _now))
        except Exception:
            old["valid_from"] = _now
    old["updated"] = _now
    return old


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


# ---------------------------------------------------------------- persona 懒导入桥
# v6.41.48：memory.py 里 3 处调用了 `load_persona()` / `save_persona()`，但这两个
# 名字定义在 persona.py，memory.py **既没导入也没定义** → 调用即 NameError：
#   · ai_persona_changes()          → 人格改动通知永远拿不到
#   · mark_persona_changes_viewed() → 点"已查看"直接崩
#   · stats()                       → 保留率/perosna_name/心情 全算不出（用户报的"保留率有问题"）
# 不做模块级 import：persona.py 多处 `import memory as _mem`，两边模块级互导有
# 初始化顺序风险。用懒导入（调用期才 import）最稳，且与仓内既有风格一致。
def load_dream_state() -> dict:
    """读做梦状态（懒导入 dream，memory.py 自身 globals 没有这个名字）。"""
    import dream as _dream_mod
    return _dream_mod.load_dream_state()


def rationality() -> dict:
    """理智状态（懒导入 emotion）。"""
    import emotion as _emotion_mod
    return _emotion_mod.rationality()


def desire_nudge(changes: dict, cooldown: float | None = None) -> dict:
    """六欲牵动（懒导入 emotion）。"""
    import emotion as _emotion_mod
    return _emotion_mod.desire_nudge(changes, cooldown)


def _emotions_dict() -> dict:
    """情绪词表（懒导入 emotion.EMOTIONS）。"""
    import emotion as _emotion_mod
    return _emotion_mod.EMOTIONS


def load_persona() -> dict:
    """读 persona（懒导入 persona 模块，避免循环导入）。"""
    import persona as _persona_mod
    return _persona_mod.load_persona()


def save_persona(p: dict) -> None:
    """写 persona（懒导入 persona 模块）。"""
    import persona as _persona_mod
    return _persona_mod.save_persona(p)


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
                    # LS3-264（M2）：人工转正同样是"新结论取代旧结论"，
                    # 双时态必须和 superseded_by 一起落地（否则历史查询/唤醒值看不到失效时间）
                    _mark_superseded(old, mid)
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
            # v6.41.30：置顶两态——**只有 permanent 才拒 discard**。
            # review 模式的置顶"能被新证据推翻"（用户决策），所以允许 discard 并降级留痕。
            if target.get("pinned"):
                if is_pin_locked(target):
                    raise ValueError(
                        "这条记忆是永久置顶（--permanent）的，不能 discard。"
                        "如确需处理，先 `memory unpin` 取消置顶。")
                _downgrade_pin(target, "discard", now_ts())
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
        # LS3-264（M2）：人工裁决与自动取代走同一个写入点——关系（被谁取代）
        # 与时间边界（何时起不算数）必须一起写，否则两条口径会漂移。
        _mark_superseded(l, winner_id)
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


# ---------------------------------------------------------------- 长期降级（v6.41.33）
def demote_aged_layers(limit: int = 200, dry_run: bool = False) -> dict:
    """强度实质归零的记忆，沿阶梯下一层：cortex → hippo → dust → archive。

    用户原话：「记忆强度变成 0 的就归档，然后长期的强度变成 0 的话就变成短期，
    再减少就变成淡忘，再减少就变成归档。」

    阶梯语义（为什么一级一级走，而不是一步到底）：
      · 每一层都是一次"重新竞争"的机会——落到 hippo 还可能被用到而回升，
        直接跳到 archive 是不可逆的沉底；
      · 每次只降**一级**，这样强度继续掉才会继续降，避免一次抖动就打到底。

    为什么要写盘而不是只在读的时候算：
      · layer 是**持久标签**，用户在列表/注入里看到的就是它；只改读数等于没改；
      · 每条都写 `layer_demoted_at`/`layer_demoted_reason` 留痕，可用 revive 反悔。

    保护：pinned/frozen/verbatim/identity/correction/待审 一律不动（与既有口径一致）。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法降级。")
    now = now_ts()
    picked = []
    with _locked(HOME / "hippocampus.jsonl"):
        records = load_all()
        for m in records:
            if not isinstance(m, dict):
                continue
            try:
                if not _should_demote_layer(m, now):
                    continue
            except Exception:
                continue
            picked.append(m)
            if len(picked) >= max(1, int(limit)):
                break
        if not picked:
            return {"ok": True, "demoted": 0, "ids": [], "dry_run": bool(dry_run)}
        ids = [str(m.get("id")) for m in picked]
        if not dry_run:
            for m in picked:
                _ret = _retention(m, now)
                _from = str(m.get("layer") or "")
                _to = _ladder_next_of(_from) or "archive"
                m["layer"] = _to
                m["layer_demoted_at"] = now
                m["layer_demoted_from"] = _from
                m["layer_demoted_reason"] = (
                    "强度已降到 %.3f、闲置超过 %d 天——%s 降到 %s"
                    % (_ret, _DEMOTE_MIN_IDLE_DAYS, _from, _to))
                m["updated"] = now
            # ⚠ v6.41.35：降到 archive 的**不能走 save_all**——它故意跳过 ARCHIVE_LAYER
            # （避免整库覆写把归档文件清空），那样热层删了、归档又没写 → 记忆直接消失。
            # 走 `_append_archive()` 专用通道，并遵循它的顺序：**先写 archive、再从热层删**。
            _arch_new = [m for m in picked if m.get("layer") == "archive"]
            if _arch_new:
                _append_archive(_arch_new)
            save_all(records)
            audit_log("system", "demote_layer", ",".join(ids[:5]),
                      "衰减阶梯降级：%d 条（强度过低且长期未访问）" % len(ids))
    return {"ok": True, "demoted": len(ids), "ids": ids, "dry_run": bool(dry_run),
            # dry-run 时没写 layer_demoted_from，按当前层+阶梯下一层现算（否则显示 None→x）
            "moves": [("%s→%s" % (m.get("layer_demoted_from") or m.get("layer"),
                                  m.get("layer") if m.get("layer_demoted_at")
                                  else (_ladder_next_of(str(m.get("layer") or "")) or "archive")))
                      for m in picked]}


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
                      "pin", "unpin", "freeze", "unfreeze", "delete", "purge"):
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
            if action in ("discard", "delete", "purge") and m.get("pinned") and m.get("layer") != "dust":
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
                # v6.41.30：置顶两态——value 可指定 "permanent"（真永久、新证据不可推翻）
                # 或 "review"（默认：可被新证据推翻，被取代时自动降级并留痕）。
                _mode = str(value or "").strip().lower()
                m["pinned_mode"] = _mode if _mode in PINNED_MODES else PINNED_DEFAULT_MODE
            elif action == "unpin":
                m["pinned"] = False
                m.pop("pinned_mode", None)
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
            elif action == "purge":
                # 批量物理删除：严格先写入软删除台账留底防误删，再从列表移除
                _ledger_add_strict(m, reason="bulk-purge")
                _cut_assoc_links(m["id"])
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
            if action == "purge":
                # purge 动作：将删除的记录从主记录集中剔除，同时检查清理 archive 副本
                purged_ids = {m["id"] for m in records if m.get("id") in want and m["id"] not in skipped_pinned}
                records = [m for m in records if m.get("id") not in purged_ids]
                save_all(records)
                try:
                    with _locked(HOME / "archive.jsonl"):
                        archive = load_archive()
                        if any(m.get("id") in purged_ids for m in archive):
                            archive = [m for m in archive if m.get("id") not in purged_ids]
                            write_jsonl(HOME / "archive.jsonl", archive)
                except Exception as _e:
                    log_event("memory", f"批量彻底删除清理 archive 异常: {_e}", level="warn")
            else:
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
    """淡忘区超量自动归档 —— **v6.41.48 起默认关闭**。

    用户反馈：「归档的有没有用我想删掉，因为人记不住的事情也会忘掉」。
    实测 archive 已 1024 条（比活跃 867 还多），其中 94% 从未被访问；
    而 archive 不进召回/注入，等于换个地方堆死数据。
    所以默认不再自动从 dust 往 archive 搬（淡忘层本身就是可 revive 的软遗忘终点）。
    想恢复旧行为：config 里 `dust_auto_archive: true`。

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


# ---------------------------------------------------------------- 归档层治理（v6.41.48）
ARCHIVE_PRUNE_MIN_AGE_DAYS = 14      # 只清理够旧的（给它被翻到的机会）
# 实测 archive 年龄最大只有 50 天、中位 21 天 → 30 天阈值只能捞到 1 条，
# 等于命令没用。取 14 天可清 ~617 条（60%），且这些都是「2 周没被任何人翻到」的。
ARCHIVE_PRUNE_MAX_IMPORTANCE = 0.60  # 只清理不重要的
ARCHIVE_PRUNE_MAX_ACCESS = 0     # 只清理从未被访问过的


def archive_prune(min_age_days: int | None = None,
                  max_importance: float | None = None,
                  dry_run: bool = False) -> dict:
    """清理归档层里的死数据：移入**垃圾桶**（不删除），按用户规矩带时间戳。

    为什么只挑「从未被访问 + 低重要度 + 够旧」：
      · 归档层本来就不参与召回/注入，被判死的标准只能是"没人需要它"；
      · 被访问过（access_count>0）说明有人真的查过 → 留着；
      · importance 高的可能是大事 → 留着；
      · 太新的还没机会被翻到 → 留着（最小 30 天）。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法清理归档。")
    import time as _time
    _min_age = int(min_age_days if min_age_days is not None else ARCHIVE_PRUNE_MIN_AGE_DAYS)
    _max_imp = float(max_importance if max_importance is not None else ARCHIVE_PRUNE_MAX_IMPORTANCE)
    now = now_ts()
    arch = load_archive()
    picked = []
    for m in arch:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        if int(_num(m.get("access_count"), 0)) > ARCHIVE_PRUNE_MAX_ACCESS:
            continue
        if _num(m.get("importance"), 0.5) > _max_imp:
            continue
        if (now - _num(m.get("created"), now)) < _min_age * DAY:
            continue
        if m.get("pinned"):
            continue
        picked.append(m)
    ids = [str(m.get("id")) for m in picked]
    if dry_run or not picked:
        return {"ok": True, "pruned": len(ids), "ids": ids[:50],
                "dry_run": bool(dry_run), "total_archive": len(arch)}
    # 移入垃圾桶（带时间戳 + 来源），不直接删
    try:
        import trash as _trash_mod
        root = _trash_mod.trash_root()
    except Exception:
        root = HOME.parent / "垃圾桶"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    stamp = _time.strftime("%Y%m%d-%H%M%S")
    out_path = root / ("%s__archive_prune.jsonl" % stamp)
    with _locked(HOME / "archive.jsonl"):
        arch = load_archive()
        drop = {str(m.get("id")) for m in picked}
        keep = [m for m in arch if str(m.get("id")) not in drop]
        gone = [m for m in arch if str(m.get("id")) in drop]
        try:
            with out_path.open("w", encoding="utf-8") as f:
                for m in gone:
                    f.write(json.dumps(m, ensure_ascii=False) + "\n")
        except OSError as exc:
            return {"ok": False, "reason": "垃圾桶写入失败：%s" % exc, "pruned": 0}
        header = {"_schema": "archive_header", "format": "lingshu-archive", "version": "1.0"}
        write_jsonl(HOME / "archive.jsonl", [header] + keep)
    try:
        audit_log("system", "archive_prune", ",".join(ids[:5]),
                  "归档层清理 %d 条 → 垃圾桶 %s" % (len(ids), out_path.name))
    except Exception:
        pass
    return {"ok": True, "pruned": len(ids), "ids": ids[:50], "dry_run": False,
            "trash": str(out_path), "total_archive": len(keep)}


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
    # 2026-12-30（数据审查）：正文里的 `#1#2#3`、`#121218`（CSS 色值）、纯 hex 会被
    # 上面的 `#词` 提取当成标签 —— 实测库里 81 个纯数字标签（"1"…"13"、"121218"）。
    # 标签是检索/图谱的维度，纯数字/hex 只会制造噪声，这里统一剔掉。
    def _is_junk_tag(t: str) -> bool:
        s = str(t).strip()
        if not s:
            return True
        if s.isdigit():                       # 纯数字（#1 / #121218）
            return True
        if re.fullmatch(r"[0-9a-fA-F]{3,8}", s) and not s.isalpha():
            # 纯 hex（含数字）——颜色值/十六进制 id；全字母的如 "deadbeef" 极罕见，放过
            return True
        return False
    tags = [t for t in tags if not _is_junk_tag(t)]
    if len(tags) > 12:                        # 单条记忆标签过多（实测有 29 个）也是噪声
        tags = tags[:12]
    # importance 可能是模型产出的字符串（如 "0.8"）或 NaN——统一走 _num 强转，坏值回落启发式
    imp = heuristic_importance(text, kind) if importance is None else _num(importance, heuristic_importance(text, kind))
    if imp > 1.0:  # 允许 0-10 分制
        imp = imp / 10.0
    rec = {
        "id": _new_id(text, ts),
        "created": ts,
        "last_access": ts,
        # v6.40.1（MQ-002）：时间有效性（双时间轴）。
        # 借鉴 Zep/Graphiti 的 valid time / transaction time 区分：
        #   · created     = 入库时间（什么时候被记下来的）
        #   · valid_from  = 这条事实**从什么时候开始成立**（缺省同 created）
        #   · valid_to    = 到什么时候失效（None = 仍有效）
        # 为什么必须和衰减分开：衰减管「还记不记得住」，有效期管「还算不算数」。
        # 合成一个字段就无法表达"我记得，但它已经过期了"——那正是要回答
        # "他上个月叫什么"所必需的状态。（调研文档明确列为 P0-2）
        "valid_from": ts,
        "valid_to": None,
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
            # v6.41.24：**跳过元数据行**。
            # archive.jsonl 首行是 {"_schema": "archive_header"}（LS2-012 加的），
            # `load_archive()` 会跳过它，但这里原是纯行数统计（为了不把全库载进内存），
            # 于是 archive 口径比 load_archive() **恒多 1**：
            # 面板/status 显示 738，而 stats 与 load_archive() 都是 737。
            # 现在只对首行做一次 schema 判断，仍保持"流式不载库"的性能特性。
            _n = 0
            with fp.open(encoding="utf-8-sig", errors="replace") as _fh:
                for _idx, _ln in enumerate(_fh):
                    if not _ln.strip():
                        continue
                    if _idx == 0 and '"archive_header"' in _ln:
                        continue
                    _n += 1
            counts[layer] = _n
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
             refs: list | None = None,
             pin_mode: str | None = None) -> tuple:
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
    # v6.41.48：EMOTIONS 定义在 emotion.py，memory 自身 globals 没有 → 传 emotion 即崩。
    _EMO = _emotions_dict()
    if emotion and emotion not in _EMO:
        raise ValueError(f"没有这种情绪：{emotion}"
                         f"（可用：开心/生气/难过/焦虑/感动…共 {len(_EMO)} 种，"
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
                # 写入时置顶：显式 pin_mode 优先；identity 类且调用方没显式要求时自动永久。
                # 合并路径也要落，否则"同一条身份记忆第二次写入"会丢掉置顶。
                _apply_write_pin(m, kind, pin_mode)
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
        # LS3-264（M2）：改口判定需要"新文本带改口信号"才可能成立，先在循环外
        # 算一次——否则每条写入都要给库里每条同类旧记录跑一遍 adjudicate_op。
        _new_has_rule_cue = any(c in str(text) for c in _OP_CHANGE_CUES)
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
            # v6.40.2（MQ-003）：**同槽位判定**——补 jaccard 抓不到的「改口」。
            # 实测 jaccard 在改口场景全部失效（低字面重合、高语义冲突）：
            #   我叫 Alice vs 我叫 Bob        = 0.333
            #   我的职业是程序员 vs 设计师      = 0.400
            #   我住在北京 vs 我住在上海        = 0.333
            # 全部低于 0.55 下限，所以「Alice→Bob」这种最典型的改口检测不到
            # （mem0 issue #4904 的事故形态：两条并存，模型同时检索到矛盾答案）。
            _slot_hit = None
            try:
                import mem_slot
                _slot_hit = mem_slot.same_slot_change(text, old_text)
            except Exception:
                _slot_hit = None
            if _slot_hit is not None:
                _slot, _old_val, _new_val = _slot_hit
                rec["slot_change"] = {"slot": _slot, "from": _old_val, "to": _new_val}
                # 用户亲口改口 → 立即取代；AI 来源 → 进待审（与下面的既有策略一致）
                if source != "user":
                    old.setdefault("conflicts", [])
                    if rec_id_pending not in old["conflicts"]:
                        old["conflicts"].append(rec_id_pending)
                    old["conflict_flag"] = True
                    conflicts.append(old["id"])
                    continue
                old["superseded_by"] = rec["id"]
                # MQ-002 联动：被取代时**同时写无效时间**——
                # superseded_by 说"被谁取代"，valid_to 说"何时起不算数"，两者互补
                # LS3-264（M2）：统一走 _mark_superseded，保证 valid_from 也补齐
                _mark_superseded(old, rec["id"])
                rec.setdefault("links", [])
                if old["id"] not in rec["links"]:
                    rec["links"].append(old["id"])
                superseded.append(old["id"])
                continue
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
                # LS3-264（M2）：取代必须同时写 valid_to —— 旧实现这里只打了
                # superseded_by（召回靠它跳过），但 `history=True`/`activation`/按时段
                # 检索都拿不到"何时起不算数"，双时态只落了一半。
                _mark_superseded(old, rec["id"])
                rec.setdefault("links", [])
                if old["id"] not in rec["links"]:
                    rec["links"].append(old["id"])
                superseded.append(old["id"])
                continue
            # v6.40.2 同槽位 + v6.41 双时态之后仍有一类改口抓不到：
            # **带改口信号、但字面重合很低**（"用 MySQL" → "不再用 MySQL 改用 PostgreSQL"
            # 实测 jaccard≈0.33，落在 0.55 下限之下）。这正是 adjudicate_op 的 DELETE
            # 判据（改口词 + 主题重合 ≥0.25）。以前它只是"算出来没人用"的死函数，
            # LS3-264（M2）把它接进写入链路：DELETE 判定 = 旧结论该被时间性取代。
            _op = None
            if _new_has_rule_cue:
                try:
                    _op = adjudicate_op(text, old_text, new_terms=new_terms,
                                        old_terms=old_terms)
                except Exception as _e_op:
                    log_event("memory", f"写入裁决跳过：{_e_op}", level="warn")
                    _op = None
            if _op and _op.get("op") == "DELETE":
                # 双保险：置顶的旧记忆与用户亲手记下的改口证据不许被自动判死
                # （pinned = 用户明确要留；correction = 改口的第一手证据）。
                if old.get("pinned") or old.get("correction"):
                    continue
                if source != "user":
                    # AI 说法仍不静默裁决：进待审（与上面两个分支同一策略）
                    old.setdefault("conflicts", [])
                    if rec_id_pending not in old["conflicts"]:
                        old["conflicts"].append(rec_id_pending)
                    old["conflict_flag"] = True
                    conflicts.append(old["id"])
                    continue
                old["op_change"] = True          # 留痕：这次是"改口判定"而不是"字面相似"
                _mark_superseded(old, rec["id"])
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
        # 写入时置顶：显式 pin_mode 优先；identity 类且调用方没显式要求时自动 permanent。
        # 字段走 _apply_write_pin，与 bulk pin 同一套（pinned / pinned_mode）。
        _apply_write_pin(rec, kind, pin_mode)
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


def search_memory(query: str, k: int = 10, include_archive: bool = True,
                 include_dust: bool = True, include_folded: bool = True) -> list:
    """v6.32.5（LS3-219）：纯关键词搜「已压缩/已归档/已折叠」的记忆。

    与 recall 的分工：
      · recall       = 语义模糊联想，走打分排序，默认只看活跃层；
      · search_memory = **字面命中**，专门翻别人默认看不到的地方
        （归档层 archive / 淡忘区 dust / 已折叠只剩 gist 的条目），
        回答"这条我确定记过，但想不起来在哪"的场景。

    实现刻意简单（子串 + 分词命中数），不复用 recall 的打分链路：
    归档层动辄几百条，走 BM25/向量会把一次检索拖到秒级，而这里要的是"快而全"。
    """
    q = (query or "").strip().lower()
    if not q:
        return []
    terms = [t for t in re.split(r"[\s,，、;；]+", q) if t] or [q]

    pool = []
    try:
        for m in load_all():
            layer = m.get("layer")
            if layer in ("cortex", "hippo"):
                pool.append(m)
            elif layer == "dust" and include_dust:
                pool.append(m)
        if include_archive:
            for m in load_archive():
                pool.append(m)
    except Exception as e:
        log_event("search_memory", f"读取记忆失败：{e}", level="warn")
        return []

    hits = []
    for m in pool:
        if include_folded is False and m.get("folded"):
            continue
        # 搜正文 + gist + 标签；已折叠的正文在 folded_text 里
        blob = " ".join([
            str(m.get("text") or ""),
            str(m.get("gist") or ""),
            str(m.get("folded_text") or ""),
            " ".join(str(t) for t in (m.get("tags") or [])),
        ]).lower()
        if not blob:
            continue
        score = sum(blob.count(t) for t in terms)
        if score <= 0:
            continue
        # 全短语命中额外加分（更像用户真正想要的那条）
        if q in blob:
            score += 5
        hits.append((score, m))

    hits.sort(key=lambda x: (x[0], _num(x[1].get("created"), 0)), reverse=True)
    out = []
    for score, m in hits[:k]:
        out.append({
            "id": m.get("id"),
            "layer": m.get("layer"),
            "folded": bool(m.get("folded")),
            "score": score,
            "created": int(_num(m.get("created"), 0)),
            "text": str(m.get("folded_text") or m.get("text") or m.get("gist") or ""),
            "tags": list(m.get("tags") or []),
        })
    return out


def recall_raw(memory_id: str) -> dict | None:
    """v6.32.5（LS3-219）：按 id 取一条记忆的**原文**（含已折叠/已归档/淡忘）。

    与 `memory show` 的区别：那个走注入口径（可能只给 gist），
    这个明确返回 folded_text 优先的完整正文，供"我要看原话"的场景。
    找不到返回 None（CLI 侧据此报错，不静默假成功）。
    """
    mid = (memory_id or "").strip()
    if not mid:
        return None
    # 活跃层 + 淡忘
    try:
        for m in load_all():
            if m.get("id") == mid:
                return {
                    "id": mid,
                    "layer": m.get("layer"),
                    "folded": bool(m.get("folded")),
                    "text": str(m.get("folded_text") or m.get("text") or ""),
                    "gist": str(m.get("gist") or ""),
                    "tags": list(m.get("tags") or []),
                    "created": int(_num(m.get("created"), 0)),
                    "importance": round(_num(m.get("importance"), 0.5), 3),
                }
    except Exception as e:
        log_event("recall_raw", f"活跃层读取失败：{e}", level="warn")
    # 归档层
    try:
        for m in load_archive():
            if m.get("id") == mid:
                return {
                    "id": mid,
                    "layer": m.get("layer") or ARCHIVE_LAYER,
                    "folded": bool(m.get("folded")),
                    "text": str(m.get("folded_text") or m.get("text") or ""),
                    "gist": str(m.get("gist") or ""),
                    "tags": list(m.get("tags") or []),
                    "created": int(_num(m.get("created"), 0)),
                    "importance": round(_num(m.get("importance"), 0.5), 3),
                }
    except Exception as e:
        log_event("recall_raw", f"归档层读取失败：{e}", level="warn")
    return None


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
                if m.get("pinned") and is_pin_locked(m):
                    # v6.41.30：只有 permanent 置顶才拒 forgotten；
                    # review 模式可被推翻 → 允许并降级留痕。
                    raise ValueError(
                        "这条记忆是永久置顶（--permanent）的，不能移入淡忘区。"
                        "如确需淡忘，先取消置顶（或手动处理）。")
                if m.get("pinned"):
                    _downgrade_pin(m, "forget", now_ts())
                m["layer"] = "dust"
                m["forgotten_at"] = now_ts()
                m["detail"] = round(max(0.15, _num(m.get("detail"), 1.0) * 0.5), 2)
                save_all(records)
                # v6.41.25（LS3-257）：**顺手剪掉关联边**。
                # 原来 forget 只把记忆降层，assoc.jsonl 里指向它的边原样留着：
                #   · `memory diagnose` 的 dead_links 只看 links/conflicts/superseded_by，
                #     查不出 assoc 的悬空边
                #   · `fix-links` 也不清 assoc
                #   → 边既不会自己消失，也没有工具能清，只能一直烂在那儿。
                # 淡忘层的记忆不会再被正常召回，留着边只会让图谱越算越脏。
                try:
                    _cut_assoc_links(memory_id)
                except Exception as _e:        # 剪边失败不该让 forget 失败
                    log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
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
        # v6.42：面板进程 chdir 到数据目录后，os.getcwd() 不再是用户的工作区。
        # 优先用切换前记下的 LINGSHU_STARTUP_CWD，否则记到的分支会是数据目录的。
        cwd = str(path or os.environ.get("LINGSHU_STARTUP_CWD") or os.getcwd())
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
            "rate": round(used / recalled, 3) if recalled else 0.0, "bad": bad,
            # 2026-12-30（数据审查）：样本太少（实测 events=3、recalled=14、used=1）
            # 时这个 rate 没有统计意义（7%）。标出来，别让使用者把它当准数。
            "low_sample": len(rows) < 10,
            "min_events": 10}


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
    # LS3-264（M1）：**会话收尾触发事实抽取**。work flush 的语义就是"会话结束前
    # 决定留下什么"，这里的暂存条目正是这一轮值得留的东西——旧实现只在 capture
    # 里调抽取器，收尾这条路一次都不跑，抽取器等于死代码。
    # 默认只在配了模型端点时真跑（enabled 缺省 auto），没配零开销；显著性闸+幂等
    # 在 extract_facts_for 内部，寒暄/重复文本不会产生网络调用或重复入库。
    _fx = {"skipped": "no-work"}
    _texts = [str(s.get("text") or "") for s in saved if str(s.get("text") or "").strip()]
    if _texts:
        try:
            _fx = extract_facts_for("\n\n".join(_texts), session="work-flush",
                                    purpose="session-close")
        except Exception as _e_fx:  # noqa: BLE001
            log_event("memory", f"收尾事实抽取失败：{_e_fx}", level="warn")
            _fx = {"ok": False, "reason": str(_e_fx)}
    return {"saved": saved, "dropped": dropped, "extract": _fx}


# ---------------------------------------------------------------- 话题栈（拟人闲聊）
# 话题栈已拆到 mem_topic.py（v3.69），下方由文件末尾的 star-import 提供。
# ---------------------------------------------------------------- 上下文封存（capture）


# ---------------------------------------------------------------- 上下文封存（capture）

VERBATIM_DIR = HOME / "verbatim"
CAPTURE_MIN_LEN = 4


# ---------------------------------------------------------------- 事实抽取触发点（LS3-264 M1）
# 为什么需要统一入口：抽取器（mem_extract）本身没问题，问题在**触发面**——
# 旧实现只在 capture() 里调一次，而 capture 是"原文搬运"（手动、低频）。
# 于是「会话收尾」「摘要」这些真正该产出"重点"的时刻，抽取器一次都不跑，成了死代码。
# 这里把触发、幂等、落库三件事收口成一个函数，任何收尾型通路调一行即可。

_FACT_EXTRACT_STATE = "fact-extract-state.json"
_FX_KEEP_HASHES = 40        # 每个会话保留多少条已抽取指纹（够覆盖一个长会话）
_FX_KEEP_SESSIONS = 20      # 保留多少个会话的状态（旧的自然淘汰）


def _fx_state_path():
    return HOME / _FACT_EXTRACT_STATE


def _fx_hash(text: str) -> str:
    """抽取幂等指纹：归一（小写/压空白）后取 sha1。

    为什么归一：同一段对话在不同通路里可能带不同空白/大小写，
    不归一就会出现"封存一次抽一遍、收尾再抽一遍"的重复入库。
    """
    _norm = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    return hashlib.sha1(_norm.encode("utf-8")).hexdigest()[:16]


def _fx_state_load() -> dict:
    """读抽取幂等状态。缺文件/坏文件一律返回空结构，绝不抛。"""
    st = {"version": 1, "sessions": {}}
    try:
        p = _fx_state_path()
        if p.exists():
            got = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(got, dict) and isinstance(got.get("sessions"), dict):
                st = {"version": 1, "sessions": got["sessions"]}
    except Exception:
        pass
    return st


def _fx_state_trim(st: dict) -> dict:
    """裁剪状态：每会话留最近 N 条指纹、整体留最近 N 个会话（状态文件不能无限长）。"""
    sessions = st.get("sessions") or {}
    for sid, slot in list(sessions.items()):
        if not isinstance(slot, dict):
            sessions.pop(sid, None)
            continue
        for key in ("src", "facts"):
            rows = slot.get(key)
            if isinstance(rows, list):
                slot[key] = rows[-_FX_KEEP_HASHES:]
        slot["src"] = slot.get("src") or []
        slot["facts"] = slot.get("facts") or []
    if len(sessions) > _FX_KEEP_SESSIONS:
        ordered = sorted(sessions.items(),
                         key=lambda kv: _num((kv[1] or {}).get("ts"), 0), reverse=True)
        st["sessions"] = dict(ordered[:_FX_KEEP_SESSIONS])
    return st


def extract_facts_for(text: str, *, session: str = "default",
                      purpose: str = "session-close",
                      force: bool = False) -> dict:
    """LS3-264（M1）：**统一的事实抽取触发点**——显著性闸 + LLM 抽取 + 幂等去重 + 落库。

    调用约定的三件事（刻意拆开，方便单独关掉）：
      1. 通路开关：`mem_extract.purpose_enabled(purpose)`（capture 默认关、收尾默认开）；
      2. 显著性闸：在 `mem_extract.extract_facts` 内部（寒暄/确认声/单轮提问 → 直接 []）；
      3. 幂等：同一 `session` 下同一段文本（归一后 sha1）只抽一次；抽出的每条事实
         也按指纹去重（同一句结论不会被重复入库）。`force=True` 绕过 1、3 用于手动重抽。

    `purpose` 取值约定：
      · "capture"     —— capture() 封存原文时
      · "session-close" —— work_flush()/会话收尾
      · "session-summary" —— 会话摘要落盘时（M3 通路就位后直接调本函数即可）

    返回 {"ok","purpose","skipped","reason","facts","saved","chars","skip_kind"}；
    任何异常都不外抛——抽取是增值，绝不能拦住封存/收尾本身。
    """
    src = str(text or "")
    out = {"ok": True, "purpose": str(purpose), "skipped": None, "reason": "",
           "facts": 0, "saved": [], "chars": len(src.strip()), "skip_kind": ""}
    try:
        import mem_extract as _mx
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, reason=f"抽取模块不可用：{e}")
        return out
    if not force and not _mx.purpose_enabled(purpose):
        out.update(skipped="disabled",
                   reason="抽取未启用（fact_extract.enabled 或该通路开关关闭）")
        return out
    if not src.strip():
        out.update(skipped="empty", reason="空文本")
        return out
    _sid = str(session or "default").strip()[:64] or "default"
    _h = _fx_hash(src)
    try:
        with _locked(_fx_state_path()):
            st = _fx_state_load()
            slot = st["sessions"].get(_sid)
            if not isinstance(slot, dict):
                slot = {"src": [], "facts": [], "ts": 0, "calls": 0, "skipped": 0}
                st["sessions"][_sid] = slot
            if not force and _h in (slot.get("src") or []):
                out.update(skipped="dedupe",
                           reason="同一会话的这段文本已经抽过（幂等去重）")
                return out
            facts = _mx.extract_facts(src)
            slot["ts"] = int(now_ts())
            slot["calls"] = int(_num(slot.get("calls"), 0)) + 1
            src_rows = list(slot.get("src") or [])
            if _h not in src_rows:
                src_rows.append(_h)
            slot["src"] = src_rows[-_FX_KEEP_HASHES:]
            # 抽不出事实：记 skip 理由（kind=显著性/模型空），供 CLI/面板解释"为什么没记"
            if not facts:
                _sk = _mx.skip_reason() or {}
                slot["skipped"] = int(_num(slot.get("skipped"), 0)) + 1
                atomic_json(_fx_state_path(), _fx_state_trim(st))
                out.update(skipped="no-facts", skip_kind=str(_sk.get("kind") or ""),
                           reason=str(_sk.get("reason") or "没有抽到值得记的事实"))
                return out
            out["facts"] = len(facts)
            fact_rows = list(slot.get("facts") or [])
            saved = []
            for f in _mx.facts_to_memories(facts):
                _fh = _fx_hash(f["text"])
                if _fh in fact_rows:
                    continue          # 同一句结论抽过就不再入库（跨通路/跨次去重）
                try:
                    _rec, _how = remember(f["text"], kind="insight",
                                          tags=list(f.get("tags") or ["抽取"]),
                                          source="ai")
                except Exception as _e2:  # noqa: BLE001
                    log_event("memory", f"抽取结果入库失败：{_e2}", level="warn")
                    continue
                if _how == "created":
                    saved.append(_rec)
                fact_rows.append(_fh)
            slot["facts"] = fact_rows[-_FX_KEEP_HASHES:]
            atomic_json(_fx_state_path(), _fx_state_trim(st))
            out["saved"] = saved
            return out
    except Exception as e:  # noqa: BLE001
        out.update(ok=False, reason=f"抽取触发失败（已跳过）：{e}")
        try:
            log_event("memory", f"事实抽取触发失败：{e}", level="warn")
        except Exception:
            pass
        return out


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


_BROWSER_LOG_RE = re.compile(
    r"Failed to load resource|the server responded with a status of \d{3}|dsh-app://[^\s:]+:\d+",
    re.IGNORECASE,
)


def _is_browser_error_log(text: str) -> bool:
    """判断一段文本是不是浏览器控制台报错（404/403 日志被当成记忆的真实事故）。

    待办 #12：dsh-app 404 控制台日志（单条 777~793 字、重复 95~100%）曾被 capture 入库。
    判据：命中控制台报错骨架后，把 URL / 报错句式 / 标点全剔掉——剩余的「真内容」
    不足 20 字就判为纯报错日志，拒收。
    """
    s = str(text or "")
    if not _BROWSER_LOG_RE.search(s):
        return False
    rest = re.sub(r"dsh-app://[^\s:]+:\d+", " ", s)
    rest = re.sub(r"//app/api/[^\s:]+:\d+", " ", rest)
    rest = re.sub(r"Failed to load resource", " ", rest, flags=re.IGNORECASE)
    rest = re.sub(r"the server responded with a status of \d{3} \([^)]*\)", " ", rest,
                  flags=re.IGNORECASE)
    rest = re.sub(r"[\s\W_]+", "", rest)
    return len(rest) < 20


def _is_hollow_segment(text: str) -> bool:
    """判断一段是不是「空壳」：只有说话人前缀 / 只有 Markdown 标记 / 只有标题，没有正文。

    2026-12-27（待办 #2）：实测 102/1185 条碎片里，`user：`(5字)、`## 总览`(5字)、
    `### 修法`(6字) 这类纯骨架被当成记忆。CAPTURE_MIN_LEN=4 拦不住它们（4 字就够长）。
    2026-12-30（代码审查）：旧判据「剔完剩 <4 字」会**误杀真实短回复**——
    `user：我同意！`、`user：不要删` 都被当空壳丢掉（实测 capture 后只剩 assistant 那句）。
    现在改判：① 只有说话人前缀 → 空壳；② 去掉标点/装饰后什么都不剩 → 空壳。
    **有正文（哪怕很短）一律保留**。
    说明：纯标题行（`## 总览`）在 `_split_segments` 里靠"挂起标题、无正文就丢弃"处理，
    不靠这里——否则合并后的 `## 标题 正文…` 会被误杀。
    """
    s = str(text or "").strip()
    if not s:
        return True
    rest = _SPEAKER_RE.sub("", s).strip()               # 说话人前缀
    if not rest:
        return True                                     # 只有前缀：user：
    core = re.sub(r"[#>*`\s\W_]+", "", rest)            # 去掉标点/装饰/空白
    return len(core) == 0                               # 什么都不剩才叫空壳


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
    # 2026-12-27（待办 #2）：Markdown 标题行不该单独成条。
    # 实测 102/1185 条是碎片（`## 总览` 5 字、`### 修法` 6 字、`user：` 5 字）——
    # 多行文档被逐行切，标题成了独立记忆。修法：标题行**不开新段**，挂起等下一行正文，
    # 与正文合并成一条；若一段里只剩标题/说话人空壳（没有正文），在最后一步丢弃。
    _pending_heads = []      # 挂起的标题行（可连续多个，全部等后续正文一起成段）
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            if cur:
                segs.append(" ".join(cur))
                cur = []
                _pending_heads = []
            # 空行不清空挂起标题：标题后跟空行、下一行才是正文的情况很常见
            # （`## 总览\n\n正文…`）——旧实现这里清空就丢了标题。
            continue
        # Markdown 标题（# ~ ######）：挂起，不单独成段；后面有正文时并进同一段
        if re.match(r"^#{1,6}\s+\S", s) or re.match(r"^#{1,6}$", s):
            if cur:
                segs.append(" ".join(cur))
                cur = []
            _pending_heads.append(s)      # 连续标题全部累积，不互相覆盖
            continue
        # 说话人切换：保留前缀到新段落（speaker attribution）
        if cur and _SPEAKER_RE.match(s):
            segs.append(" ".join(cur))
            cur = [s]
        else:
            if _pending_heads:
                cur.extend(_pending_heads)
                _pending_heads = []
            cur.append(s)
    # 整段只有标题、没有任何正文 → 不单独存（纯碎片），_pending_heads 直接丢弃
    if cur:
        segs.append(" ".join(cur))
    out = []
    for s in segs:
        s = re.sub(r"\s+", " ", s).strip()
        # P9 #58：跳过宿主注入样板（system-reminder / GUI URL / 审批提示）——
        # 它们不是对话内容，存成记忆只会污染库与审核队列。verbatim 原文归档
        # 不经过这里，仍完整保留（可追溯性不受影响）。
        # 待办 #12：浏览器控制台 404/403 报错日志不是对话内容，写入入口直接拒收。
        if (len(s) >= CAPTURE_MIN_LEN and not _is_noise_text(s)
                and not _is_browser_error_log(s)
                and not _is_hollow_segment(s)):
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
    # LS3-137 / LS3-264（M1）：LLM 辅助增量事实抽取。
    # 触发点从"这里手写一段"收口到 extract_facts_for()——它内部有显著性闸
    # （寒暄/确认声/单轮提问直接跳过）、通路开关（capture 热路径默认不触发）与
    # 幂等去重（同一段文本不重复抽）。关闭时它只做一次本地闸判断，等价于什么都不做。
    _fx = extract_facts_for(payload, session=f"capture:{tag or 'default'}",
                            purpose="capture")
    if _fx.get("saved"):
        saved.extend(_fx["saved"])
    return {"saved": saved, "skipped": skipped, "archive": archive,
            "chars": len(payload), "extract": _fx}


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

    def _lesson_text(les: dict) -> str:
        """教训的匹配文本：正文 + 自动抽取的 symptoms/tags/category（v6.35.6）。

        为什么要把自动字段拼进来：下次出问题时我手里拿的是**报错文本**
        （ERR_CONNECTION_TIMED_OUT、NameError…），而教训正文里可能是中文描述，
        两者字面不通。只有把症状签名纳入匹配，教训才真的"能被报错检索到"。
        依据：Mem0 存结构化实体而非抽象标签；可检索复盘库强调每条带一致可搜索元数据。
        """
        parts = [str(les.get("text") or "")]
        for key in ("symptoms", "tags"):
            v = les.get(key)
            if isinstance(v, (list, tuple)):
                parts.extend(str(x) for x in v if x)
        cat = les.get("category")
        if cat:
            parts.append(str(cat))
        return " ".join(parts)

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
            if not _relevant(_lesson_text(les)):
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
    # v6.41.62：教训条数按预算给——预算紧时只给 2 条（最相关的），
    # 不再固定 5 条（5×160=800 字符，实测把 dynamic/recent 挤掉）。
    try:
        import core as _core_ls
        _bt = int((_core_ls.load_config() or {}).get("budget_tokens") or 4000)
    except Exception:
        _bt = 2400
    _k = 5 if _bt >= 3200 else (3 if _bt >= 2000 else 2)
    ls = injectable_lessons(query, k=_k)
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
        # LS3-260（v6.41.28）：60 秒是**有意**的硬地板，不是 bug——
        # 缓存过短（<60s）几乎每次注入都要重建，比不缓存更慢，净亏。
        # 面板设置项 session_state_ttl 的下限已同步改为 60，两端范围一致，
        # 用户不会再设 30~59 被这里静默抬到 60（假开关已消除）。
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
    # v6.41.56（retention-auditor 审查结论）：`avg_retention` 是算术平均，
    # 而实测 87.7% 的活跃记忆**从未被访问过**（access_count==0，R 只按 created 衰减），
    # 把它们算进分母会把均值系统性拉低约 23 个百分点（0.499 vs 仅访问过 0.731）。
    # 所以**保留旧 avg_retention 不动**（兼容既有调用），额外给出更诚实的三个口径：
    #   retention_median  中位数（抗少数高 R 记忆把均值拉高）
    #   retention_seen    只看访问过的（access_count>0）
    #   retention_mature  成熟人群（age≥1 天 且 访问过）——**推荐当主指标**
    _dec_sorted = sorted(decays)
    _n_dec = len(_dec_sorted)
    retention_median = round(_dec_sorted[_n_dec // 2], 3) if _n_dec else 0.0
    _seen = [retention(m, now) for m in active
             if int(_num(m.get("access_count"), 0)) > 0]
    _mature = [retention(m, now) for m in active
               if int(_num(m.get("access_count"), 0)) > 0
               and (now - _num(m.get("created"), now)) >= DAY]
    _ret_seen = round(sum(_seen) / len(_seen), 3) if _seen else None
    _ret_mature = round(sum(_mature) / len(_mature), 3) if _mature else None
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
    # 2026-12-28（待办 #6）：capture 封存的对话原文（tag 含「封存」）**本来就不该被频繁召回**——
    # 它们是"保命原文"，只在原话检索时用。把它们算进"从未命中率"会让 87% 变成假警报
    # （实测 1052 条未命中里 997 条是封存原文）。单独统计，主口径只算"可召回内容"。
    _sealed = sum(1 for m in active if "封存" in (m.get("tags") or []))
    _recallable = n_active - _sealed
    _never_recallable = sum(1 for m in active
                            if "封存" not in (m.get("tags") or [])
                            and int(_num(m.get("access_count"), 0)) == 0)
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
        # v6.41.56：三个更诚实的口径 + 各自样本数（面板据此显示"基于 N 条"）
        "retention_median": retention_median,
        "retention_seen": _ret_seen,
        "retention_mature": _ret_mature,
        "retention_samples": {"all": _n_dec, "seen": len(_seen), "mature": len(_mature)},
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
        # 更诚实的口径：排除封存原文后的「可召回内容」未命中率
        "sealed_count": _sealed,
        "recallable_count": _recallable,
        "never_recallable": _never_recallable,
        "never_recallable_pct": round(_never_recallable / _recallable, 3) if _recallable else 0.0,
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

# v6.32.8（LS3-191 第 2a 步）：注入装配搬到 mem_inject.py，这里回灌保留
# `memory.build_injection` 调用面（/api/inject-preview、cron、CLI 都按这名字调）。
from mem_inject import build_injection, INJECT_DYN_MARKER  # noqa: E402,F401

# v6.32.8（LS3-191 第 2b 步）：召回与联想图搬到 mem_recall.py，这里回灌保留调用面。
from mem_recall import recall, assoc_graph  # noqa: E402,F401
