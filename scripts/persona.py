#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 灵枢 · 人格：身份/性格/内驱、快照回滚、初识与自我设定。"""

from __future__ import annotations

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

# SPEED-1: load_persona 模块级微缓存（见 load_persona docstring）
_lp_cache = None
_lp_cache_mtime = None
_lp_cache_time = 0.0
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from core import *  # noqa: F401,F403

# LS2-028-补（v5.81）：default_onboarding 定义在 emotion.py（跨模块星号合并命名空间
# 依赖），单独 import persona 或 compile_persona 场景会 NameError——补安全 fallback。
try:
    default_onboarding  # noqa: B018
except NameError:
    try:
        from emotion import default_onboarding  # type: ignore
    except Exception:
        def default_onboarding() -> dict:
            return {"stage": "awaiting_user", "asked": False, "user_unsure": False,
                    "answers": {}, "completed": False, "started": 0, "completed_at": None}


# ---------------------------------------------------------------- traits 兼容层
# traits 结构 v2.57 起带溯源：{"好奇": {"value": 86, "evidence": [...], "why": "..."}}
# 旧数据仍是纯数字，所有读取必须走 trait_value()，所有写入走 set_trait()——
# 不建独立 trait_sources，全部信息收拢在 traits 对象内部，避免双源不同步。

def trait_value(t) -> float:
    """兼容读取 trait 数值：新结构取 value，旧结构直接是数字。"""
    return float(t.get("value")) if isinstance(t, dict) else float(t)


def trait_meta(t) -> dict:
    """读取一条 trait 的溯源信息（evidence / why），旧结构返回空壳。"""
    if isinstance(t, dict):
        ev = t.get("evidence")
        return {"evidence": ev if isinstance(ev, list) else [],
                "why": str(t.get("why") or "")}
    return {"evidence": [], "why": ""}


def set_trait(traits: dict, name: str, value, why: str = "", evidence=None) -> None:
    """写入一条 trait（就地修改 traits dict）。

    写入路径规约（evidence 永远是数组，禁止 null）：
      - 初识 interview/self：why="初识时用户指定"（或 AI 自定），evidence=[]
      - 梦境漂移：why=简短行为依据，evidence=[触发 memory id]
      - 面板/手动编辑：why="用户手动调整"，evidence=[]
    LS2-050（v5.83）：强制校验证据链列表——过滤空串/非字符串/非记忆 ID 格式的无效项。
    """
    old = traits.get(name)
    # LS2-050: 清洗 evidence——只保留非空字符串（记忆 ID 形如 m_ 开头，放宽为任意非空串）
    raw_ev = evidence if isinstance(evidence, (list, tuple)) else ([evidence] if evidence else [])
    ev = [str(x).strip() for x in raw_ev if isinstance(x, (str, int)) and str(x).strip()]
    if isinstance(old, dict):
        old["value"] = int(value)
        if why:
            old["why"] = why
        old["evidence"] = ev if ev else (old.get("evidence") if isinstance(old.get("evidence"), list) else [])
    else:
        traits[name] = {"value": int(value), "why": why or "初识时用户指定", "evidence": ev}


# ---------------------------------------------------------------- traits 阻尼与回归（五-F）
# 特质不是"被事件直接写死的数字"，而是带惯性的状态场：
#   1) traits_baseline 记每条特质的基线（长期稳定值）与上次结算时间；
#   2) 每次真正要改人格时，先按半衰期把当前值往基线拉（30 天消化掉一半偏差）；
#   3) 改完把基线朝新值挪一小步——一次性事件大部分会回落，持续偏离才沉淀成真改变。
# 每次写入路径都已先拍 persona_snapshots.jsonl 快照，回滚走既有的 persona rollback。
TRAIT_RELAX_HALF_LIFE = 30 * DAY   # 偏差半衰期：30 天回到基线的一半
TRAIT_BASELINE_ADOPT = 0.15        # 默认基线沉淀比例
# v6.41.26（用户反馈「基线不是 60 左右吗」）：**特质设定点**。
# 基线的锚不能是「当前值」——那样基线跟着值跑，是个棘轮，永远不回落；
# 应该是这个特质「平静时该在的位置」。出厂 60 = 中性偏上。
# 用户要的语义：越高于 60 掉得越快，越低于 60 掉得越慢，60 附近几乎不动。
TRAIT_SET_POINT = 60.0


def _relax_half_life(p: dict) -> float:
    """LS2-039（v5.91）：特质半衰期按性格偏好调节——
    persona.values/style 里偏好"稳重/谨慎"时拉长到 60 天，"敏感/随性"时缩短到 14 天。"""
    try:
        _prefs = " ".join(
            [str(x) for x in (p.get("values") or [])]
            + [str(x.get("text") if isinstance(x, dict) else x)
               for x in (p.get("evolved", {}).get("habits") or [])]
            + [str(x) for x in (p.get("style") or [])])
        _stable_kw = ("稳重", "谨慎", "沉稳", "内敛", "守成")
        _sensitive_kw = ("敏感", "随性", "善变", "灵活", "冲动")
        if any(k in _prefs for k in _stable_kw):
            return 60 * DAY
        if any(k in _prefs for k in _sensitive_kw):
            return 14 * DAY
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return TRAIT_RELAX_HALF_LIFE

def _get_adopt_rate(p: dict) -> float:
    """LS2-029（v5.80）：基线沉淀率随天数动态平滑衰减。
    前 30 天采用 0.15 快速塑形，30 天后平滑衰减至 0.05 维持成熟人格稳重度。"""
    try:
        onb = p.get("onboarding") or {}
        st = _num(onb.get("started") or onb.get("completed_at"), now_ts())
        days = (now_ts() - st) / DAY
        if days < 30:
            return 0.15
        return max(0.05, 0.15 - min(0.10, (days - 30) / 60.0 * 0.10))
    except Exception:
        return 0.15


def _trait_int(value):
    """0-100 整数化；非法值返回 None（基线表可能被手改坏）。"""
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return None


def _trait_baseline_store(p: dict) -> dict:
    tb = p.get("traits_baseline")
    if not isinstance(tb, dict):
        tb = {}
        p["traits_baseline"] = tb
    return tb


def _trait_relax(p: dict, now: float | None = None) -> dict:
    """按半衰期把 traits 拉回基线。返回 {名称: (改前, 改后)}。

    基线缺失时用当前值补一条（当前值即平静状态）；整数没变化就不写 history，
    避免每次调用都堆记账。只动 traits，不碰 identity/drives。

    LS3-252：`homeostasis_enabled` 打开时（默认）改走 `_homeostatic_step`——
    **高于**基线的回落速度仍由本档案的半衰期推出（LS2-039 的 14/30/60 天照旧生效），
    只有**低于**基线那一侧再乘 `slow`（默认 0.25），也就是"跌下去更难爬回来"。
    关掉则逐字退回旧口径（对称半衰期），供对比与回滚。
    """
    now = now if now is not None else now_ts()
    tb = _trait_baseline_store(p)
    tr = p.get("traits") or {}
    hist = p.setdefault("history", [])
    moved = {}
    _hs = _homeostasis_config()
    _half = _relax_half_life(p)          # LS2-039：动态半衰期（14/30/60 天）
    _k = _hs["k"] if _hs["k"] is not None else (math.log(2) / (_half / 3600.0))
    for name, cur_raw in tr.items():
        cur = _trait_int(trait_value(cur_raw))
        if cur is None:
            continue
        item = tb.get(name)
        if not isinstance(item, dict):
            # v6.41.26（用户反馈）：**基线不能等于当前值**。
            # 原来写 `tb[name] = {"value": cur}` —— 当前值 92 就把基线设成 92，
            # 于是"回归"永远原地踏步（基线跟着值跑，是个棘轮）。
            # 用户原话：「基线不是 60 左右吗？数那么高掉的怎么有点慢啊」
            # 正解：基线 = 该特质的**设定点**（出厂默认 TRAIT_SET_POINT=60），
            # 与当前值无关。这样才谈得上"越高于基线掉得越快"。
            tb[name] = {"value": TRAIT_SET_POINT, "ts": now}
            item = tb[name]
            # 基线刚建立：本次不结算（没有"上次结算时间"可比），
            # 下一轮起按 ts 算 elapsed 正常回落。
            continue
        base = _trait_int(item.get("value"))
        if base is None:
            item["value"] = cur
            item["ts"] = now
            continue
        elapsed = max(0.0, now - _num(item.get("ts"), now))
        item["ts"] = now
        if elapsed < 1:
            continue
        if _hs["enabled"]:
            new_f, _reason = _homeostatic_step(cur, base, elapsed / 3600.0,
                                               k=_k, slow=_hs["slow"])
            new = _trait_int(new_f)
        else:
            factor = 0.5 ** (elapsed / _half)
            new = _trait_int(base + (cur - base) * factor)
        if new is None or new == cur:
            continue
        meta = trait_meta(cur_raw)
        set_trait(tr, name, new, why=meta["why"], evidence=meta["evidence"])
        hist.append({"ts": int(now), "field": f"traits.{name}(回归)",
                     "from": cur, "to": new, "why": "基线回归",
                     "source": "trait_relax"})
        moved[name] = (cur, new)
    return moved


def _trait_adopt(p: dict, name: str, old, new, now: float | None = None) -> None:
    """一次真实改动后，让基线朝新值挪一小步（持续偏离才会变成新基线）。

    首次改动时基线从改前值开始——这样这次事件的偏差才有地方回落。
    """
    new_v = _trait_int(new)
    if new_v is None:
        return
    old_v = _trait_int(old)
    now = now if now is not None else now_ts()
    tb = _trait_baseline_store(p)
    item = tb.get(name)
    base = _trait_int(item.get("value")) if isinstance(item, dict) else None
    if base is None:
        tb[name] = {"value": old_v if old_v is not None else new_v, "ts": now}
        return
    item["value"] = _trait_int(base + (new_v - base) * _get_adopt_rate(p))
    item["ts"] = now


# ------------------------------------------------- LS3-252：稳态回归（homeostasis）
# 用户对「好奇 / 理智」这类数值的五条要求：
#   1) 越高下降越快      2) 始终有平衡点   3) 越高也越难升
#   4) 越小下降速度越慢  5) 默认数值是个分水岭
# 逐条对应（模型不是拍脑袋拼的，每条都有人管）：
#   1+2+5 → 均值回归（Ornstein-Uhlenbeck）：衰减力 ∝ 离设定点的距离。
#           越远回落越快、到设定点附近几乎不动；设定点即唯一的平衡点，
#           它左右的"分水岭"就是默认值。
#   3     → 增长饱和：已有 `_soft_apply`（按剩余空间等比收缩），此处**不重复实现**，
#           免得两套上限互相打架。
#   4     → 衰减率**状态相关**：低于设定点时系数再乘 slow（默认 0.25，黏 4 倍）。
# 与旧 `_trait_relax` 的关系（别搞混）：旧口径是**对称**指数回归、30 天半衰期，
# 上下同速。打开 homeostasis 只把「低于基线」那一侧换成 k*slow；
# 「高于基线」那一侧 k 仍由同一个半衰期推出，因此 100→(30 天)→75 这类既有
# 行为逐位不变（见 test_v316_v319_features 的半衰期用例）。
# 这是**跨天结算**：dt 用小时、按两次结算的间隔算，不是每轮对话的微调。
HOMEOSTASIS_ENABLED = True
# v6.41.23：默认 k 定为 0.02/h（半衰期约 34.7h），**不是**由 30 天半衰期推出的
# 0.000963/h。理由（LS3-252 实测）：traits 是整数存储，k=0.000963 时
# 「好奇 93 / 基线 91」隔 22.6 小时只掉 0.04，被 round 吃掉 → 要 12.4 天
# 才掉 1 个整数点，**体感上等于这个功能不存在**。
# 0.02 下：93 一天到 92、三天到 91；100 一天到 96.6、七天到 91.3。
# 代价：v6.41.5 那条「100 经 30 天到 75」的不变量测试要按新半衰期改口径
# （已在 tests/test_v316_v319_features.py 同步）。
HOMEOSTASIS_K = 0.0016     # 稳态回归系数（1/小时）
# v6.41.38（用户反馈「好奇和理智下降得太快了」）：**按平衡点定 k，而不是拍脑袋**。
#
# 关键事实：`_evolve_trait` 的漂移**每天最多 ±1**，而回归是 d×(1-e^(-24k))/天。
# k=0.006 时（好奇 86、基线 60、偏离 26）每天掉 3.5 点 —— 漂移天花板 +1
# **根本补不回来** → 一律跌到平衡点：d* = 1/(1-e^(-24k)) ⇒ 60+7.5 = 67.5。
# 这就是"感觉下降太快"的算术原因：不是体感问题，是落点被锁死在 67。
#
# 取 k 让**平衡点≈当前水平**（活动多时稳得住、停摆时慢慢掉）：
#   k=0.0016 → 半衰期 18 天 / 1天掉 1.0 / 7天掉 6.1 / 平衡 86.5 / 30天 68.2
# 对照（同一 d=26 起点）：
#   k=0.0060  4.8天  1天3.5  7天16.5  平衡 67.5
#   k=0.0030  9.6天  1天1.8  7天10.3  平衡 74.4
#   k=0.0020 14.4天  1天1.2  7天 7.4  平衡 81.3
#   k=0.0016 18.1天  1天1.0  7天 6.1  平衡 86.5   ← 采用
#   k=0.0010 28.9天  1天0.6  7天 4.0  平衡 102（漂到顶，太慢）
# 想要更慢/更快：改面板「稳态回归速度」即可（0.0016 是平衡点≈86 的解）。
HOMEOSTASIS_SLOW = 0.25     # 低值侧衰减系数占 k 的比例：越小越"黏"
HOMEOSTASIS_EPS = 1e-9      # 偏离量小到可忽略时就当已在设定点，一步不动


def _as_bool(val, default: bool = True) -> bool:
    """配置里的布尔值容忍 "false"/"0"/"关" 这类写法。"""
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on", "开", "是"):
        return True
    if s in ("0", "false", "no", "off", "关", "否"):
        return False
    return default


def _homeostasis_config() -> dict:
    """读 homeostasis 配置，坏配置一律退回默认值（绝不因配置崩调用链）。

    键名同时接受扁平 `homeostasis_enabled` / `homeostasis_k` / `homeostasis_slow`
    与嵌套 `homeostasis: {enabled, k, slow}`，嵌套优先。
    默认值留在本模块而不是 core.DEFAULT_CONFIG：老库的 config.json 里没有这几个键，
    **缺键即默认**，用户不必先改配置才有行为。
    """
    cfg = {}
    try:
        _c = load_config()
        if isinstance(_c, dict):
            cfg = _c
    except Exception as _e:                       # 配置坏了不能连累人格结算
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
    sec = cfg.get("homeostasis")
    if not isinstance(sec, dict):
        sec = {}

    def _pick(flat, nested):
        v = sec.get(nested)
        if v is None:
            v = cfg.get(flat)
        return v

    k_v = _num_or_none(_pick("homeostasis_k", "k"))
    slow_v = _num_or_none(_pick("homeostasis_slow", "slow"))
    return {
        "enabled": _as_bool(_pick("homeostasis_enabled", "enabled"), HOMEOSTASIS_ENABLED),
        # v6.41.23：没配时用 HOMEOSTASIS_K（0.02/h），不再退回"由 30 天半衰期推导"
        # 的 0.000963/h——那个值下 traits 整数存储会 round 掉变化，体感等于没有。
        # k <= 0 仍视为没配（0 会让数值永远不动，是坏配置而不是本事）。
        "k": k_v if (k_v is not None and k_v > 0) else HOMEOSTASIS_K,
        "slow": slow_v if (slow_v is not None and slow_v >= 0) else HOMEOSTASIS_SLOW,
    }


def _homeostatic_step(value, baseline, dt_hours, k=None, slow=None):
    """以 baseline 为设定点的稳态回归。

    高于基线：(value-baseline) 按比例快速回归
    等于基线：不动
    低于基线：极慢下降（slow 系数）

    返回 (new_value, reason_dict)。

    用 OU 的**解析解**（指数回归）而不是每步累加 Δ = k*(baseline-value)：
    欧拉法在 dt 很大时（隔一周才结算一次）会振荡、甚至冲过设定点，
    而解析解对任意 dt 都单调不过冲，且"隔多久结算一次"不影响最终落点。

        d     = value - baseline
        k_eff = k          (d > 0，高于设定点：回落快)
              = k * slow   (d < 0，低于设定点：结论性慢)
        new   = baseline + d * exp(-k_eff * dt_hours)
    """
    if k is None or slow is None:
        # 只有没显式传参时才去读配置（_trait_relax 已经算好系数并显式传入，
        # 每笔特质再读一次 config 是白烧 stat+dict 拷贝）
        cfg = _homeostasis_config()
        if k is None:
            k = cfg["k"]
        if slow is None:
            slow = cfg["slow"]
    kk = _num_or_none(k)
    if kk is None or kk <= 0:
        # 没配 k 就用 30 天半衰期对应的速率，与旧口径同速
        kk = math.log(2) / (TRAIT_RELAX_HALF_LIFE / 3600.0)
    ss = _num_or_none(slow)
    if ss is None or ss < 0:
        ss = HOMEOSTASIS_SLOW

    v = _num_or_none(value)
    b = _num_or_none(baseline)
    d_t = _num_or_none(dt_hours)

    def _unchanged(regime: str, why: str) -> tuple:
        return value, {"changed": False, "from": v, "to": v, "delta": 0.0,
                       "direction": "none", "regime": regime, "k_eff": 0.0,
                       "slow": ss, "dt_hours": 0.0, "half_life_hours": None,
                       "why": why}

    if v is None:
        return _unchanged("invalid", "当前值非法（不是数字），不动")
    if b is None:
        return _unchanged("no_baseline", "没有设定点（基线缺失），不动")
    if d_t is None or d_t <= 0:
        return _unchanged("none", "没有时间流逝（dt≤0），不动")

    d = v - b
    if abs(d) < HOMEOSTASIS_EPS:
        return _unchanged("equal", f"已在设定点 {b:g} 上，不动")

    k_eff = kk if d > 0 else kk * ss
    new = b + d * math.exp(-k_eff * d_t)
    new = max(0.0, min(100.0, float(new)))     # 值必须钳在 0-100
    half_life = math.log(2) / k_eff if k_eff > 0 else None
    # k_eff 可能是 0（slow=0 或 k 极小）：那时没有半衰期可言，别拿 None 去格式化
    hl_txt = f"{half_life:.1f}h" if half_life is not None else "∞（k_eff=0，不回落）"
    delta = new - v
    if d > 0:
        why = (f"高于设定点 {b:g} 共 {d:.2f}：按 k={k_eff:.6f}/h 回落"
               f"（半衰期 {hl_txt}），本次 {d_t:.1f}h 掉 {abs(delta):.2f}")
        regime = "above"
    else:
        why = (f"低于设定点 {b:g} 共 {-d:.2f}：慢速回归"
               f"（系数 ×slow={ss:g}，半衰期 {hl_txt}），"
               f"本次 {d_t:.1f}h 涨 {abs(delta):.2f}")
        regime = "below"
    return new, {"changed": abs(delta) > 1e-12, "from": round(v, 3),
                 "to": round(new, 3), "delta": round(delta, 4),
                 "direction": "down" if delta < 0 else ("up" if delta > 0 else "none"),
                 "regime": regime, "k_eff": round(k_eff, 8), "slow": ss,
                 "dt_hours": round(d_t, 2),
                 "half_life_hours": round(half_life, 2) if half_life else None,
                 "why": why}


def homeostasis_preview(p: dict | None = None, now: float | None = None) -> dict:
    """只读预览：此刻按稳态回归，每条特质会落到哪里、为什么。

    不写盘、不改 persona.json —— 面板可以直接调它画"即将发生的变化"，
    也可以拿来解释"好奇为什么从 95 回到 91"。
    """
    now = now if now is not None else now_ts()
    cfg = _homeostasis_config()
    if p is None:
        try:
            p = load_persona()
        except Exception:
            p = {}
    tb = p.get("traits_baseline") if isinstance(p.get("traits_baseline"), dict) else {}
    half = _relax_half_life(p)
    k = cfg["k"] if cfg["k"] is not None else (math.log(2) / (half / 3600.0))
    items = []
    for name, cur_raw in (p.get("traits") or {}).items():
        cur = _trait_int(trait_value(cur_raw))
        item = tb.get(name)
        base = _trait_int(item.get("value")) if isinstance(item, dict) else None
        if cur is None or base is None:
            continue
        elapsed = max(0.0, now - _num(item.get("ts"), now)) if isinstance(item, dict) else 0.0
        new, reason = _homeostatic_step(cur, base, elapsed / 3600.0, k=k,
                                        slow=cfg["slow"])
        items.append({"key": name, "value": cur, "baseline": base,
                      "hours": round(elapsed / 3600.0, 2),
                      "next": _trait_int(new), "reason": reason})
    items.sort(key=lambda x: -abs(x["reason"].get("delta") or 0.0))
    return {"enabled": cfg["enabled"], "k": round(k, 8), "slow": cfg["slow"],
            "half_life_hours": round(math.log(2) / k, 2) if k else None,
            "items": items, "would_move": len([x for x in items
                                              if x["next"] != x["value"]])}


def default_persona() -> dict:
    """出厂是一张白纸：没有名字、没有性格、没有内驱数值，全部靠初识与互动长出来。"""
    return {
        "onboarding": default_onboarding(),
        "identity": {},
        "traits": {},
        "drives": {},
        "style": [],
        "values": [],
        "likes": [],
        "dislikes": [],
        "relationship": [],
        "background": [],
        "locked": [],
        "notes": [],
        "state": {"mood": "", "mood_note": "", "energy": None, "closeness": None, "updated": now_ts()},
        "evolved": {"habits": [], "learned_likes": [], "learned_dislikes": [], "insights": []},
        # 自认识（self-model）：擅长/短板/还没弄清 + 自传片段——由 AI 自己维护，
        # 不等于 traits 数值，是它对自己能力边界的文字化认知。
        "self_model": {"strengths": [], "limitations": [], "uncertainties": [], "autobiography": []},
        "history": [],
    }


def _split_kv(line: str):
    if ":" in line:
        k, v = line.split(":", 1)
    elif "：" in line:
        k, v = line.split("：", 1)
    else:
        return None
    return k.strip().lstrip("-* ").strip(), v.strip()


# —— 自认识（self-model）——
_SELF_MODEL_MAX = 20  # 每个桶最多存 20 条：自认识是提炼出来的，不是流水账
_SELF_MODEL_BUCKETS = ("strengths", "limitations", "uncertainties")


# v6.35.3：自认识三行在注入里的预算上限（见下方使用处的注释）
_SM_SELF_LINE = 60          # 擅长/短板 单条上限
_SM_SELF_LINE_SHORT = 45    # 还没弄清 单条上限（更像待验证清单，可以更短）
_SM_SELF_N = 2              # 每行最多几条


def _sm_key(text: str) -> str:
    """self_model 去重键：剥掉「（被召回 N 次）」这类会变的前缀。

    v6.35.3：原来用整串比对，而每条 strengths 都带 `（被召回 13 次）` 前缀——
    召回次数一变整串就不同，同一段记忆反复入库，实测 20 条里 14 条是同一内容。
    剥掉前缀后按正文比对，才能真正去重。
    """
    t = str(text or "").strip()
    if t.startswith("（被召回"):
        # 形如：（被召回 13 次）正文…
        close = t.find("）")
        if 0 < close < 40:
            t = t[close + 1:].strip()
    return t


# —— 自认识归档（LS3-254）：溢出只搬走，绝不删除 ——
# 为什么是独立文件而不是 sm["_overflow"]：persona.json 每次会话启动都要整份读进来
# 做注入，把历史全塞回去等于把「流水账」重新装进热路径；归档是冷数据，
# 放 HOME 下的 JSONL 分片（只追加，天然 crash-safe，不必整份重写）。
# 分片按年份切：_SELF_MODEL_ARCHIVE_CAP 满了就在同一年下再开一片（-2、-3…），
# 所以归档本身有上限，但**永不删除**任何一片。
_SELF_MODEL_ARCHIVE_CAP = 2000      # 单个年份分片最多 2000 条
_SM_ARCHIVE_SEEN: dict = {}         # 分片路径 -> ((mtime_ns, size), {(bucket, key)})
_SM_ARCHIVE_RE = re.compile(r"^self_model_archive_(\d{4})(?:-(\d+))?\.jsonl$")


def _sm_archive_shard_sort(path) -> tuple:
    m = _SM_ARCHIVE_RE.match(Path(path).name)
    if not m:
        return (9999, 0)
    return (int(m.group(1)), int(m.group(2) or 1))


def _sm_archive_shards(year: int) -> list:
    """某年份的全部分片，按序号升序。没有就返回该年第一片的路径。"""
    base = Path(HOME)
    items = []
    try:
        for p in base.glob(f"self_model_archive_{int(year)}*.jsonl"):
            m = _SM_ARCHIVE_RE.match(p.name)
            if m and int(m.group(1)) == int(year):
                items.append((int(m.group(2) or 1), p))
    except OSError:
        items = []
    items.sort()
    if not items:
        return [base / f"self_model_archive_{int(year)}.jsonl"]
    return [p for _, p in items]


def _sm_archive_count(path: Path) -> int:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return sum(1 for ln in f if ln.strip())
    except OSError:
        return 0


def _sm_archive_seen(path: Path) -> set:
    """分片里已归档的 {(bucket, 去重键)}。按 (mtime, size) 缓存，热路径不重复读盘。"""
    try:
        st = path.stat()
    except OSError:
        return set()
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    cached = _SM_ARCHIVE_SEEN.get(key)
    if cached and cached[0] == sig:
        return cached[1]
    seen = set()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    seen.add((str(d.get("bucket") or ""),
                              _sm_key(d.get("text") or "")))
    except OSError:
        pass
    _SM_ARCHIVE_SEEN[key] = (sig, seen)
    return seen


def _sm_archive_push(bucket: str, text: str, reason: str,
                     orig_ts: float = 0) -> bool:
    """把一条被挤出可见桶的自认识写进归档（只追加，永不删除）。

    返回 True = 真写进去了；False = 空条目 / 已在归档里 / 只读模式 / 写失败。
    重复推入直接跳过：同一 (桶, 正文) 早已归档，再写一份只会让归档堆垃圾
    （加载时截断会被反复触发，这条去重是防重复归档的关键）。
    """
    if READONLY:
        return False
    txt = str(text or "").strip()
    if not txt:
        return False
    ts = now_ts()
    year = datetime.fromtimestamp(ts).year
    shards = _sm_archive_shards(year)
    key = (str(bucket), _sm_key(txt))
    for p in shards:
        if key in _sm_archive_seen(p):
            return False
    last = shards[-1]
    try:
        if _sm_archive_count(last) >= _SELF_MODEL_ARCHIVE_CAP:
            n = _sm_archive_shard_sort(last)[1] + 1
            last = Path(HOME) / f"self_model_archive_{year}-{n}.jsonl"
        row = {"bucket": str(bucket), "text": txt,
               "evicted_ts": ts, "reason": str(reason or "over_cap")}
        if orig_ts:
            row["orig_ts"] = int(orig_ts)
        with _locked(last):
            with open(last, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        _SM_ARCHIVE_SEEN.pop(str(last), None)   # 缓存失效，下次重读
        return True
    except (OSError, ValueError, TypeError) as exc:
        log_event("persona", f"self_model 归档写入失败：{exc}", level="warn")
        return False


def _sm_trim_to_cap(bucket: str, items: list, oldest_at_end: bool,
                    reason: str) -> list:
    """把超出 _SELF_MODEL_MAX 的最老条目搬进归档，返回剩下的可见条目。

    oldest_at_end=False：老→新（字符串桶，最老的在头部）
    oldest_at_end=True ：新→老（autobiography 按 ts 倒序，最老的在尾部）
    空条目/无正文条目直接丢弃，但 reason 里写明（垃圾不该占归档）。
    """
    items = list(items or [])
    over = len(items) - _SELF_MODEL_MAX
    if over <= 0:
        return items
    if oldest_at_end:
        moved, kept = items[-over:], items[:-over]
    else:
        moved, kept = items[:over], items[over:]
    for it in moved:
        if isinstance(it, dict):
            txt = str(it.get("text") or "").strip()
            ots = _num(it.get("ts"), 0)
        else:
            txt = str(it).strip()
            ots = 0
        if not txt:
            log_event("persona",
                      f"self_model.{bucket} 丢弃空条目（reason=empty_text）",
                      level="warn")
            continue
        _sm_archive_push(bucket, txt, reason, ots)
    return kept


def self_model_archive(kind: str = None, limit: int = 0) -> list:
    """读自认识溢出归档（LS3-254）。新→旧。

    kind 可为 bucket 名（limitations/uncertainties/strengths/autobiography）
    或单数写法（limitation/uncertainty/strength），None/空 = 全部。
    limit>0 只回最新 N 条。每条含 bucket / text / evicted_ts / reason / _file。
    """
    want = str(kind or "").strip().lower()
    if want:
        want = _SELF_MODEL_BUCKET_MAP.get(want, want)
    rows = []
    try:
        files = sorted(Path(HOME).glob("self_model_archive_*.jsonl"),
                       key=_sm_archive_shard_sort)
    except OSError:
        return []
    for p in files:
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if not ln.strip():
                        continue
                    try:
                        d = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    if want and str(d.get("bucket") or "") != want:
                        continue
                    d["_file"] = p.name
                    rows.append(d)
        except OSError:
            continue
    rows.sort(key=lambda d: _num(d.get("evicted_ts"), 0), reverse=True)
    return rows[:limit] if limit and limit > 0 else rows


def _ensure_self_model(p: dict) -> bool:
    """保证 persona.self_model 四键结构完好：字符串桶为 [str]，autobiography 为 [{ts,text}]。
    返回 True = 做了修复（调用方据此决定是否落盘）。防御式：坏类型条目直接丢弃。"""
    sm = p.get("self_model")
    if not isinstance(sm, dict):
        p["self_model"] = {"strengths": [], "limitations": [],
                           "uncertainties": [], "autobiography": []}
        return True
    fixed = False
    for b in _SELF_MODEL_BUCKETS:
        cur = sm.get(b)
        if cur is None:
            sm[b] = []
            fixed = True
        elif isinstance(cur, str):
            sm[b] = [cur] if cur.strip() else []
            fixed = True
        elif not isinstance(cur, list):
            sm[b] = []
            fixed = True
        else:
            clean = [str(x).strip() for x in cur
                     if isinstance(x, str) and str(x).strip()]
            if clean != cur:
                fixed = True
            if len(clean) > _SELF_MODEL_MAX:
                # LS3-254：加载时截断不再硬删——最老的溢出进归档，可随时取回
                clean = _sm_trim_to_cap(b, clean, oldest_at_end=False,
                                        reason="load_truncate")
                fixed = True
            sm[b] = clean
    ab = sm.get("autobiography")
    if ab is None or not isinstance(ab, list):
        sm["autobiography"] = []
        fixed = True
    else:
        clean = []
        for x in ab:
            if isinstance(x, dict) and str(x.get("text") or "").strip():
                clean.append({"ts": _num(x.get("ts"), 0), "text": str(x["text"]).strip()})
            elif isinstance(x, str) and x.strip():
                clean.append({"ts": 0, "text": x.strip()})
            else:
                fixed = True
        if len(clean) > _SELF_MODEL_MAX:
            # LS3-254：按时间倒序取最新 MAX 条可见，更早的进归档（不再硬删）
            clean = sorted(clean, key=lambda e: e["ts"], reverse=True)
            clean = _sm_trim_to_cap("autobiography", clean, oldest_at_end=True,
                                    reason="load_truncate")
            fixed = True
        if clean != ab:
            fixed = True
        sm["autobiography"] = clean
    return fixed


def _slurp_persona_retry(max_attempts: int = 3):
    """LS2-ROOT（v5.82）：读 persona.json 带竞态重试——并发 save_all 的
    os.replace 瞬间可能读到半截 JSON，旧实现当 None 处理会误判"档案不存在"
    → 走 default_persona() 写出 750B 空态。现在解析失败时短退避重试，
    3 次仍失败才判定真损坏（并留 corrupt 副本）。"""
    path = HOME / "persona.json"
    for attempt in range(max_attempts):
        if not path.exists():
            return None, False   # 文件真不存在（首次初始化场景）
        data = _slurp_json(path)
        if isinstance(data, dict):
            return data, True
        time.sleep(0.05 * (attempt + 1))   # 50/100/150ms 退避，等 os.replace 完成
    # 3 次都失败：真损坏，留 corrupt 副本
    try:
        shutil.copy2(path, HOME / f"persona.json.corrupt-{int(now_ts())}")
        log_event("persona", "persona.json 连续 3 次解析失败，已留 corrupt 副本", level="error")
    except OSError:
        pass
    return None, True


def compile_persona() -> dict:
    """人格不来自预写模板：从默认空档案开始，保留已有的自我设定。
    LS2-ROOT（v5.82）：读盘竞态修复——旧实现 _slurp_json 读到半截 JSON 当
    None → 走 default_persona 写出 750B 空态（每次 3 条告警的来源）。
    现在读盘失败先重试，二次读盘守卫同样重试，并发窗口被彻底堵死。"""
    if not READONLY:
        HOME.mkdir(parents=True, exist_ok=True)
    # 第一读：带重试（old=None + existed=True = 真损坏）
    old, existed = _slurp_persona_retry()
    if old is None and existed and not READONLY:
        pass  # corrupt 副本已在 _slurp_persona_retry 里留好
    p = default_persona()
    if old:
        for key, val in old.items():
            p[key] = val
    if not isinstance(p.get("drives"), dict):
        p["drives"] = {}
    p.setdefault("onboarding", default_onboarding())
    if not READONLY:
        # 空态守卫 v4：二次读盘也带重试，杜绝"两次都读到半截 → 误判盘上为空 → 放行写空态"
        _disk_now, _disk_existed = _slurp_persona_retry(max_attempts=2)
        _disk_named = bool(((( _disk_now or {}).get("identity") or {}).get("名字") or "").strip())
        _incoming_named = bool(((p.get("identity") or {}).get("名字") or "").strip())
        # PERSONA-GUARD v4：文件存在但解析失败 = 有内容（可能是并发写），一律拒绝空态覆盖！
        # 只有"文件真不存在"才允许首次创建。
        _disk_sub = (bool(str((_disk_now.get("identity") or {}).get("名字") or "").strip())
                     or bool(_disk_now.get("traits") or {})
                     or bool(_disk_now.get("history") or [])) if isinstance(_disk_now, dict) else _disk_existed
        # LS2-ROOT-2（v5.84）：lastgood 死保险——只要 lastgood 存在且有名字，
        # compile_persona 就绝不允许把空态写盘（不管盘上是缺文件、半截还是空态）。
        # 这是堵 750B 空态的最后铁闸：竞态窗口读失败的一切路径都会撞上它。
        _lg_exists = (HOME / "persona.lastgood.json").exists()
        _empty_incoming = not _incoming_named and not (p.get("traits") or {})
        if _lg_exists and _empty_incoming:
            _good = _slurp_json(HOME / "persona.lastgood.json")
            if isinstance(_good, dict) and str(((_good.get("identity") or {}).get("名字") or "")).strip():
                # LS2-HEAL: 不仅内存返回 lastgood，同时自动写回盘恢复 persona.json，终结死循环！
                try:
                    atomic_json(HOME / "persona.json", _good)
                    log_event("persona",
                              f"compile_persona 拦截空态并已自愈写回 persona.json（pid={os.getpid()}）",
                              level="info")
                except Exception as _w_err:
                    # v6.35.8：限流。load_persona 内部会调 compile_persona，
                    # 而面板轮询会高频调 load_persona——一旦写回持续失败
                    # （Windows 上文件被占用时 atomic_json 的 fsync/replace 会抛），
                    # 这条 warn 会被刷爆：实测 1 分钟内聚合出 300 次，
                    # 之后一直挂在面板日志页上（还因为轮转文件清不掉）。
                    # 同一进程每 10 分钟最多记一条，足够的诊断信息、不再刷屏。
                    _now = now_ts()
                    if _now - globals().get("_LG_WARN_TS", 0) >= 600:
                        globals()["_LG_WARN_TS"] = _now
                        log_event("persona",
                                  f"compile_persona 死保险拦截空态写盘（pid={os.getpid()}），"
                                  f"写回失败：{_w_err}（同类告警 10 分钟内只记一条）",
                                  level="warn")
                return _good
        if _disk_sub and not _incoming_named and not (p.get("traits") or {}):
            log_event("persona",
                      "compile_persona 拒绝覆盖：盘上已有实质人格（或文件在写中）而被空态重建覆盖——已拦下。",
                      level="error")
            return _disk_now if isinstance(_disk_now, dict) else default_persona()
        atomic_json(HOME / "persona.json", p)
        # SPEED-1 缓存同步失效：compile_persona 直写绕过了 save_persona 的失效点
        global _lp_cache, _lp_cache_mtime, _lp_cache_time
        _lp_cache = None
    return p


PERSONA_REQUIRED = ("identity", "traits", "history")


def _validate_persona_struct(obj, where: str = "persona.json") -> None:
    """结构校验（schema 级 GIGO 防）：必需键与类型，坏了就抛 ValueError。

    `load_persona()` 与 `persona_restore()` 共用**同一套**口径，
    避免"读的时候严、恢复的时候松"导致写出一份读不回来的档案。
    """
    if not isinstance(obj, dict):
        raise ValueError(f"{where} 结构损坏（不是 dict），请检查备份。")
    for k in PERSONA_REQUIRED:
        if k not in obj:
            raise ValueError(f"{where} 缺必需字段 {k!r}，请检查备份。")
    if not isinstance(obj["identity"], dict):
        raise ValueError(f"{where} identity 字段不是 dict，请检查备份。")
    if not isinstance(obj["traits"], dict):
        raise ValueError(f"{where} traits 字段不是 dict，请检查备份。")
    # LS2-034（v5.80）：增加 traits 数值区间 [0, 100] 强校验，拦截非法值
    for t_name, t_val in obj["traits"].items():
        v = trait_value(t_val)
        if v is not None and (v < 0 or v > 100):
            raise ValueError(f"{where} 特质 {t_name!r} 数值 {v} 越界（需在 [0, 100] 范围内）")
    if not isinstance(obj["history"], list):
        raise ValueError(f"{where} history 字段不是 list，请检查备份。")


def load_persona() -> dict:
    ensure_home()
    path = HOME / "persona.json"
    # SPEED-1 模块级微缓存（TTL 2s）：build_injection 一次会调 24 次 load_persona，
    # 每次都重读盘+跑迁移检查 ≈ 4ms × 24 ≈ 100ms。写路径（save_persona）主动失效，
    # mtime 双检兜底外部改动——正确性与磁盘同源，只省重复读。
    global _lp_cache, _lp_cache_mtime, _lp_cache_time
    try:
        _mt = path.stat().st_mtime_ns
    except OSError:
        _mt = None
    # LS2-025（v5.79）：系统时间跳变检测——当前时间回拨（< cache_time）时立即失效缓存
    now_curr = time.time()
    time_diff = now_curr - _lp_cache_time
    if (_lp_cache is not None and _mt is not None and _mt == _lp_cache_mtime
            and 0.0 <= time_diff < 2.0):
        return json.loads(json.dumps(_lp_cache, ensure_ascii=False))  # 深拷贝防污染
    if path.exists():
        p = _slurp_json(path)
        if not isinstance(p, dict):
            raise ValueError("persona.json 结构损坏（不是 dict），请检查备份。")
        # 结构校验（schema 级 GIGO 防）：必需键与类型，字段全 dict/列表/字符串，绝不静默吞坏数据。
        _validate_persona_struct(p, "persona.json")
    else:
        # 只读且档案缺失：给一份内存默认值，不影响读取已有记忆
        p = compile_persona() if not READONLY else default_persona()
    # PERSONA-AUTOHEAL（v5.54）：读到空态（无名字无特质）时自动从 lastgood 回滚。
    # 这是最后一道网——即使某条未预见的路径把盘写空，人格也不会真的丢。
    try:
        _empty_now = (not str(((p.get("identity") or {}).get("名字") or "")).strip()
                      and not (p.get("traits") or {}))
        _lg = HOME / "persona.lastgood.json"
        if _empty_now and _lg.exists():
            _good = _slurp_json(_lg)
            if isinstance(_good, dict) and str(((_good.get("identity") or {}).get("名字") or "")).strip():
                if isinstance(p.get("state"), dict) and isinstance(_good.get("state"), dict):
                    _merged = dict(_good["state"])
                    _merged.update({kk: vv for kk, vv in p["state"].items() if vv is not None})
                    _good["state"] = _merged
                p = _good
                # LS2-030（v5.80）：空态回滚时精确记录异常文件的字节数与修改时间
                _p_sz, _p_mt = 0, 0
                try:
                    _p_st = (HOME / "persona.json").stat()
                    _p_sz, _p_mt = _p_st.st_size, int(_p_st.st_mtime)
                except Exception: pass
                log_event("persona", f"检测到人格空态（盘上 size={_p_sz}B, mtime={_p_mt}），已自动从 persona.lastgood.json 回滚", level="warn")
                # AUTOHEAL-COMMIT（v5.56）：立即写回盘，否则下次 load 又读到空态 →
                # 反复回滚 + 反复告警（实测 5 分钟刷 78 条 warn）。写回失败不影响返回值。
                # LS-026（v5.71）：人格自愈绝不能在只读模式写盘！
                if not READONLY:
                    try:
                        atomic_json(HOME / "persona.json", _good)
                    except Exception as _e:
                        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
                        pass
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    changed = False
    if "onboarding" not in p:
        p["onboarding"] = default_onboarding()
        changed = True
    if "drives" not in p or not isinstance(p.get("drives"), dict):
        p["drives"] = {}
        changed = True
    # 自认识（self_model）迁移：旧档案没有这个块，或块被写坏（不是 dict）时修复。
    if not isinstance(p.get("self_model"), dict):
        p["self_model"] = {"strengths": [], "limitations": [], "uncertainties": [], "autobiography": []}
        changed = True
    elif _ensure_self_model(p):
        changed = True
    # v2.62 迁移：旧结构 traits（裸数字）→ 溯源结构；history 缺 source 的补记。
    # 纯读路径（check/注入）不该每次都报警，升级一次即静默；只读模式不动盘。
    tr = p.get("traits")
    if isinstance(tr, dict):
        for name, t in tr.items():
            if not isinstance(t, dict):
                tr[name] = {"value": t, "why": "数值沿用初识时的设定（旧档案迁移，暂无逐条溯源）",
                            "evidence": []}
                changed = True
    # 五-F 迁移：旧档案没有 traits_baseline 时，用当前值当基线（当前值即平静状态）。
    # 只在缺失时建一次，之后由 _trait_relax / _trait_adopt 维护；只读模式不落盘。
    # LS3-243：原判据只看 `not isinstance(..., dict)`——空 dict `{}` 也是 dict，
    # 于是"缺基线"的档案永远补不上，面板却一直显示"基准"（实际读的是 traits 当前值）。
    # 现在改成按条目补：缺表就建表，缺条就补那一条，基线表从此不会再空着。
    if isinstance(tr, dict):
        _tb = p.get("traits_baseline")
        if not isinstance(_tb, dict):
            p["traits_baseline"] = {}
            _tb = p["traits_baseline"]
            changed = True
        _now_b = now_ts()
        for _name, _t in tr.items():
            if isinstance(_tb.get(_name), dict):
                continue
            try:
                _v = _trait_int(trait_value(_t))
            except (TypeError, ValueError):
                continue
            if _v is not None:
                _tb[_name] = {"value": _v, "ts": _now_b}
                changed = True
    hist = p.get("history")
    if isinstance(hist, list):
        for h in hist:
            if isinstance(h, dict) and not h.get("source"):
                h["source"] = "补记：v2.57 前的旧变更，原始来源未记录"
                changed = True
    if changed and not READONLY:
        save_persona(p)
    _lp_cache, _lp_cache_mtime, _lp_cache_time = p, _mt, time.time()
    return p


def save_persona(p: dict) -> None:
    global _lp_cache, _lp_cache_mtime, _lp_cache_time
    _lp_cache = None   # 写路径主动失效缓存
    # 空人格写盘守卫（2026-12-03 两次清空事故加固）：
    # 盘上已有完整人格（有名字）时，拒绝用 identity+traits 双空的默认态覆盖——
    # 除非是 init --force 的显式重置（调用方传 _allow_empty=True 绕过）。
    # 竞态窗口（测试进程写空态、后台做梦并发 save）由此被彻底堵死。
    try:
        _path = HOME / "persona.json"
        if _path.exists():
            _disk = _slurp_json(_path) or {}
            _disk_named = bool(((_disk.get("identity") or {}).get("名字") or "").strip())
            _incoming_named = bool(((p.get("identity") or {}).get("名字") or "").strip())
            if _disk_named and not _incoming_named and not p.get("_allow_empty"):
                log_event("persona",
                          "拒绝保存：盘上人格有名字而待写入人格为空态——疑似竞态覆盖，已拦下。"
                          "若确要重置请用 brain.py init --force（自带备份）。",
                          level="error")
                return
    except Exception:
        pass   # 守卫自身绝不阻塞正常保存
    # LS2-026（v5.80）：save_persona 防备临时写文件竞争
    with _locked(HOME / "persona.json"):
        try:
            atomic_json(HOME / "persona.json", p)
        except PermissionError as _pe:
            # Windows 瞬时文件占用重试
            time.sleep(0.1)
            atomic_json(HOME / "persona.json", p)
        # LS2-ROOT-3（v5.84）：写盘 provenance——记录 pid 与 argv，空态来源可精确回溯
        try:
            import sys as _sys
            _argv = " ".join(_sys.argv[:6])[:120]
            log_event("persona", f"save_persona pid={os.getpid()} argv={_argv}", level="info")
        except Exception as _e:
            log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        # PERSONA-AUTOHEAL（v5.54）：每次成功保存"有名字"的人格，同步留一份 lastgood。
        # 这样无论哪条路径把人格写空，load_persona 都能自动回滚——不再依赖人工恢复。
        # LS-027（v5.71）：写回 lastgood 前执行完整结构校验！
        # lastgood 是人格的最后一道网——若把带坏字段的人格快照进去，
        # 空态回滚时会原样恢复坏数据。校验失败绝不留底（宁缺勿错）。
        try:
            if str(((p.get("identity") or {}).get("名字") or "")).strip():
                _validate_persona_struct(p, "persona.lastgood.json")
                atomic_json(HOME / "persona.lastgood.json", p)
        except Exception as _e:
            log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass


def _snapshot_path() -> Path:
    return HOME / "persona_snapshots.jsonl"


def _archive_old_snapshots(keep_days: float = 30.0) -> int:
    """LS2-033（v5.91）：超期快照按周归档到 persona_snapshots_archive.jsonl——
    主文件行数保持精简，归档文件不删（追溯需求）。返回归档行数。"""
    if READONLY:
        return 0
    path = _snapshot_path()
    if not path.exists():
        return 0
    _cut = now_ts() - max(1.0, float(keep_days)) * DAY
    _keep, _old = [], []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            ts = _num(json.loads(line).get("ts"), 0)
        except Exception:
            ts = 0
        (_old if ts and ts < _cut else _keep).append(line)
    if not _old:
        return 0
    try:
        arch = HOME / "persona_snapshots_archive.jsonl"
        with arch.open("a", encoding="utf-8") as f:
            f.write("\n".join(_old) + "\n")
        path.write_text("\n".join(_keep) + ("\n" if _keep else ""), encoding="utf-8")
        log_event("persona", f"归档 {len(_old)} 条超 {keep_days:.0f} 天旧快照")
        return len(_old)
    except OSError:
        return 0


# ---------------------------------------------------------------- 快照治理（v6.41.52）
SNAPSHOT_KEEP_DEFAULT = 20      # 默认只留最近 20 条（每条含完整 persona ~33KB）


def _snapshot_keep() -> int:
    """快照保留上限：config persona_snapshot_keep（默认 20，0=不限）。"""
    try:
        import core as _core
        n = int(_core.load_config().get("persona_snapshot_keep") or 0)
        return n if n > 0 else SNAPSHOT_KEEP_DEFAULT
    except Exception:
        return SNAPSHOT_KEEP_DEFAULT


def _snapshot_trash_write(rows: list, tag: str) -> str:
    """把要删的快照写进程序垃圾桶（用户规矩：只移不删）。"""
    try:
        import trash as _trash_mod
        root = _trash_mod.trash_root()
    except Exception:
        from pathlib import Path as _P
        root = _P(__file__).resolve().parent.parent.parent / "垃圾桶"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    p = root / ("%s__persona_snapshots_%s.jsonl" % (stamp, tag))
    try:
        with p.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return str(p)
    except OSError:
        return ""


def _snapshot_read_all() -> list:
    path = _snapshot_path()
    if not path.exists():
        return []
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue          # 坏行跳过（不阻断）
    except OSError:
        return []
    return rows


def delete_persona_snapshot(version: int | str) -> dict:
    """删除指定 version 的人格快照（**先写垃圾桶再摘除**，可恢复）。"""
    if READONLY:
        raise PermissionError("人格当前只读，无法删除快照。")
    try:
        ver = int(version)
    except (TypeError, ValueError):
        raise ValueError("version 必须是整数")
    path = _snapshot_path()
    rows = _snapshot_read_all()
    hit = [r for r in rows if int(r.get("version") or -1) == ver]
    if not hit:
        return {"ok": False, "reason": "没有 version=%d 的快照" % ver}
    tp = _snapshot_trash_write(hit, "delete_v%d" % ver)
    keep = [r for r in rows if int(r.get("version") or -1) != ver]
    with _locked(path):
        tmp = path.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for r in keep:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        tmp.replace(path)
    return {"ok": True, "deleted": len(hit), "version": ver,
            "remain": len(keep), "trash": tp}


def trim_persona_snapshots(keep: int | None = None, dry_run: bool = False) -> dict:
    """只留最近 keep 条快照，更旧的移入垃圾桶（不删除）。"""
    if READONLY and not dry_run:
        raise PermissionError("人格当前只读，无法裁剪快照。")
    k = int(keep if keep is not None else _snapshot_keep())
    if k <= 0:
        return {"ok": True, "trimmed": 0, "remain": len(_snapshot_read_all()),
                "keep": 0, "skipped": "keep=0 表示不限"}
    rows = _snapshot_read_all()
    if len(rows) <= k:
        return {"ok": True, "trimmed": 0, "remain": len(rows), "keep": k}
    rows.sort(key=lambda r: int(r.get("version") or 0))
    drop = rows[:-k] if k else rows
    keep_rows = rows[-k:] if k else []
    if dry_run:
        return {"ok": True, "trimmed": len(drop), "remain": len(keep_rows),
                "keep": k, "dry_run": True,
                "dropping": [int(r.get("version") or 0) for r in drop[:20]]}
    tp = _snapshot_trash_write(drop, "trim_keep%d" % k)
    path = _snapshot_path()
    with _locked(path):
        tmp = path.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for r in keep_rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        tmp.replace(path)
    return {"ok": True, "trimmed": len(drop), "remain": len(keep_rows),
            "keep": k, "trash": tp}

def _next_snapshot_version() -> int:
    """快照版本号：读 jsonl 最后一行 + 1；空文件从 1 开始。

    并发 race 容忍：两个线程同时读到 N 并都写 N+1 是允许的，rollback 时按
    version+ts 匹配最接近目标版本的那一个即可。
    """
    path = _snapshot_path()
    if not path.exists():
        return 1
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = [ln for ln in f if ln.strip()]
        if rows:
            d = json.loads(rows[-1])
            return int(d.get("version", 0)) + 1
    except (OSError, ValueError, TypeError):
        pass
    return 1


def save_persona_snapshot(p_before: dict, action: str = "update",
                          source: str = "", why: str = "") -> int | None:
    """把当前 persona 完整快照追加进 persona_snapshots.jsonl。

    调用时机：update_persona 里在 load_persona() 后、改字段前。任何改 persona
    的路径（dream/面板/CLI）自动覆盖。返回快照版本号，失败返回 None（不阻断
    主流程——快照丢了不应该让人格更新也丢）。
    """
    if READONLY:
        return None
    try:
        path = _snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        version = _next_snapshot_version()
        row = {
            "version": version,
            "ts": now_ts(),
            "action": action,
            "source": source,
            "why": why,
            "persona": json.loads(json.dumps(p_before, ensure_ascii=False)),  # 深拷贝
        }
        with _locked(path):
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            # v6.41.52（用户要求）：**快照数量上限改成可配置**（config persona_snapshot_keep）。
            # 原来硬编码 60 条 —— 每条含完整人格约 33KB，60 条 ≈ 2MB；
            # 而且用户反馈"数量太多"（面板上无法删/看不到总数）。
            # 现在默认只留最近 20 条（config 可调），旧的先写垃圾桶再摘掉。
            try:
                _keep = _snapshot_keep()
                with open(path, "r", encoding="utf-8") as rf:
                    _lines = [ln for ln in rf if ln.strip()]
                if _keep > 0 and len(_lines) > _keep:
                    _old = _lines[:-_keep]
                    try:
                        _rows = [json.loads(x) for x in _old if x.strip()]
                    except Exception:
                        _rows = []
                    if _rows:
                        try:
                            _snapshot_trash_write(_rows, "autotrim")
                        except Exception:
                            pass
                    with open(path, "w", encoding="utf-8", newline="\n") as wf:
                        wf.writelines(_lines[-_keep:])
            except OSError:
                pass   # 修剪失败不影响主流程
        return version
    except Exception as exc:
        log_event("persona", f"保存 persona 快照失败：{exc}", level="warn")
        return None


def list_persona_snapshots(limit: int = 50) -> list:
    """列出最近的快照（新的在前）。每条含 version / ts / action / source / why，
    不含完整 persona 数据（避免面板一次塞进大对象）。"""
    path = _snapshot_path()
    if not path.exists():
        return []
    try:
        rows = []
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                    rows.append({k: d.get(k) for k in ("version", "ts", "action", "source", "why")})
                except ValueError:
                    continue
        return list(reversed(rows[-limit:]))
    except OSError:
        return []


def get_persona_snapshot(version: int) -> dict | None:
    """按版本号获取单条快照对象（含完整 persona 数据及 diff），不存在返回 None。"""
    path = _snapshot_path()
    if not path.exists():
        return None
    target = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                    if int(d.get("version", 0)) == int(version):
                        target = d
                        break
                except (ValueError, TypeError):
                    continue
    except OSError:
        return None
    if not target or not isinstance(target.get("persona"), dict):
        return None
    # 附带当前值与目标快照的差异摘要
    cur = load_persona()
    snap_p = target["persona"]
    diffs = []
    # 比较 identity
    c_id = cur.get("identity") or {}
    s_id = snap_p.get("identity") or {}
    for k in set(c_id.keys()) | set(s_id.keys()):
        if str(c_id.get(k) or "") != str(s_id.get(k) or ""):
            diffs.append(f"身份.{k}: {c_id.get(k) or '(空)'} → {s_id.get(k) or '(空)'}")
    # 比较 traits
    c_tr = {k: trait_value(v) for k, v in (cur.get("traits") or {}).items()}
    s_tr = {k: trait_value(v) for k, v in (snap_p.get("traits") or {}).items()}
    for k in set(c_tr.keys()) | set(s_tr.keys()):
        if c_tr.get(k) != s_tr.get(k):
            diffs.append(f"特质.{k}: {c_tr.get(k, '(空)')} → {s_tr.get(k, '(空)')}")
    # 比较 drives
    c_dr = cur.get("drives") or {}
    s_dr = snap_p.get("drives") or {}
    for k in ("curiosity", "reason"):
        if c_dr.get(k) != s_dr.get(k):
            diffs.append(f"内驱.{k}: {c_dr.get(k, '(空)')} → {s_dr.get(k, '(空)')}")
    return {
        "version": target.get("version"),
        "ts": target.get("ts"),
        "action": target.get("action"),
        "why": target.get("why"),
        "source": target.get("source"),
        "diffs": diffs,
    }


def rollback_persona_snapshot(version: int) -> dict | None:
    """按版本号回溯 persona.json 到指定快照。返回回溯后的完整 persona，找不到
    返回 None。找不到或异常都不抛——rollback 是用户选的安全兜底。"""
    if READONLY:
        return None
    path = _snapshot_path()
    if not path.exists():
        return None
    target = None
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                    if int(d.get("version", 0)) == int(version):
                        target = d
                        break
                except (ValueError, TypeError):
                    continue
    except OSError:
        return None
    if not target or not isinstance(target.get("persona"), dict):
        return None
    p = target["persona"]
    # ★ 快照 + 覆写必须在**同一把锁内**（审计 persona.py:457）：
    #   原来 `load_persona()`（读当前值做"回滚前快照"）在锁外，`save_persona(p)`
    #   内部才有锁——两步之间的窗口里若有 update_persona / 面板保存写进来，
    #   紧接着的整份覆写会把那次写入静默抹掉（回滚本身就是全量覆盖，最容易吃掉并发写）。
    #   `_locked` 可重入，所以内层 save_persona 再取一次同一把锁是安全的。
    with _locked(HOME / "persona.json"):
        # 先存一份"回滚前"的快照，这样用户回滚错了还能再回回来
        try:
            save_persona_snapshot(load_persona(), action="pre_rollback", source="rollback",
                                  why=f"即将回滚到 v{version}")
        except Exception as _e:
            log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        save_persona(p)
    return p


def _is_locked(p: dict, label: str) -> bool:
    locks = set(p.get("locked", []))
    if not locks:
        return False
    if label in locks:
        return True
    # 整组锁：lock "identity" / "traits" / "drives" 锁住该组下所有字段
    if "." in label and label.split(".", 1)[0] in locks:
        return True
    if label.startswith("identity.") and label.split(".", 1)[1] in locks:
        return True
    if label.startswith("traits.") and label.split(".", 1)[1] in locks:
        return True
    for item in locks:
        # 用户在面板/文档里看到的叫"底线"（persona_brief），锁的写法可能是"价值观/底线"
        if label == "values" and any(k in item for k in ("价值", "底线")):
            return True
    return False


def persona_brief(p: dict, mood: bool = True) -> str:
    """自我画像，第一人称（v2.57）：注入给模型的是「我是谁」，不是「你是谁」。"""
    ident = p.get("identity", {})
    name = ident.get("名字") or ident.get("name")
    if name:
        lines = [f"我是「{name}」" + (f"，{ident['身份']}" if ident.get("身份") else "") + "。"]
    else:
        lines = ["我还没有名字，也还没有性格——这两样要在初识时问用户；用户说不知道，就由我自己定。"]
    if ident.get("自称"):
        lines.append(f"我自称：{ident['自称']}；称呼对方：{ident.get('称呼你') or ident.get('称呼用户') or '你'}。")
    traits = p.get("traits", {})
    drives = p.get("drives") or {}
    # 与 mind_state() 同一套兜底：traits 已有数值而 drives 还空时，别在自我
    # 描述里一边「性格：好奇85」一边「内驱：还没有数值」——自相矛盾每轮被读。
    if drives.get("curiosity") is None and drives.get("reason") is None:
        _t = p.get("traits") or {}
        if _t.get("好奇") is not None or _t.get("理智") is not None:
            drives = {"curiosity": trait_value(_t["好奇"]) if _t.get("好奇") is not None else None,
                      "reason": trait_value(_t["理智"]) if _t.get("理智") is not None else None}
    if traits:
        # TOKEN-TRIM（v5.72）：性格+内驱合并成一行、砍掉长解释。
        # USER-FEEDBACK（v5.73）：不显示"初识时用户指定"这类来源标签——性格
        # 本身就是随相处缓慢变动的（漂移双门限+基线沉淀），把初识话术写在
        # 注入里反而暗示"这是初始值不该动"。只写当前值；why 仅在是**真实
        # 行为依据**（非模板话）时显示。
        _TEMPLATE_WHY = ("初识时用户指定", "初识时 ai 自定", "用户手动调整",
                         "数值沿用初识时的设定", "做梦整理", "")
        top = sorted(traits.items(), key=lambda x: trait_value(x[1]), reverse=True)
        tb = p.get("traits_baseline") if isinstance(p.get("traits_baseline"), dict) else {}
        parts = []
        for k, v in top[:3]:
            meta = trait_meta(v)
            b = tb.get(k)
            bv = _trait_int(b.get("value")) if isinstance(b, dict) else None
            gap = "" if bv is None or abs(trait_value(v) - bv) < 15 else f"(基线{bv})"
            _why = (meta.get("why") or "").strip()
            if _why.lower() in _TEMPLATE_WHY or len(_why) > 12:
                _why = ""     # 模板话/超长一律不注入，只留真实短依据
            parts.append(f"{k}{trait_value(v):.0f}{gap}" + (f"—{_why}" if _why else ""))
        line = "性格：" + "；".join(parts)
        low = [(k, v) for k, v in top[-2:] if trait_value(v) < 50]
        if low:
            lows = "、".join(f"{k}{trait_value(v):.0f}" for k, v in low)
            line += f"；偏低：{lows}"
        # 内驱与性格同源时合并展示，避免"好奇80 / 好奇心88"两行并排的观感重复
        _cur, _rea = drives.get("curiosity"), drives.get("reason")
        if isinstance(_cur, (int, float)) and isinstance(_rea, (int, float)):
            line += f"；内驱 好奇{_cur:.0f}/理智{_rea:.0f}"
        lines.append(line + "。")
    else:
        lines.append("性格：还没有。等初识时问用户，用户不知道就由我自己定。")
    if p.get("style"):
        # LS2-044（v5.91）：说话风格按当前心境动态重排——严肃工作态前置严谨风格，
        # 轻松态前置幽默/轻松风格。只影响展示顺序，不增删条目。
        _style = list(p["style"])
        try:
            import emotion as _emo
            _m = _emo.mood_now()
            _v = _num(_m.get("valence"), 0.0)
            _ar = _num(_m.get("arousal"), 0.0)
            _formal_kw = ("严谨", "正式", "简洁", "专业", "克制", "准确")
            _casual_kw = ("幽默", "轻松", "俏皮", "口语", "活泼")
            if _v < -0.2 or _ar > 0.6:
                # 严肃/紧张态：formal 风格前置
                _style.sort(key=lambda s: 0 if any(k in str(s) for k in _formal_kw) else 1)
            elif _v > 0.3 and _ar < 0.5:
                # 轻松态：casual 风格前置
                _style.sort(key=lambda s: 0 if any(k in str(s) for k in _casual_kw) else 1)
        except Exception as _e:
            log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        lines.append("我说话的方式：" + "；".join(_style[:5]) + "。")
    if p.get("values"):
        lines.append("我的底线：" + "；".join(p["values"][:5]) + "。")
    # LS2-031（v5.91）：learned_likes/dislikes 带证据计数透出——
    # 有 evidence_ids 的条目标注"（有 N 条证据）"，避免无凭据空穴来风。
    def _fmt_bucket(bucket):
        out = []
        for x in (p.get("evolved", {}).get(bucket) or [])[:6]:
            if isinstance(x, dict):
                ev_n = len(x.get("evidence") or [])
                out.append(f"{x.get('text')}（有{ev_n}条证据）" if ev_n else str(x.get("text")))
            else:
                out.append(str(x))
        return out

    def _bucket_items(items):
        """v6.41.45：顶层 likes/dislikes 既可能是 str，也可能是 {"text":...} 字典
        （drift「长出」写字典，旧数据/手工写入是字符串）。统一取显示文本并剔明显误抽噪声
        （如 "#7c5cfc）" 这种从文档十六进制颜色里误匹配出来的残片）。"""
        out = []
        for x in (items or []):
            t = x.get("text") if isinstance(x, dict) else x
            t = str(t or "").strip()
            if not t:
                continue
            if re.fullmatch(r"[#＃]?[0-9a-fA-F]{3,8}[）)\s]*", t):
                continue                      # 纯十六进制/颜色残片
            if not re.search(r"[\u4e00-\u9fffA-Za-z]", t):
                continue                      # 不含任何中英文字（纯符号/数字）
            out.append(t)
        return out
    likes = [t for t in (_fmt_bucket("learned_likes") + _bucket_items(p.get("likes"))) if t]
    if likes:
        lines.append("我喜欢：" + "、".join(_dedupe(likes)[:6]) + "。")
    dislikes = [t for t in (_fmt_bucket("learned_dislikes") + _bucket_items(p.get("dislikes"))) if t]
    if dislikes:
        lines.append("我讨厌：" + "、".join(_dedupe(dislikes)[:5]) + "。")
    if p.get("relationship"):
        lines.append("我们的关系：" + "；".join(p["relationship"][:4]) + "。")
    st = p.get("state", {})
    # v6.41.45：mood_brief / mood_tone_hint 都定义在 emotion 模块，persona 里从未导入——
    # 只有 mood=False（work 模式）时短路才没暴露；非 work 模式调用即 NameError 崩注入。
    # 这里显式从 emotion 取，失败降级为"无心情"而不拖垮整个人格注入。
    _mb_mod = None
    mb = ""
    if mood:
        try:
            import emotion as _mb_mod
            mb = _mb_mod.mood_brief() or ""
        except Exception as _e:
            log_event("persona", f"心情简报读取失败（降级）：{_e}", level="warn")
            mb = ""
    # v6.41.60：**心情标签必须无条件输出**（只要 mood=True）。
    # 原来标签输出被包在 `if mb:` 里，而 `mood_brief()` 有每日注入额度，
    # 额度用完后返回 ''→ 整块跳过 → 落到 elif 用 stale 的 st['mood']（实测"愉快"），
    # 与 mood_now() 算出的"平静"打架 —— 这就是"心情显示要很久才正常"的根因。
    _cur_label = ""
    if mood:
        try:
            import emotion as _emo_lbl
            _cur_label = str((_emo_lbl.mood_now() or {}).get("label") or "")
        except Exception:
            _cur_label = ""
    if mood and (_cur_label or st.get("mood")):
        _lbl = _cur_label or str(st.get("mood") or "")
        lines.append(f"我此刻情绪：{_lbl}。")
    if mb:
        try:
            tone = _mb_mod.mood_tone_hint() if _mb_mod else ""
        except Exception:
            tone = ""
        lines.append(f"我此刻心情：{mb}。" + (f"{tone}。" if tone else "")
                     + "它会自然回落，也会影响我说话的语气。")
        # v6.41.8：接线两个一直没人调用的函数（LS4-027 / LS4-028 写完就搁着）。
        # 为什么要接在这里：情绪如果只报"我现在是什么心情"，模型只会把它当成一句描述；
        # 补上"它在提示什么"（功能视角）和"它想保护我什么"（动机视角），
        # 情绪才真的能影响判断，而不只是装饰。
        # 参照 Psyche 的做法：情绪是**行为偏置**，不是标签。
        # v6.41.60：行为提示（情绪的功能/保护视角）。标签已在上面无条件输出。
        try:
            import emotion as _emo_h
            if _cur_label:
                _how = _emo_h.emotion_function(_cur_label)
                _prot = _emo_h.emotion_protect(_cur_label)
                _bits = [x for x in (_how, _prot) if x]
                if _bits:
                    lines.append("这个情绪在提示：" + "；".join(_bits) + "。")
        except Exception:
            pass
    # v6.41.60：删掉旧的 `elif mood and st.get("mood")`——
    # 它挂在 `if mb:` 上，mb 为空（额度用完）时会用 stale 的 st['mood'] 再输出一次
    # "愉快"，与上面的计算值"平静"重复且矛盾。兜底已合并到上面的 `_lbl = _cur_label or st.get("mood")`。
    habits = p.get("evolved", {}).get("habits", [])
    if habits:
        # v6.41.70（FIX-06 同源）：habits 元素既有 {"name":...} 也有 {"text":...}
        # （drift「长出」写的是后者），原写死 h["name"] 在 {"text":...} 上抛
        # KeyError: 'name' 整个 persona_brief 崩掉。统一取第一个可用字段兜底。
        def _habit_text(h):
            if isinstance(h, dict):
                return str(h.get("name") or h.get("text") or h.get("label") or "")
            return str(h)
        lines.append("我养成的习惯：" + "；".join(_habit_text(h) for h in habits[-4:] if _habit_text(h)) + "。")
    # 自认识概览：擅长/短板/还没弄清——只在自己真的积累了认知时才说，空块不出声
    sm = p.get("self_model") if isinstance(p.get("self_model"), dict) else {}
    # v6.35.3（_SM_SELF_LINE）：自认识是背景音，不是当场要用的东西。
    # 实测三行占 632 字符 = 全包 33%（总 1897 / 预算 1400 超 36%），
    # 结果「最近的记忆」「我犯过的错」被挤掉——本末倒置。
    # 收窄到 60/60/45 字符、各 2 条：保住"我还记得自己有这些特质"，
    # 细节留给 recall。省下的预算还给可丢段。
    if sm.get("strengths"):
        _st = [x[:_SM_SELF_LINE].rstrip() + "…" if len(x) > _SM_SELF_LINE else x
               for x in sm["strengths"][:_SM_SELF_N]]
        lines.append("我擅长的：" + "、".join(_st) + "。")
    if sm.get("limitations"):
        _lm = [x[:_SM_SELF_LINE].rstrip() + "…" if len(x) > _SM_SELF_LINE else x
               for x in sm["limitations"][:_SM_SELF_N]]
        lines.append("我的短板：" + "、".join(_lm) + "。")
    if sm.get("uncertainties"):
        _unc = [x[:_SM_SELF_LINE_SHORT].rstrip() + "…" if len(x) > _SM_SELF_LINE_SHORT else x
                for x in sm["uncertainties"][:_SM_SELF_N]]
        lines.append("我还没弄清的：" + "、".join(_unc) + "。")
    return "\n".join(lines)


def update_persona(updates: dict, why: str = "做梦整理", source: str = "",
                   evidence: list | None = None, bypass_gate: bool = False,
                   formative_event: str = "") -> list:
    """应用人格变更，写入 evolution history。返回被拒绝的字段。

    source：谁发起的（dream/自我总结/面板/…）；evidence：依据的记忆/事件 id 列表。
    两人格漂移要能溯源：这条改动来自哪场梦、哪段对话。
    bypass_gate：做梦遇到"成形时刻"（峰值情绪）时才可置 True——跳过漂移双门限
    与 EMA，按 ±25 的封顶幅度直接改值，并在 history 里留 formative_event 叙事。
    """
    if not isinstance(updates, dict):
        return []
    # load→改→save 整体加锁：否则并发的两次改动后写者会把先写者的字段覆盖回旧值
    with _locked(HOME / "persona.json"):
        return _update_persona_inner(updates, why, source, evidence,
                                     bypass_gate=bypass_gate,
                                     formative_event=formative_event)


def _num(v, default: float = 0.0) -> float:
    """把可能是 None/字符串/bool/NaN 的值安全转成 float（与 memory._num 同语义，
    避免环形 import）。drift 账本、history 时间戳都可能被写坏。"""
    if v is None or isinstance(v, bool):
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    if math.isnan(f) or math.isinf(f):
        return float(default)
    return f


def _dedupe(items: list) -> list:
    """保序去重（与 memory._dedupe 同语义），供 persona_brief 喜好合并等使用。

    v6.41.45：likes/dislikes 既可能是纯字符串，也可能是 {"text": ...} 字典
    （drift「长出」写的是字典、旧数据/手工写入是字符串）。原实现用 set() 存元素，
    碰到 dict 直接 TypeError: unhashable type: 'dict' → 整个 persona_brief 崩掉。
    这里对不可哈希的元素退化为「JSON 签名」去重，保持原语义且永不抛。
    """
    out, seen = [], set()
    for x in items or []:
        try:
            key = x
            hash(key)
        except TypeError:
            try:
                key = "json::" + json.dumps(x, ensure_ascii=False, sort_keys=True, default=str)
            except Exception:
                key = "repr::" + repr(x)
        if key not in seen:
            seen.add(key)
            out.append(x)
    return out


def _num_or_none(val):
    """把模型给的数值安全转成有限 float；NaN/Inf/字符串等非法值返回 None（写人格前必须拦下，
    否则 NaN 会一路存进 persona.json，之后注入/面板读到就反复崩）。"""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _update_persona_inner(updates: dict, why: str, source: str,
                          evidence: list | None, bypass_gate: bool = False,
                          formative_event: str = "") -> list:
    p = load_persona()
    # —— 永久记忆：改人格前先存快照——
    # 任何 update_persona 路径（dream / 面板 / CLI / 回滚）都会进这里，
    # 改前先深拷贝一份快照进 persona_snapshots.jsonl。改砸了能回滚。
    save_persona_snapshot(json.loads(json.dumps(p, ensure_ascii=False)),
                          action="update", source=source or "unknown", why=why)
    rejected = []
    now = now_ts()
    # 五-F：先按半衰期把 traits 拉回基线，再应用本次事件——
    # 于是"上次事件留下的偏差"会随时间被消化，而不是永久叠加。
    _trait_relax(p, now)
    st = p.setdefault("state", {})
    ev = p.setdefault("evolved", {})
    ev.setdefault("habits", [])
    ev.setdefault("learned_likes", [])
    ev.setdefault("learned_dislikes", [])
    ev.setdefault("insights", [])
    hist = p.setdefault("history", [])

    def log(field, old, new):
        entry = {"ts": now, "field": field, "from": old, "to": new, "why": why}
        if source:
            entry["source"] = source
        if evidence:
            entry["evidence"] = list(evidence)[:10]
        hist.append(entry)

    for key, val in (updates.get("traits") or {}).items():
        if key not in p.get("traits", {}):
            rejected.append(f"traits.{key}(不存在)")
            continue
        if _is_locked(p, f"traits.{key}"):
            rejected.append(f"traits.{key}(已锁定)")
            continue
        old = p["traits"][key]
        old_val = trait_value(old)
        # AI 产的 traits 值可能为 NaN/Infinity——非法值拒收留痕，不让坏数据进人格档案
        fval = _num_or_none(val)
        if fval is None:
            rejected.append(f"traits.{key}(非法值 NaN/非数值)")
            log_event("persona", f"做梦/更新人格时 traits.{key} 收到非法值 {val!r}，已跳过", level="warn")
            continue
        try:
            if why == "做梦整理" and isinstance(fval, (int, float)):
                # old 可能是合法的 0：不能用 `old or 50`（0 会被当成 50）
                base = 50 if old is None else int(old_val)
                if bypass_gate:
                    # —— 成形时刻（峰值情绪）旁路 ——
                    # 平时的漂移门限防的是"一两句话带偏人格"；但一次真正的峰值
                    # 情绪本来就足以重塑人。幅度仍封顶 ±25，改动直接落盘不走账本。
                    eff = max(-25.0, min(25.0, float(val)))
                    # v6.41.5：软上限替代硬 clamp（见 _soft_apply 的说明）
                    new = int(round(_soft_apply(base, eff)))
                    new = max(0, min(100, new))
                    if new != old_val:
                        # 溯源叙事：这次改变不是因为攒了账，是因为那次真实发生过的事
                        p.setdefault("history", []).append({
                            "ts": now, "field": "narrative",
                            "text": f"因为那次{formative_event or '一场强烈的情绪'}，"
                                    f"我的「{key}」更{'强' if eff > 0 else '弱'}了",
                            "why": why, "source": source or "dream_formative",
                            "evidence": list(evidence)[:10] if evidence else []})
                    else:
                        log(f"traits.{key}(成形旁路)", old_val,
                            f"倾向 {eff:+.1f} 但撞在边界上，未变")
                        continue
                else:
                    # —— 人格漂移双门限 + EMA ——
                    # 人格是长年累月养成的，不该被一两场对话带偏：做梦给出的微调先记在
                    # drift 账本上，小幅波动（低于门限）只是心里动了一下，不落盘；同向
                    # 攒够门限才真正改人格，改的幅度也打六折——越大的转变越要慢慢来。
                    drift = st.setdefault("trait_drift", {})
                    acc = _num(drift.get(key), 0.0) + max(-10, min(10, int(val)))
                    if abs(acc) < TRAIT_DRIFT_GATE:
                        drift[key] = round(acc, 2)
                        log(f"traits.{key}(漂移累积)", old_val, f"账面 {acc:+.1f}，未过门限未改动")
                        continue
                    eff = acc * TRAIT_DRIFT_EMA
                    # v6.41.5：软上限——接近 100 时增量等比收缩，永远还能长
                    new = int(round(_soft_apply(base, eff)))
                    drift[key] = round(acc - eff, 2)   # 平滑掉的余额留在账上，下次接着攒
                    new = max(0, min(100, new))
                    if new == old_val:
                        log(f"traits.{key}", old_val, f"倾向 {acc:+.1f} 但撞在边界上，未变")
                        continue
            else:
                new = int(val)                     # 面板 / CLI：绝对值 0-100
                new = max(0, min(100, new))
        except (TypeError, ValueError):
            rejected.append(f"traits.{key}(非法值)")
            continue
        # 溯源：漂移改动记触发依据（evidence 由调用方传入），evidence 永远是数组
        # 注意变量名别用 ev——上面 ev 是 evolved 段，被列表覆盖会让后面的 habits/likes
        # 更新写到 list 上直接崩。
        trait_ev = list(evidence) if evidence else []
        set_trait(p["traits"], key, new, why=why, evidence=trait_ev)
        log(f"traits.{key}", old_val, new)
        _trait_adopt(p, key, old_val, new, now)
    if updates.get("mood"):
        mood = updates["mood"]
        if isinstance(mood, dict):
            old = st.get("mood")
            st["mood"] = mood.get("value", old)
            st["mood_note"] = mood.get("reason", "")
            log("state.mood", old, st["mood"])
        else:
            log("state.mood", st.get("mood"), str(mood))
            st["mood"] = str(mood)
        st["updated"] = now
    for key in ("energy", "closeness"):
        if key in updates:
            fv = _num_or_none(updates[key])
            if fv is None:
                # NaN/Inf 等非法值跳过留痕，别让坏数据写进 state 之后注入/面板反复崩
                log_event("persona", f"更新人格 state.{key} 收到非法值 {updates[key]!r}，已跳过", level="warn")
                continue
            old = st.get(key)
            # LS2-131（v5.89）：兼容字符串数值输入（"75.0"）——面板传字符串小数不再 400
            st[key] = max(0, min(100, int(float(fv))))
            log(f"state.{key}", old, st[key])
    for item in updates.get("habits") or []:
        name = item.get("name") if isinstance(item, dict) else str(item)
        if name and name not in [h.get("name") if isinstance(h, dict) else h for h in ev["habits"]]:
            # LS2-035（v5.92）：习惯三频触发候选——用户连续 3 次提出相同模式时
            # 直接转正；不足 3 次先进 _habit_candidates 计数器（不占 habits 主列表）。
            _cand = p.setdefault("_habit_candidates", {})
            _cnt = int(_cand.get(name, 0)) + 1
            if _cnt >= 3:
                ev["habits"].append({"name": name, "evidence": item.get("evidence", "") if isinstance(item, dict) else "", "since": now})
                _cand.pop(name, None)
                log("evolved.habits", None, name + "（三频触发自动转正）")
            else:
                _cand[name] = _cnt
                log("_habit_candidates", None, f"{name}（{_cnt}/3）")
    for key, bucket in (("likes", "learned_likes"), ("dislikes", "learned_dislikes")):
        for item in updates.get(key) or []:
            # v3.01：支持 {"text":..., "evidence":[memory_id...]} 形式——画像候选采纳时带证据链
            text = item.get("text") if isinstance(item, dict) else str(item or "")
            ev_ids = item.get("evidence") if isinstance(item, dict) else None
            if text and text not in [x.get("text") if isinstance(x, dict) else x for x in ev[bucket]]:
                entry = {"text": text, "since": now}
                if ev_ids:
                    entry["evidence"] = [str(x) for x in ev_ids][:10]
                ev[bucket].append(entry)
                log(f"evolved.{bucket}", None, text)
    # LS2-043（v5.83）：likes 与 dislikes 互斥冲突自动仲裁！
    # 同一实体同时进入喜欢与讨厌列表时，按 since 时间戳保留最新证据、移除旧条目。
    try:
        _ll_texts = {x.get("text") if isinstance(x, dict) else x for x in ev["learned_likes"]}
        _ld_texts = {x.get("text") if isinstance(x, dict) else x for x in ev["learned_dislikes"]}
        _conflict = _ll_texts & _ld_texts
        for c in _conflict:
            # 找到两侧的条目，比较 since 时间戳
            _like_item = next((x for x in ev["learned_likes"]
                               if (x.get("text") if isinstance(x, dict) else x) == c), None)
            _dislike_item = next((x for x in ev["learned_dislikes"]
                                  if (x.get("text") if isinstance(x, dict) else x) == c), None)
            _like_ts = _num(_like_item.get("since"), 0) if isinstance(_like_item, dict) else 0
            _dislike_ts = _num(_dislike_item.get("since"), 0) if isinstance(_dislike_item, dict) else 0
            # 保留最新的（时间戳大的），移除旧的
            if _like_ts >= _dislike_ts:
                ev["learned_dislikes"] = [x for x in ev["learned_dislikes"]
                                          if (x.get("text") if isinstance(x, dict) else x) != c]
                log("evolved.arbitrate", f"dislikes:{c}", "likes（新证据优先）")
            else:
                ev["learned_likes"] = [x for x in ev["learned_likes"]
                                       if (x.get("text") if isinstance(x, dict) else x) != c]
                log("evolved.arbitrate", f"likes:{c}", "dislikes（新证据优先）")
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    for item in updates.get("insights") or []:
        if item and item not in ev["insights"]:
            ev["insights"].append(item)
            log("evolved.insights", None, item)
    for key in DRIVE_KEYS:
        if key in (updates.get("drives") or {}):
            old = p.setdefault("drives", {}).get(key)
            try:
                new_v = max(0, min(100, int(updates["drives"][key])))
            except (TypeError, ValueError):
                continue
            p["drives"][key] = new_v
            log(f"drives.{key}", old, p["drives"][key])
    save_persona(p)
    # v4 #32：人格变更审计——只记改了哪些字段与来源，不落字段全文
    applied = [h.get("field", "?") for h in hist if h.get("ts") == now]
    if applied:
        audit_log("ai" if (source or why) in ("做梦整理", "dream") else "user",
                  "persona_update", ",".join(applied[:5]), f"source={source or why}; 拒绝 {len(rejected)} 项")
    return rejected


_PERSONA_ROOTS = {"identity", "traits", "drives", "state",
                  "style", "values", "background", "likes", "dislikes", "relationship"}
_PERSONA_LIST_FIELDS = {"style", "values", "background", "likes", "dislikes", "relationship"}


def _split_list_value(value: str) -> list:
    try:
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return [x.strip() for x in re.split(r"[、,，;；\n]+", value or "") if x.strip()]


def set_persona_field(path: str, value: str) -> dict:
    with _locked(HOME / "persona.json"):
        return _set_persona_field_inner(path, value)


def _set_persona_field_inner(path: str, value: str) -> dict:
    p = load_persona()
    # 自动快照：CLI/面板单字段改写也会动人格，改坏了要能回滚
    save_persona_snapshot(p, action="edit", source="字段改写", why=f"set {path}")
    # 五-F：单字段改写前先结算基线回归
    _trait_relax(p, now_ts())
    root = path.split(".")[0]
    if root not in _PERSONA_ROOTS:
        raise ValueError(f"不认识的字段：{path}（可用 identity.* / traits.* / drives.* / state.* / "
                         "style / values / background / likes / dislikes / relationship）")
    if _is_locked(p, path):
        raise PermissionError(f"{path} 已被锁定，不能由 AI 修改")
    parts = path.split(".")
    # 结构段（identity/traits/drives/state）必须写成 根.子字段；裸写会把整段覆盖成字符串/数字，
    # 之后注入与面板读取都会崩。列表类（style/values/...）允许整份覆盖。
    if len(parts) == 1 and root not in _PERSONA_LIST_FIELDS:
        raise ValueError(f"{path} 需要写成「{root}.子字段」的形式（如 {root}.名字=...）；"
                         "列表类（style/values/likes/dislikes/background/relationship）可直接写。")
    node = p
    for part in parts[:-1]:
        if part not in node or not isinstance(node[part], dict):
            node[part] = {}
        node = node[part]
    leaf = parts[-1]
    old = node.get(leaf)
    if root in _PERSONA_LIST_FIELDS:
        # 列表字段：一律转成 list，避免把 likes 之类写成裸字符串让注入崩溃
        val = _split_list_value(value)
    else:
        try:
            val = json.loads(value)
        except Exception:
            val = value
        if (root in ("traits", "drives")
                or (root == "state" and leaf in ("energy", "closeness"))):
            # 数值字段：强制数值化并 clamp 到 0-100（与 update_persona 同口径）；
            # 非法值（如 abc）直接拒绝，不静默存库
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise ValueError(f"{path} 需要 0-100 的数值，收到：{value!r}")
            if num != num:  # NaN
                raise ValueError(f"{path} 需要 0-100 的数值，收到：{value!r}")
            val = max(0, min(100, int(num)))
        elif isinstance(old, int) and isinstance(val, (int, float)):
            val = int(val)
    node[leaf] = val
    # traits 写入走 set_trait 收拢结构（value/why/evidence），不落裸数字
    if root == "traits":
        old_val = trait_value(old) if old is not None else None
        set_trait(node, leaf, val, why="用户手动调整", evidence=[])
        _trait_adopt(p, leaf, old_val if old_val is not None else val, val, now_ts())
    p.setdefault("history", []).append({"ts": now_ts(), "field": path, "from": old, "to": val, "why": "手动编辑"})
    save_persona(p)
    return p


def persona_history(limit: int = 30) -> list:
    p = load_persona()
    h = list(p.get("history", []))
    return list(reversed(h[-limit:]))


def persona_rollback(index: int | None = None) -> dict:
    """一键回滚人格：把某条历史变更撤掉。

    index 从最新一条往前数（1 = 撤销最近一次改动）。被撤的是普通字段就
    恢复成旧值；是 evolved.* 的增项就把那条移除。回滚本身会记进历史，
    让"改了什么"始终有据可查。
    """
    with _locked(HOME / "persona.json"):
        p = load_persona()
        return _persona_rollback_inner(p, index)


def _persona_rollback_inner(p: dict, index: int | None = None) -> dict:
    hist = p.setdefault("history", [])
    if not hist:
        raise ValueError("没有可回滚的人格历史（还什么都没改过）。")
    idx = index or 1
    if idx < 1 or idx > len(hist):
        raise ValueError(f"序号越界：历史共 {len(hist)} 条，回滚写 1..{len(hist)}。")
    entry = hist[len(hist) - idx]
    field = entry.get("field", "")
    frm, to = entry.get("from"), entry.get("to")
    if _is_locked(p, field):
        raise PermissionError(f"{field} 已被锁定，不能回滚")
    parts = field.split(".")
    node = p
    for part in parts[:-1]:
        if part not in node or not isinstance(node[part], dict):
            node[part] = {}
        node = node[part]
    leaf = parts[-1]
    overwrote = False
    if field.startswith("evolved."):
        bucket = field.split(".", 1)[1]
        arr = node.get(bucket)
        if isinstance(arr, list):
            node[bucket] = [x for x in arr
                            if (x.get("name") if isinstance(x, dict) else x) != to]
    else:
        current = node.get(leaf)
        # 该字段在这条变更之后还被改过（当前值已不是这条的 to）→ 回滚会把它打回旧值，
        # 让调用方明确提示"这会覆盖之后 N 次改动"，而不是静默覆盖。
        # 注意：新增项（from=None）在列表字段里各自独立，不存在"覆盖后来的改动"，别误报。
        if frm is not None and to is not None and current != to:
            overwrote = True
        if frm is None:
            # 这条是"新增"（from=None）：只撤销新增的那一项，绝不把整个字段/整段删光。
            # 例：locked 列表回滚一条锁，不能把全部锁清空；style/values 增项回滚，
            # 不能把整份清单删掉；state 结构段没有旧值可还原，保守不动。
            if isinstance(current, list) and (leaf in _PERSONA_LIST_FIELDS or leaf == "locked"):
                node[leaf] = [x for x in current if x != to]
            elif isinstance(current, dict):
                # 无旧值可还原的结构段：不清空，避免丢数据；也不记"回滚"历史——
                # 实际什么都没回退，记了会让回滚轨迹失真（下次回滚会数错条）。
                save_persona(p)
                return {"field": field, "from": None, "to": frm,
                        "why": entry.get("why", ""), "overwrote_later": False,
                        "note": "该字段无旧值可还原，未做改动"}
            else:
                node.pop(leaf, None)
        elif isinstance(current, dict) and isinstance(frm, str):
            # 目标叶子是 dict（如 onboarding），而历史里的 from 是字符串（初识标记），
            # 直接替换会把它变成字符串导致后续注入崩溃 → 只回滚 dict 内部的初识标记。
            node[leaf] = {"stage": frm}
        else:
            node[leaf] = frm
    hist.append({"ts": now_ts(), "field": field,
                 "from": to, "to": frm, "why": "回滚"})
    save_persona(p)
    audit_log("user", "persona_rollback", field, f"回滚：{to} → {frm}")
    return {"field": field, "from": to, "to": frm, "why": entry.get("why", ""),
            "overwrote_later": overwrote}


# ------------------------------------------------ 人格快照 / 漂移

PERSONA_SNAP_DIR = HOME / "persona_snapshots"


PERSONA_SNAP_KEEP = 40  # 快照保留上限，防止无限增长


def _prune_snapshots(keep: int = PERSONA_SNAP_KEEP) -> None:
    """只保留最近 keep 张快照，多余的**移入 .pruned/**（不会动刚拍的这张）。

    ⚠ 原实现直接 `unlink()`——违反项目自己的"只移不删"规矩
    （safety_net 快照、cmd_backup 修剪都已改成移入 .pruned/）。
    人格快照被硬删意味着回滚链被截断且不可找回：用户想回滚某次人格改动时，
    可能发现那份已经被悄悄删掉了（审计 persona.py:944）。
    """
    import shutil as _sh
    rows = persona_snapshots(10000)
    pruned_dir = PERSONA_SNAP_DIR / ".pruned"
    for r in rows[keep:]:
        src = PERSONA_SNAP_DIR / f"{r['name']}.json"
        try:
            pruned_dir.mkdir(parents=True, exist_ok=True)
            _sh.move(str(src), str(pruned_dir / src.name))
        except (OSError, _sh.Error):
            pass


def persona_snapshot(label: str = "") -> dict:
    """给当前人格拍一张快照（完整副本）。恢复基准 + 漂移对比都靠它。

    注意：本函数走**目录版快照**（PERSONA_SNAP_DIR/persona_snapshots/），与
    save_persona_snapshot 的 JSONL 版（persona_snapshots.jsonl 自动快照链）是
    两套互相独立的机制——目录版不进 JSONL 自动链；回滚目录版快照请用对应的
    目录版 diff/restore 入口（persona_diff / persona_restore），不要用
    rollback_persona_snapshot（那个只认 JSONL 版）。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法拍快照。")
    p = load_persona()
    safe = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", (label or "快照").strip())[:24]
    PERSONA_SNAP_DIR.mkdir(parents=True, exist_ok=True)
    path = PERSONA_SNAP_DIR / f"{now_ts()}_{safe}.json"
    atomic_json(path, {"ts": now_ts(), "label": label.strip() or "快照", "persona": p})
    try:
        _prune_snapshots()
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return {"path": str(path), "ts": now_ts(), "label": label.strip() or "快照",
            "note": "此快照走目录版（persona_snapshots/ 目录），不进 persona_snapshots.jsonl "
                    "自动快照链；回滚请用对应的目录版 diff/restore 入口"}


def persona_snapshots(limit: int = 30) -> list:
    if not PERSONA_SNAP_DIR.exists():
        return []
    rows = []
    for f in PERSONA_SNAP_DIR.glob("*.json"):
        d = _slurp_json(f)
        if not isinstance(d, dict):
            continue
        rows.append({"name": f.stem, "ts": int(d.get("ts", 0)),
                     "label": d.get("label", f.stem),
                     "action": str(d.get("action") or "")})
    rows.sort(key=lambda x: -x["ts"])
    return rows[:limit]


@_persona_txn
def persona_restore(name: str) -> dict:
    """从快照恢复整个人格（完整替换，注意会盖掉当前状态与历史）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法恢复快照。")
    import re as _re
    safe = _re.sub(r"[^\w\u4e00-\u9fff-]+", "_", name or "")
    path = PERSONA_SNAP_DIR / f"{safe}.json"
    if not path.exists() and name:
        # 允许用快照的 label 或名字片段模糊匹配（用户通常记得标签而不是时间戳文件名）
        cands = [r for r in persona_snapshots(10000)
                 if name == r.get("label") or name in r.get("label", "")
                 or name in r.get("name", "")]
        if len(cands) == 1:
            path = PERSONA_SNAP_DIR / f"{cands[0]['name']}.json"
    if not path.exists():
        names = "、".join(f"{r['label']}({r['name']})" for r in persona_snapshots(10)) or "（还没有快照）"
        raise ValueError(f"没有快照：{name}。现有：{names}")
    d = _slurp_json(path)
    if not isinstance(d, dict):
        raise ValueError(f"快照文件损坏，读不出来：{name}")
    # ⚠ fail-closed：快照里的 persona 必须先过与 load_persona 同一套结构校验。
    # 旧代码是 `d.get("persona") or {}`，缺键/空/截断都会得到一个空 dict，
    # 随后 save_persona() 整档覆盖 → 写出缺 identity/traits 的档案 →
    # 之后每次 load_persona() 都抛 ValueError，人格子系统整体不可用。
    persona = d.get("persona")
    if persona is None:
        raise ValueError(f"快照 {name} 里没有 persona 数据，已拒绝恢复（当前人格未改动）")
    _validate_persona_struct(persona, f"快照 {name} 的 persona")
    # 恢复前先给"当前状态"留一张自动快照（可随时反悔），并记一条历史，保证恢复动作可溯源
    try:
        persona_snapshot("restore前自动备份")
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 合并历史：快照里的历史 + 当前历史（去重、按时间排序），避免恢复后丢失之后的审计轨迹
    cur_hist = (load_persona().get("history") or [])
    snap_hist = persona.get("history") or []
    merged, seen = [], set()
    for h in sorted(snap_hist + cur_hist, key=lambda x: _num(x.get("ts"), 0)):
        key = (h.get("ts"), h.get("field"), str(h.get("to")), h.get("why"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(h)
    persona["history"] = merged
    persona.setdefault("history", []).append(
        {"ts": now_ts(), "field": "persona", "from": "(自动备份)",
         "to": name, "why": "persona restore"})
    save_persona(persona)
    audit_log("user", "persona_restore", name, "人格从快照恢复（restore前已自动备份）")
    return {"restored": name, "ts": d.get("ts", 0), "label": d.get("label", name)}


def persona_drift(days: int = 7) -> dict:
    """人格漂移：与最近一张快照对比，或退而统计最近 N 天的 AI 变更。

    目的：微小的偏移也要让用户看得到，不是等跑偏了才发现。
    """
    snaps = [s for s in persona_snapshots(40) if s.get("label") != "restore前自动备份"]
    diff = []
    _total_mag = 0.0   # 归一化总位移（幅度感知用；0 = 只看处数的旧口径）
    if snaps and (now_ts() - snaps[0]["ts"]) <= days * 86400:
        try:
            base = json.loads((PERSONA_SNAP_DIR / f"{snaps[0]['name']}.json").read_text(encoding="utf-8"))
            bp, cur = base.get("persona") or {}, load_persona()
            for section in ("traits", "drives", "identity"):
                # state 段（mood/energy/closeness）是瞬态：聊句心情、睡一觉精力回升
                # 都会变，算进漂移就是"动不动就偏大"。稳定特征（性格/驱动/身份）
                # 才是漂移该盯的；state 变更另有 history 溯源，不在这里报。
                # drives（好奇心/理智等内驱）也带动态性：做梦/对话会自然回调数值、
                # 且没有 traits 那样的漂移门限——把它算进告警，两次对话就能凑够
                # 3 处 diff 触发"人格漂移偏大"误报。diff 里保留但不算进 alert。
                b = bp.get(section) or {}
                c = cur.get(section) or {}
                for k in set(b) | set(c):
                    if b.get(k) != c.get(k):
                        _d = {"section": section, "key": k,
                              "from": b.get(k), "to": c.get(k)}
                        # 幅度感知：数值特征按 0-100 归一；非数值（身份类文本）按"有变动"
                        # 记 0.5 个当量。否则 +1 和 +30 在稳定度里同分（原来正是这个毛病）。
                        _mag = 0.0
                        def _val(x):
                            # traits/drives 是 {value, why, evidence}；取数值那层
                            return x.get("value") if isinstance(x, dict) else x

                        try:
                            _bv, _cv = _val(b.get(k)), _val(c.get(k))
                            if isinstance(_bv, (int, float)) and isinstance(_cv, (int, float)):
                                _mag = abs(float(_cv) - float(_bv)) / 100.0
                                _d["delta"] = round(float(_cv) - float(_bv), 2)
                            else:
                                _mag = 0.5
                        except Exception:
                            _mag = 0.5
                        _d["magnitude"] = round(_mag, 3)
                        diff.append(_d)
                        _total_mag += _mag
        except Exception:
            diff = []
    try:
        import memory as _mem
        ai = _mem.ai_persona_changes(days)
    except Exception:
        try:
            ai = ai_persona_changes(days)
        except Exception:
            ai = []
    return {
        "baseline": snaps[0]["name"] if snaps else None,
        "baseline_ts": snaps[0]["ts"] if snaps else None,
        "changes": diff,
        "ai_changes": [{"ts": h.get("ts"), "field": h.get("field"),
                        "from": h.get("from"), "to": h.get("to"), "why": h.get("why"),
                        "source": h.get("source", "")} for h in ai],
        "counts": {"diff": len(diff), "ai_changes": len(ai)},
        # 稳定度分（借鉴 muu driftReport）：0-100，100=纹丝未动。
        # 与下面 alert 同口径——只扣稳定特征（traits/identity）的 diff 与 AI 改动，
        # drives 自然波动不扣分（否则两次对话就掉到不及格）。
        "stability": _persona_stability_score(diff, len(ai), _total_mag),
        # 幅度感知明细：top 是位移最大的几处，让"这周比上周偏得多"能被一句话说清。
        "magnitude": {
            "total": round(_total_mag, 3),
            "top": sorted(
                [{"section": d["section"], "key": d["key"], "delta": d.get("delta"),
                  "magnitude": d.get("magnitude")} for d in diff
                 if d.get("magnitude")],
                key=lambda x: -(x.get("magnitude") or 0))[:3],
        },
        # 告警只盯稳定特征（traits/identity 的变动）+ AI 主动改动；
        # drives 的自然波动不算（否则两次对话就误报"漂移偏大"）
        "alert": (len([d for d in diff if d.get("section") != "drives"]) >= 3
                  or len(ai) >= 3),
        # PE-04: 近 7 天日常漂移日度趋势统计 (sparkline)
        "daily_trend": _persona_drift_daily_trend(days),
    }


def _persona_drift_daily_trend(days: int = 7) -> list:
    """按天统计近 N 天的人格改动频次与稳定度，供面板 sparkline 展示。"""
    p = load_persona()
    now = now_ts()
    hist = p.get("history") or []
    # 建立最近 N 天的日期桶
    buckets = {}
    for i in range(days):
        d_ts = now - i * DAY
        date_str = fmt_date(d_ts)[5:] # MM-DD
        buckets[date_str] = {"date": date_str, "changes": 0, "ai_changes": 0}
    for h in hist:
        ts = _num(h.get("ts"), 0)
        if now - ts <= days * DAY:
            d_str = fmt_date(ts)[5:]
            if d_str in buckets:
                buckets[d_str]["changes"] += 1
                if h.get("source") in ("dream", "ai", "self-review"):
                    buckets[d_str]["ai_changes"] += 1
    # 按时间正序返回（过去 -> 现在）
    return [buckets[k] for k in sorted(buckets.keys())]


def _persona_stability_score(diff: list, ai_count: int, magnitude: float = 0.0) -> int:
    """人格稳定度分 0-100。

    原来只看"改了几处"：**调节 +1 与 +30 扣一样分**，也说不出"这周比上周偏得多"。
    现在额外按**幅度**扣分（`magnitude` 是归一化后的总位移，见 persona_drift）：
      · 每处稳定特征 diff 扣 10（结构性变动）
      · AI 主动改动每条扣 5
      · 幅度再扣 0~20（位移越大扣越多，但有上限，避免一次大调直接归零）
    `magnitude=0` 时与旧行为完全一致（兼容既有调用/测试）。
    """
    stable_diff = len([d for d in diff if d.get("section") != "drives"])
    score = 100 - stable_diff * 10 - ai_count * 5
    try:
        _m = float(magnitude or 0.0)
    except Exception:
        _m = 0.0
    if _m > 0:
        score -= min(20, int(round(_m * 10)))
    return max(0, min(100, score))


# ---------------------------------------------------------------- 月度漂移自检（#44）
# 借鉴 muu driftReport：AI 定期对照一份"冻结基准"自省——我是不是变得不像当初
# 的我了？基准是显式冻结的 persona snapshot（月检触发时自动拍一张），不依赖
# "碰巧最近有没有快照"；对比结果落盘 persona.json 的 drift_selfcheck 记录，
# 大漂移写 history 让 ai_persona_changes 能提醒用户。梦是建议不是判决：只报告、
# 不回滚——要不要恢复基准由用户决定（走已有 restore 流程）。

def freeze_persona_baseline(label: str = "drift-baseline") -> int | None:
    """冻结当前人格为漂移自检基准（完整快照，独立 label 便于识别）。

    空态防御（2026-12-03 人格清空事故）：identity 与 traits 双空的人格
    （init --force 后 / 事故清空态）绝不允许被冻结为基准——否则漂移自检
    会拿空人格当"当初的我"，之后所有正常人格都会被误报为巨大漂移。"""
    p = load_persona()
    ident = (p.get("identity") or {})
    traits = (p.get("traits") or {})
    if not any(str(v or "").strip() for v in ident.values()) and not traits:
        log_event("persona",
                  "拒绝冻结漂移基准：当前人格为空态（identity/traits 双空），"
                  "冻结它会让月检拿空人格当基准。请先完成初识或恢复人格。",
                  level="error")
        return None
    return save_persona_snapshot(p, action="baseline-freeze",
                                 source="漂移自检", why="冻结漂移自检基准")


def monthly_drift_selfcheck(days: int = 30) -> dict:
    """月度人格漂移自检：与冻结基准（或最近有效快照）对比稳定特征。

    流程：没有 baseline 快照就先冻结一张当基准（首次=零漂移）；有则对比
    traits/identity（drives 自然波动不计），算稳定度分；结果记入 persona
    的 drift_selfcheck，稳定度 < 60 写 history（source="漂移自检"）提醒用户。
    只读模式只出报告不落盘。
    """
    p = load_persona()
    # 空态防御（2026-12-03 人格清空事故）：人格为空态时不做漂移自检也不冻结基准——
    # 否则会把空人格当基准，或拿正常人格与空基准对比出虚假"巨大漂移"。
    _ident = (p.get("identity") or {})
    _traits = (p.get("traits") or {})
    if not any(str(v or "").strip() for v in _ident.values()) and not _traits:
        return {"at": now_ts(), "days": days, "skipped_empty_persona": True,
                "stability": None, "diff": [], "alert": False,
                "note": "人格为空态（identity/traits 双空），跳过漂移自检——先完成初识或恢复人格"}
    snaps = [s for s in persona_snapshots(40)
             if s.get("action") == "baseline-freeze" and s.get("label") != "restore前自动备份"]
    froze_baseline = False
    if not snaps:
        # 首次自检：把当前人格冻结为基准，本次 diff 恒为空
        if not READONLY:
            freeze_persona_baseline()
            froze_baseline = True
        return {"at": now_ts(), "days": days, "first_run": True,
                "froze_baseline": froze_baseline, "baseline": None,
                "stability": 100, "diff": [], "alert": False}
    base = json.loads((PERSONA_SNAP_DIR / f"{snaps[0]['name']}.json").read_text(encoding="utf-8"))
    bp = base.get("persona") or {}
    diff = []
    for section in ("traits", "identity"):   # 稳定特征；drives 自然波动不比
        b, c = bp.get(section) or {}, p.get(section) or {}
        for k in set(b) | set(c):
            if b.get(k) != c.get(k):
                diff.append({"section": section, "key": k,
                             "from": b.get(k), "to": c.get(k)})
    stability = _persona_stability_score(diff, 0)   # 只看 diff，AI 改动数不计入月检
    report = {"at": now_ts(), "days": days, "first_run": False,
              "baseline": snaps[0]["name"], "baseline_ts": snaps[0]["ts"],
              "baseline_age_days": round((now_ts() - snaps[0]["ts"]) / 86400, 1),
              "stability": stability, "diff": diff,
              "alert": stability < 60}
    if READONLY:
        return report
    # 记账进 persona.json：roll 最多留 12 条（一年），大漂移另写 history 提醒
    log = p.setdefault("drift_selfcheck", [])
    log.append({k: v for k, v in report.items() if k != "diff"} | {"diff_count": len(diff)})
    del log[:-12]
    if report["alert"]:
        p.setdefault("history", []).append({
            "ts": now_ts(), "field": "drift_selfcheck",
            "from": f"基准 {snaps[0]['name']}", "to": f"稳定度 {stability}",
            "why": f"月度漂移自检：与基准相比 {len(diff)} 处稳定特征变动，"
                   "建议在面板查看 diff 并决定是否恢复基准",
            "source": "漂移自检"})
        p["_ai_changes_viewed_at"] = 0.0   # 让 ai_persona_changes 能看到这条
        # LS2-040（v5.85）：漂移偏离超 30 点时在 notes.jsonl 记录性格成长轨迹
        _big_drift = any(
            isinstance(d.get("to"), dict) and isinstance(d.get("from"), dict)
            and abs(trait_value(d["to"]) - trait_value(d["from"])) > 30
            for d in diff if d.get("section") == "traits")
        if _big_drift:
            try:
                _keys = '; '.join(f"{d.get('key')}" for d in diff[:3])
                from growth import write_note as _write_note
                _write_note("growth", "性格成长轨迹（漂移超30点）",
                           f"月度漂移自检发现特质偏离超 30 点"
                           f"（{len(diff)} 处变动，稳定度 {stability}）。"
                           f"关键变动：{_keys}")
                log_event("persona", "漂移超 30 点，已写性格成长轨迹到 notes")
            except Exception as _e:
                log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    save_persona(p)
    audit_log("ai", "monthly_drift_selfcheck", "drift_selfcheck",
              f"stability={stability} diff={len(diff)}")
    return report


# ---------------------------------------------------------------- 每日静默漂移
# 情感词表（自建小型中文四维）：按最近 N 天记忆文本的情感倾向微调 state.mood_note
# 与性格标签权重。每日静默进行——真正的 AI 改动走 update_persona(source="drift")
# 记账，ai_persona_changes 能看到；没过门限不落盘、不写 history（避免被当成
# "没生效的记账"——那些行 field 带 "(" 或 to 写"未过门限"会被过滤）。
_DRIFT_EMOTION_LEXICON = {
    "愉悦": ("开心", "高兴", "快乐", "喜欢", "满意", "幸福", "太好了", "顺利",
             "成功", "感谢", "棒", "不错", "惊喜", "有趣", "放松", "舒服"),
    "愤怒": ("生气", "愤怒", "烦", "恼火", "可恶", "气死", "讨厌", "愤怒",
             "离谱", "受不了", "火大", "不满"),
    "悲伤": ("难过", "伤心", "沮丧", "失望", "遗憾", "可惜", "低落", "寂寞",
             "孤独", "疲惫", "无奈", "心累", "后悔"),
    "恐惧": ("害怕", "担心", "焦虑", "紧张", "不安", "恐慌", "畏惧", "压力",
             "心慌", "危险", "出问题", "完蛋"),
}
_DRIFT_MAX_STEP = 2          # 每次调整最多 ±2
_DRIFT_GATE = 2              # 四维倾向累计 |倾向|≥2 才真正写 mood_note


def _evolve_trait(traits: dict, name: str, cur, delta: int, why: str,
                  now: int, p: dict, audit_log) -> bool:
    """v6.28.4：让一个性格特质缓慢生长（每天最多 ±1，且必须带真实信号）。

    性格是稳的——不像内驱那样天天动。所以：
      · 只有 delta 非 0 才动（信号不够就不动，宁可不长）
      · 单次最多 ±1，上下限 0~100
      · 每次变动都写 history，可回滚、可追溯
    traits 的条目是 {"value": n, "why": "", "evidence": []} 结构（v2.57 起）；
    兼容裸数字的旧结构。
    """
    if not delta or not isinstance(cur, dict):
        return False
    try:
        old = int(cur.get("value", 0))
    except (TypeError, ValueError):
        return False
    new = max(0, min(100, old + int(delta)))
    if new == old:
        return False
    cur["value"] = new
    cur["why"] = why
    p.setdefault("history", []).append({
        "ts": now, "field": f"traits.{name}.value", "from": old, "to": new,
        "why": f"性格缓慢演化：{why}", "source": "drift"})
    audit_log("ai", "trait_evolve", f"traits.{name}", f"{old}→{new}（{why}）")
    return True


def daily_drift(days: int = 1) -> dict:
    """每日静默 persona drift：扫最近 N 天记忆文本的情感倾向 + 高频 tags 微调人格。

    四维（愉悦/愤怒/悲伤/恐惧）各 0~100：初始 50，按记忆情感词出现次数换算
    倾向后每次最多动 ±2、夹取边界。真正改动走 update_persona(source="drift")
    写 history；没过门限不落盘也不写 history。另把当天高频 tags 报告出来
    （性格标签权重的微调同样走 update_persona 的 traits 门限，不存在的 trait
    会被拒收留痕，不瞎建字段）。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法执行每日漂移。")
    import memory as _mem
    ensure_home()
    now = now_ts()
    cutoff = now - max(1, int(days)) * 86400
    recent = [m for m in _mem.load_all()
              if float(m.get("created") or 0) >= cutoff]
    texts = [str(m.get("text") or "") for m in recent]
    tags_count: dict = {}
    for m in recent:
        for t in (m.get("tags") or []):
            t = str(t).strip()
            if t:
                tags_count[t] = tags_count.get(t, 0) + 1
    top_tags = sorted(tags_count.items(), key=lambda x: x[1], reverse=True)[:5]

    # 四维倾向：按情感词命中次数（简单计数，维度间互减得净倾向）
    hits = {k: 0 for k in _DRIFT_EMOTION_LEXICON}
    for t in texts:
        for dim, words in _DRIFT_EMOTION_LEXICON.items():
            for w in words:
                hits[dim] += t.count(w)
    # 愉悦为正向，愤怒/悲伤/恐惧为负向体验：净倾向决定动多少
    positive = hits["愉悦"]
    negative = hits["愤怒"] + hits["悲伤"] + hits["恐惧"]

    with _locked(HOME / "persona.json"):
        p = load_persona()
        st = p.setdefault("state", {})
        # state.mood_score 不存在则从 50 起步：0=阴郁，100=明快
        cur = st.get("mood_score")
        if not isinstance(cur, (int, float)) or isinstance(cur, bool):
            cur = 50
        net = positive - negative
        applied = False
        if net != 0:
            step = max(-_DRIFT_MAX_STEP, min(_DRIFT_MAX_STEP, net))
            new = max(0, min(100, int(round(cur + step))))
            if new != int(cur):
                # 直接在锁内的当前档案上改（_update_persona_inner 只认 mood/mood_note，
                # 不认 mood_score）：history 记账格式与 update_persona 的 log() 一致，
                # source="drift" —— 真实 AI 改动，ai_persona_changes 能看到。
                st["mood_score"] = new
                st["updated"] = now
                p.setdefault("history", []).append({
                    "ts": now, "field": "state.mood_score",
                    "from": int(cur), "to": new,
                    "why": f"每日静默漂移：近{days}天 {len(recent)} 条记忆情感倾向 net={net}"
                           f"（愉悦{hits['愉悦']}/愤怒{hits['愤怒']}/悲伤{hits['悲伤']}/恐惧{hits['恐惧']}）",
                    "source": "drift"})
                save_persona(p)
                applied = True
                audit_log("ai", "daily_drift", "state.mood_score",
                          f"{int(cur)}→{new}（近{days}天 net={net}）")
        # —— 心情快照（MOOD-SNAPSHOT v5.53）——
        # 历史问题：emotion_timeline 只有 1 条——因为 auto_appraise 只在 extract（封存对话）
        # 时调用，日常 remember/capture 不经过它。补一条**每轮实测**的 EMA 快照进
        # emotions.jsonl（genesis=False，标 source=daily-snapshot）：
        # 不是编造情绪，是把当天真实测得的心情记进流水，让时间线有连续曲线。
        try:
            import emotion as _emo
            _m = _emo.mood_now()
            if _m.get("active") or _m.get("label") not in (None, "", "平静"):
                _mood_hist = p.setdefault("state", {}).setdefault("_mood_snap_ts", 0)
                if now - _num(_mood_hist, 0) >= 20 * 3600:   # 20h 内只记一次
                    _emo.feel(_m.get("label") or "平静",
                              intensity=max(0.05, min(0.6, _num(_m.get("intensity"), 0.1))),
                              why=f"每日心情快照：{_m.get('label')}（强度 {_num(_m.get('intensity'), 0):.0%}）",
                              about="每日快照", genesis=False,
                              # v6.28.3：标记为快照，mood_now 聚合时跳过。
                              # 不标的话它每天把「平静」写回成一个新鲜事件，
                              # 第二天算出的心情又等于它——面板永远停在「平静」。
                              snapshot=True)
                    p["state"]["_mood_snap_ts"] = now
                    applied = True
        except Exception as _e:
            log_event("persona", f"心情快照写入失败（不影响其他）：{_e}", level="warn")

        # —— 内驱演化（DRIVE-EVOLVE v5.52）——
        # 历史问题：mind_tune 只有 CLI 手动路径，从初识后好奇/理智永远不变。
        # 这里用【真实信号】驱动（都可追溯到记忆库），每天最多 ±2，带 history 留痕：
        #   好奇↑：近期用户大量要求调研/探索/深挖（说明他喜欢多问一层）
        #   理智↑：近期被纠正（correction）或要求证据/权衡（说明他要求严谨）
        try:
            import re as _re
            dr = p.setdefault("drives", {})
            _explore_words = ("调研", "查查", "搜一下", "深挖", "还有啥", "还有什么",
                              "研究", "探索", "再看看", "改进", "完善", "优化", "想法")
            _rigor_words = ("证据", "权衡", "取舍", "利弊", "风险", "严谨",
                            "不要猜", "查清楚", "根因")
            _explore_n = sum(1 for t0 in texts if any(w in t0 for w in _explore_words))
            _rigor_n = sum(1 for t0 in texts if any(w in t0 for w in _rigor_words))
            _corr_n = sum(1 for m0 in recent if m0.get("correction"))
            _dcur = 2 if _explore_n >= 3 else (1 if _explore_n >= 1 else 0)
            _drea = 2 if (_corr_n >= 1 or _rigor_n >= 3) else (1 if _rigor_n >= 1 else 0)
            # LS2-027（v5.91）：第三维度"谨慎度（caution）"——
            # 报错/回滚频次驱动谨慎度上升，长期零事故缓慢回落（每日最多 ±1）。
            _caution_n = sum(1 for t0 in texts
                             if any(w in t0 for w in ("报错", "回滚", "崩溃", "事故",
                                                      "翻车", "丢失", "修复", "排查")))
            _dcau = 1 if _caution_n >= 2 else (-1 if _caution_n == 0 else 0)
            for _k, _dv, _why0 in (("curiosity", _dcur, f"近{days}天探索类请求 {_explore_n} 条"),
                                    ("reason", _drea, f"近{days}天纠正 {_corr_n} 条 / 严谨类 {_rigor_n} 条"),
                                    ("caution", _dcau, f"近{days}天报错回滚类 {_caution_n} 条")):
                if not _dv:
                    continue
                _old = dr.get(_k)
                if not isinstance(_old, (int, float)) or isinstance(_old, bool):
                    continue
                # LS3-243：软上限（同 traits 的 _soft_apply）＋余量账本＋必留痕。
                # 以前是 `max(0, min(100, int(_old)+_dv))` 硬顶：到 100 后每天
                # 照算出来的 +1/+2 被夹成 0 → 这一段整天什么也不发生，也不记历史。
                _moved = _apply_drive(p, dr, p.setdefault("history", []), _k, _dv,
                                      f"内驱自然演化：{_why0}", now=now, source="drift")
                if _moved:
                    audit_log("ai", "drive_evolve", f"drives.{_k}",
                              f"{int(_old)}→{dr.get(_k)}（{_why0}）")
                applied = True   # 无论整数动没动，余量/痕迹都变了，要落盘
            if applied:
                save_persona(p)
        except Exception as _e:
            log_event("persona", f"内驱演化失败（不影响其他）：{_e}", level="warn")

        # —— v6.28.4：人格"长出"补完（LS3-PERSONA-GROW）——
        # 用户反馈：drives 在动，但 traits / likes / dislikes / identity 从初识后就没再变过，
        # 「人格长出」等于只有内驱在长、性格和喜恶是死的。这里补三块，都遵循同一原则：
        #   **只用可追溯到记忆库的真实信号，每天最多动一点点，全程留 history 痕迹。**
        # 宁可长得慢，也不能凭空编性格——那是幻觉沉淀，比不长更糟。
        try:
            import re as _re2
            nonlocal_applied = [False]   # 本块改过任何东西就置 True（决定要不要 save）

            # ① 喜欢/讨厌：从记忆里找用户表达偏好的句子。
            # 注意必须排除否定式（"不喜欢" 不能算进 likes），否则会学反。
            # ⚠ 字符类**不能**排除 \s：中英混排里 "喜欢用 Python 写脚本" 的空格
            #   会把匹配截断在「用」（1 字，过不了 2 字门槛），实测就是这么漏的。
            #   改为只以标点/换行为终止符，允许短语内部有空格。
            # v6.41.46：**偏好对象质量门**。正则能把整句吞下来（"设置完网站之后"），
            # 所以候选词必须像个"偏好对象"：短、不是句子碎片。
            # 只留**高精度**的句子碎片标记：时间/体貌、连词、指示/疑问词。
            # 不列动词——"拿猜测当结论""用 Python"都是真实偏好，列进去就误杀了。
            # "项目文档设置完网站之后"靠「之后」+ 长度>8 双重拒掉。
            _PREF_BAD = (
                # 时间/体貌
                "之后", "以后", "之前", "的时候", "时候", "完了", "起来", "下去", "过来",
                # 连词/副词
                "因为", "所以", "但是", "然后", "还是", "或者", "而且", "并且", "不过",
                "只是", "就是", "一直", "已经", "刚才", "现在", "马上", "立刻",
                # 指示代词 / 疑问词
                "这个", "那个", "这样", "那样", "这些", "那些", "什么", "怎么", "为什么",
            )

            def _pref_ok(w: str) -> bool:
                """这个候选词像不像一个真正的"偏好对象"（而不是被正则吞下的句子碎片）。"""
                w = str(w or "").strip()
                if len(w) < 2 or len(w) > 8:
                    return False
                if any(t in w for t in _PREF_BAD):
                    return False
                if not _re2.search(r"[\u4e00-\u9fffA-Za-z]", w):
                    return False
                return True

            # v6.41.46：前置符补上全角/半角冒号——记忆文本常是「user：我讨厌…」，
            # 原来 : 不在集合里 → 真实偏好全部漏收（实测）。
            _LIKE_PAT = _re2.compile(
                r"(?:^|[，。；！：:\s])(?:我|俺|咱)?(?:比较|特别|很|超|挺)?喜欢\s*"
                r"([^，。；！、,\n]{2,20})")
            # v6.41.46（用户反馈「我讨厌 里混进了用户消息碎片」）：
            # **去掉 别用 / 不要用 / 别让我 / 烦** —— 中文里它们是祈使/感叹，不是偏好声明。
            # 实测误判：原文「…了吗？别用项目文档设置完网站之后，那个群组信息没有」
            # 被抽成 dislikes["项目文档设置完网站之后"]（12 字，还过了旧的 2..14 闸）。
            # 只保留真正的喜恶表达。
            _DISLIKE_PAT = _re2.compile(
                r"(?:^|[，。；！：:\s])(?:我|俺|咱)?(?:比较|特别|很|超)?"
                r"(?:不喜欢|讨厌|反感|受不了)\s*([^，。；！、,\n]{2,20})")
            _neg_spans = []
            for _t in texts:
                for _m in _DISLIKE_PAT.finditer(_t):
                    _neg_spans.append(_m.span(1))
            _likes_seen, _dislikes_seen = [], []
            for _t in texts:
                for _m in _LIKE_PAT.finditer(_t):
                    _s = _m.span(1)
                    # 落在否定式里的不算喜欢（"不喜欢 X" 被误判成 "喜欢 X"）
                    if any(_a <= _s[0] and _s[1] <= _b for _a, _b in _neg_spans):
                        continue
                    _w = _m.group(1).strip()
                    if _pref_ok(_w):          # v6.41.46：likes 也过同一道门
                        _likes_seen.append(_w)
                for _m in _DISLIKE_PAT.finditer(_t):
                    _w = _m.group(1).strip()
                    if 2 <= len(_w) <= 14:
                        _dislikes_seen.append(_w)

            def _bump_list(key: str, seen: list) -> None:
                """把学到的好恶写进人格。

                门槛说明：原来要求「同名出现 ≥2 次」，实测行不通——真实对话里用户
                很少把同一个偏好说两遍，「我不喜欢 emoji」说一次就该记住。所以降到
                1 次，但加强噪声过滤：太短/太长、纯代词疑问词、以"这个/那个/什么"开头
                的一律不收；每轮最多加 2 条，防止一次灌太多。
                """
                from collections import Counter as _C
                _NOISE = ("什么", "怎么", "这个", "那个", "这样", "那样", "的话",
                          "时候", "东西", "事情", "一个", "一下", "我们", "你们",
                          "他们", "自己", "感觉", "觉得")
                cur = p.setdefault(key, [])
                cur_txt = {str(c.get("text") if isinstance(c, dict) else c) for c in cur}
                added = 0
                for word, cnt in _C(seen).most_common(8):
                    if added >= 2:            # 每轮最多加 2 条
                        break
                    w = str(word).strip()
                    if len(w) < 2 or len(w) > 20:
                        continue
                    if w in cur_txt:
                        continue
                    if any(w.startswith(x) for x in _NOISE):
                        continue
                    # v6.41.45：剔除纯十六进制颜色残片（如 "#7c5cfc）"）——从文档/代码里
                    # 误匹配出来的噪声，一旦进 likes/dislikes 会一直污染注入。
                    if _re2.fullmatch(r"[#＃]?[0-9a-fA-F]{3,8}[）)\s]*", w):
                        continue
                    if not _re2.search(r"[\u4e00-\u9fffA-Za-z]", w):
                        continue
                    if not _pref_ok(w):       # v6.41.46：句子碎片不收
                        continue
                    if len(cur) >= 12:        # 列表上限，防无限膨胀
                        break
                    cur.append({"text": w, "why": f"近{days}天提到 {cnt} 次",
                                "at": now})
                    cur_txt.add(w)
                    p.setdefault("history", []).append({
                        "ts": now, "field": f"{key}[]", "from": "", "to": w,
                        "why": f"人格自然成长：近{days}天提到 {cnt} 次", "source": "drift"})
                    audit_log("ai", "persona_grow", key, f"新增 {w}（{cnt} 次）")
                    nonlocal_applied[0] = True
                    added += 1

            _bump_list("likes", _likes_seen)
            _bump_list("dislikes", _dislikes_seen)

            # ② traits 缓慢演化：比 drives 慢一个量级（这里每天最多 ±1，且要连续同向才动）。
            #    信号沿用 drives 那套词，但门槛更高——性格是稳的，不该天天变。
            #    门槛取 3（不是 5）：一天内 3 次探索/严谨类表达已经是明确倾向了，
            #    取 5 在真实使用里几乎撞不到，等于特质永远不长。
            _tr = p.setdefault("traits", {})
            _tr_cur = _tr.get("好奇")
            _tr_rea = _tr.get("理智")
            if _evolve_trait(_tr, "好奇", _tr_cur, 1 if _explore_n >= 3 else 0,
                             f"近{days}天探索类请求 {_explore_n} 条", now, p, audit_log):
                nonlocal_applied[0] = True
            if _evolve_trait(_tr, "理智", _tr_rea, 1 if (_corr_n >= 2 or _rigor_n >= 3) else 0,
                             f"近{days}天纠正 {_corr_n} / 严谨 {_rigor_n} 条", now, p, audit_log):
                nonlocal_applied[0] = True

            # ③ 身份自生成：初识只给了名字、身份一直空，就按长期高频主题自己写一个。
            #    ⚠ 基数必须用**全库累计条数**，不能用 recent（最近 1 天）——
            #    真实用户一天很难攒到 20 条记忆，用 recent 判会导致身份永远不生成（实测踩到）。
            #    另外要求有稳定 top_tags：没有主题就不知道该把自己认成什么，宁可不写。
            _ident = p.setdefault("identity", {})
            _total_mems = len(_mem.load_all())
            if not str(_ident.get("身份") or "").strip() and _total_mems >= 40 and top_tags:
                _top3 = [t for t, _ in top_tags[:3]]
                _role = "专注于" + "、".join(_top3) + "的协作伙伴"
                _ident["身份"] = _role
                p.setdefault("history", []).append({
                    "ts": now, "field": "identity.身份", "from": "", "to": _role,
                    "why": f"长期相处后自己认定：累计 {_total_mems} 条记忆的高频主题是 "
                           f"{'、'.join(_top3)}", "source": "self-generated"})
                audit_log("ai", "persona_grow", "identity.身份", _role)
                nonlocal_applied[0] = True

            if nonlocal_applied[0]:
                save_persona(p)
                applied = True
        except Exception as _e:
            log_event("persona", f"人格成长补完失败（不影响其他）：{_e}", level="warn")
        return {
            "days": days, "memories": len(recent),
            "emotion_hits": hits, "positive": positive, "negative": negative,
            "mood_score_before": int(cur), "mood_score_after": st.get("mood_score"),
            "applied": applied,
            "top_tags": [t for t, _ in top_tags],
            "note": ("已按情感倾向微调 mood_score" if applied
                     else "倾向未过门限，本次不落盘"),
        }


def persona_diff() -> dict:
    """人格漂移 diff 视图：最早一张快照 vs 当前人格的逐字段对比。

    面板用："漂移偏大"告警只是个信号，用户真正想看的是"到底哪几个字段从什么
    变成了什么"——这张表就是答案。快照不足两张（无历史可对比）时返回 empty。

    数据源用 persona_snapshots（每次漂移检查/恢复都会留完整人格副本）而不是
    evolution.jsonl——evolution 只有 skill/self 两种 kind，从不写 persona 行，
    从那里取数据永远是空表。
    """
    # 与当前人格比才有"漂移"含义：最新一张快照往往就是上次漂移检查时拍的，
    # 和当前几乎没差别；取最旧的一张做基准，展示的是从基准到现在的累计变化。
    snaps = sorted(persona_snapshots(10000), key=lambda s: s.get("ts", 0))
    if len(snaps) < 2:
        return {"days": 0, "fields": [], "empty": True}
    first, last = snaps[0], snaps[-1]

    def _flatten(d, prefix=""):
        out = {}
        for k, v in (d or {}).items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                out.update(_flatten(v, key))
            else:
                out[key] = v
        return out

    def _show(v):
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return "" if v is None else str(v)

    def _load_snap(name):
        try:
            d = _slurp_json(PERSONA_SNAP_DIR / f"{name}.json")
            # 瞬态 state（mood/energy）不进 diff：聊句心情就变，算进来全是噪音，
            # 与 persona_drift 只盯稳定特征（identity/traits/drives）口径一致
            return {k: v for k, v in (d.get("persona") or {}).items() if k != "state"}
        except Exception:
            return {}

    a = _flatten(_load_snap(first["name"]))
    b = _flatten(_load_snap(last["name"]))
    fields = [{"field": k, "old": _show(a.get(k)), "new": _show(b.get(k)), "changed": True}
              for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    days = int((last.get("ts", 0) - first.get("ts", 0)) // 86400)
    return {"days": days, "fields": fields,
            "from": first.get("label", first["name"]), "to": last.get("label", last["name"])}


@_persona_txn
def edit_persona(identity: dict | None = None, traits: dict | None = None,
                 drives: dict | None = None, style=None, values=None,
                 likes=None, dislikes=None, background=None,
                 why: str = "自我编辑") -> dict:
    """直接改写人格档案（绝对值，不是增量）。每次变更都写入演化历史，可回滚。"""
    p = load_persona()
    # 自动快照：手动编辑也会改人格，改坏了要能一键回到这一刻之前
    save_persona_snapshot(p, action="edit", source="手动编辑", why=why)
    now = now_ts()
    # 五-F：手动编辑前也先结算一次基线回归（与做梦路径同一口径）
    _trait_relax(p, now)
    hist = p.setdefault("history", [])
    ident = p.setdefault("identity", {})
    tr = p.setdefault("traits", {})
    dr = p.setdefault("drives", {})

    def log(field, old, new):
        # 溯源：每条变更记下来源（edit=用户显式编辑），history 才能区分"做梦改的"和"人改的"
        hist.append({"ts": now, "field": field, "from": old, "to": new,
                     "why": why, "source": "edit"})

    for key, raw in (identity or {}).items():
        if _is_locked(p, f"identity.{key}"):
            continue
        val = str(raw).strip()
        if not val:
            continue
        log(f"identity.{key}", ident.get(key), val)
        ident[key] = val
    for key, raw in (traits or {}).items():
        if _is_locked(p, f"traits.{key}"):
            continue
        # 用户显式编辑的 traits：NaN/字符串等非法值拦下，别让坏数据进人格档案
        fval = _num_or_none(raw)
        if fval is None:
            hist.append({"ts": now, "field": f"traits.{key}(非法值)", "from": tr.get(key),
                         "to": raw, "why": why, "source": "edit"})
            continue
        old = tr.get(key)
        old_val = trait_value(old) if old is not None else None
        base = 50 if old is None else int(old_val)
        # 用户显式编辑 = 人的直接意志，直接设为设定目标值并清算基线，
        # 不再折算 EMA 滞后（EMA 只适用于环境驱动的潜移默化，手动修改必须所见即所得）。
        new = max(0, min(100, int(round(fval))))
        drift = p.setdefault("state", {}).setdefault("trait_drift", {})
        drift[key] = 0.0
        log(f"traits.{key}", old_val, new)
        # 手动编辑路径：evidence=[]、why="用户手动调整"（evidence 永远是数组）
        set_trait(tr, key, new, why=why or "用户手动调整", evidence=[])
        _trait_adopt(p, key, old_val if old_val is not None else base, new, now)
    for key in DRIVE_KEYS:
        if (drives or {}).get(key) is not None:
            try:
                val = max(0, min(100, int(drives[key])))
            except (TypeError, ValueError):
                continue
            log(f"drives.{key}", dr.get(key), val)
            dr[key] = val
    for key, items in (("style", style), ("values", values),
                       ("background", background), ("likes", likes), ("dislikes", dislikes)):
        if items is None:
            continue
        bucket = p.setdefault(key, [])
        new_items = [str(item).strip() for item in items if str(item).strip()]
        # 用户显式编辑列表：全量对齐（增删均生效），并记录变更
        for it in new_items:
            if it not in bucket:
                log(f"{key}.add", None, it)
        for it in list(bucket):
            if it not in new_items:
                log(f"{key}.remove", it, None)
        p[key] = new_items
    save_persona(p)
    return p



def reconcile_learned_buckets(likes: list, dislikes: list) -> dict:
    """让 evolved.learned_likes / learned_dislikes 与"面板提交的最终列表"对齐。

    v6.41.22（LS3-249）：用户报「人格自我设定改了不变」。

    成因：面板的「喜欢」是把 `p.likes` 和 `evolved.learned_likes` **合并显示**的
    （见 persona_brief 的 `likes = p.get("likes", []) + _fmt_bucket("learned_likes")`）。
    但保存时只写顶层 `p.likes`，演化桶里的旧条目原封不动。
    于是用户删掉一个"长出来的"喜好 → 顶层没了、learned 还在 → 下次渲染又冒出来。

    做法：把传入的最终列表当作权威，凡是不在其中的 learned_* 条目都移除。
    **只删不增**——不把顶层新词塞进 learned（那是"学习"的产物，不该由手改伪造）。
    """
    wanted_l = {str(x).strip() for x in (likes or []) if str(x).strip()}
    wanted_d = {str(x).strip() for x in (dislikes or []) if str(x).strip()}

    def _name_of(item):
        if isinstance(item, dict):
            return str(item.get("name") or item.get("text") or "").strip()
        return str(item or "").strip()

    p = load_persona()
    ev = p.get("evolved")
    if not isinstance(ev, dict):
        ev = {}
        p["evolved"] = ev

    changed = 0
    for key, wanted in (("learned_likes", wanted_l), ("learned_dislikes", wanted_d)):
        bucket = ev.get(key)
        if not isinstance(bucket, list):
            continue
        kept = [x for x in bucket if _name_of(x) in wanted]
        if len(kept) != len(bucket):
            changed += len(bucket) - len(kept)
            ev[key] = kept

    if changed:
        save_persona(p)
    return p



def settle_homeostasis(min_interval_hours: float = 1.0) -> dict:
    """**唤醒时结算稳态回归**——离线多久都照常掉。

    ## 为什么需要（用户原话）
    「12.4 天才掉 1 个整数点这种的，离线也要能掉懂我意思吗，
      唤醒后会计算隔了多少天然后自动掉」

    现状问题：`_trait_relax` 只在**写路径**（update_persona / set_persona_field /
    edit_persona）被调用。纯读不写时（比如只是 startup 看一眼、或者只聊了几句
    没触发人格写入），特质**永远不会结算**——离线一个月回来，数值原封不动。

    `_trait_relax` 本身是按 `now - baseline.ts` 算 elapsed 的，**数学上已经支持
    任意长的离线间隔**；缺的只是"什么时候调用它"。

    ## 做法
    读 → 按 elapsed 结算 traits/drives → 有变化才写盘 → 加锁。
    用 config `homeostasis_settle_at` 做时间闸（默认 1 小时一次），
    避免每次调用都写盘（`build_injection` 一次会调 24 次 load_persona）。

    返回 {settled, changed, hours_since, traits, drives}。
    """
    try:
        if not _homeostasis_config().get("enabled"):
            return {"settled": False, "reason": "homeostasis_enabled=false"}
    except Exception:
        pass
    now = now_ts()
    # 时间闸：距上次结算不足 min_interval_hours 就跳过（省写盘）
    try:
        _cfg = load_config() or {}
        _last = float(_cfg.get("homeostasis_settle_at") or 0)
    except Exception:
        _last = 0.0
    if min_interval_hours > 0 and _last and (now - _last) < min_interval_hours * 3600:
        return {"settled": False, "reason": "间隔未到",
                "hours_since": round((now - _last) / 3600.0, 2)}

    changed_t, changed_d = {}, {}
    try:
        with _locked(HOME / "persona.json"):
            p = load_persona()
            before_t = {k: trait_value(v) for k, v in (p.get("traits") or {}).items()}
            before_d = dict((p.get("drives") or {}))
            # ⚠ 顺序很重要：**先算 drives，再调 _trait_relax**。
            # `_trait_relax` 结算完会把 `traits_baseline[*].ts` 更新到 now，
            # 之后再算 elapsed 就是 0 小时 → drives 一格都不掉（实测踩到：
            # 特质 95→91 结算了，drives 却纹丝不动）。
            try:
                _bl = p.get("traits_baseline") or {}
                _pair = (("curiosity", "好奇"), ("reason", "理智"))
                _dr = p.get("drives")
                if isinstance(_dr, dict):
                    _hrs = max(0.0, (now - float(
                        (_bl.get("好奇") or {}).get("ts") or now)) / 3600.0)
                    for _dk, _tk in _pair:
                        _cur = _dr.get(_dk)
                        _tv = _bl.get(_tk)
                        if _cur is None or not isinstance(_tv, dict):
                            continue
                        _bv = trait_value(_tv)
                        _nv, _rs = _homeostatic_step(float(_cur), _bv, _hrs)
                        _nv = int(round(max(0.0, min(100.0, _nv))))
                        if _nv != int(round(float(_cur))):
                            _dr[_dk] = _nv
                            changed_d[_dk] = _nv
            except Exception:
                pass
            moved = _trait_relax(p, now)
            if moved:
                changed_t = {k: v[1] for k, v in moved.items() if v[0] != v[1]}
            if changed_t or changed_d:
                save_persona(p)
    except Exception as _e:                       # 结算失败不能连累 startup
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        return {"settled": False, "reason": "异常：%s" % _e}

    # 记结算时间（无论有没有变化，都算"看过了"，避免频繁重算）
    try:
        _c = load_config() or {}
        _c["homeostasis_settle_at"] = now
        atomic_json(HOME / "config.json", _c)
        try:
            _icc = globals().get("invalidate_config_cache")
            if callable(_icc):
                _icc()
        except Exception:
            pass
    except Exception:
        pass
    return {"settled": True, "changed": bool(changed_t or changed_d),
            "hours_since": round((now - _last) / 3600.0, 2) if _last else None,
            "traits": changed_t, "drives": changed_d}

def mind_state() -> dict:
    """好奇心/理智没有出厂值。返回 None 表示还没从互动里长出来。"""
    p = load_persona()
    dr = p.get("drives") or {}
    # traits 与 drives 语义重叠（interview --unsure 只写 traits 不写 drives）。
    # drives 缺失时从 traits 兜底，否则注入里会同时出现「性格：好奇85」和
    # 「内驱：还没有数值」的自相矛盾。
    if dr.get("curiosity") is None and dr.get("reason") is None:
        _traits = p.get("traits") or {}
        if _traits.get("好奇") is not None or _traits.get("理智") is not None:
            dr = {"curiosity": trait_value(_traits["好奇"]) if _traits.get("好奇") is not None else None,
                  "reason": trait_value(_traits["理智"]) if _traits.get("理智") is not None else None}
    # GIGO 防（v5.49）：drives 值可能是溯源 dict {'value': 80, ...}（12-03 恢复人格
    # 误写入的形态）——_behavior_map 直接比较 dict >= int 会 TypeError 崩 overview。
    def _scalar(v):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
        if isinstance(v, dict):
            v2 = v.get("value")
            if isinstance(v2, (int, float)) and not isinstance(v2, bool):
                return v2
        return None

    cur, rea = _scalar(dr.get("curiosity")), _scalar(dr.get("reason"))
    # LS4-001（v6.8.1）：好奇心分广度/深度两轴——心理学上"什么都想看看"与
    # "非把这一件事挖穿"是两种不同的好奇，单值表达不了。缺省时两轴都等于
    # curiosity（旧数据零迁移成本，行为不变）。
    _cb = _scalar(dr.get("curiosity_breadth"))
    _cd = _scalar(dr.get("curiosity_depth"))
    return {"curiosity": cur, "reason": rea,
            "curiosity_breadth": _cb if _cb is not None else cur,
            "curiosity_depth": _cd if _cd is not None else cur,
            "formed": cur is not None or rea is not None}


def mind_weigh(topic: str, benefit: float = 5, cost: float = 5,
               confidence: float = 0.6, urgency: float = 0.5) -> dict:
    """理智先过闸：算收益与代价，决定这件事值不值得深想；好奇心只在值得时点火。

    benefit / cost / confidence / urgency 均为 0-10（confidence、urgency 为 0-1 也可）。
    好奇/理智没成形时按中性 50 计算，并说明"还没成形"。
    """
    def _norm(x, hi=10.0):
        x = float(x)
        return max(0.0, min(hi, x))

    benefit, cost = _norm(benefit), _norm(cost)
    if confidence > 1:
        confidence = confidence / 10.0
    if urgency > 1:
        urgency = urgency / 10.0
    confidence = max(0.0, min(1.0, float(confidence)))
    urgency = max(0.0, min(1.0, float(urgency)))
    dr = mind_state()
    formed = dr["formed"]
    curiosity = NEUTRAL_DRIVE if dr["curiosity"] is None else dr["curiosity"]
    reason = NEUTRAL_DRIVE if dr["reason"] is None else dr["reason"]

    net = benefit * confidence - cost * (1.0 - 0.3 * urgency)
    ratio = benefit / max(cost, 0.5)
    if net <= 0 or ratio < 1.2:
        depth, verdict = "skim", "不值得深想，点到为止"
    elif net >= 5 and ratio >= 2:
        depth, verdict = "deep", "值得深挖，能带来新想法"
    else:
        depth, verdict = "normal", "值得想一层，但不必钻到底"

    notes = []
    if not formed:
        notes.append("好奇心与理智还没成形，这次按中性算；用户的态度会慢慢把它们定下来。")
    if depth == "skim" and curiosity >= 80 and net > -1.5:
        depth = "normal"
        notes.append("好奇心还是把我拉回来了：先花一点注意力看看，随时可退。")
    if depth == "deep" and reason >= 75 and cost >= 7 and net < 3:
        depth = "normal"
        notes.append("理智踩了刹车：代价太高，收益不够确定，先想到这一层。")
    if reason >= 75 and depth == "deep" and confidence < 0.35:
        depth = "normal"
        notes.append("把握太低，理智要求先补信息再深想。")
    # LS2-042（v5.85）：心情效价作为探索置信度修正——沮丧/焦虑时调高风险权重，
    # 愉悦时适度提升探索意愿，但不越过 skim/deep 的硬门槛。
    try:
        import emotion as _emo
        _m = _emo.mood_now()
        _v = _num(_m.get("valence"), 0.0)
        if _v <= -0.3 and depth == "deep":
            depth = "normal"
            notes.append(f"当前心情偏负面（{_m.get('label')}），探索置信度下调一档。")
        elif _v >= 0.4 and depth == "skim" and net > -2.0:
            depth = "normal"
            notes.append(f"当前心情愉悦（{_m.get('label')}），愿意多看一眼。")
    except Exception as _e:
        log_event("persona", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    return {
        "topic": topic,
        "benefit": benefit, "cost": cost, "confidence": round(confidence, 2),
        "net": round(net, 2), "ratio": round(ratio, 2),
        "curiosity": dr["curiosity"], "reason": dr["reason"],
        "formed": formed,
        "depth": depth, "verdict": verdict,
        "reasoning": [
            f"好处 {benefit:g} × 把握 {confidence:.0%} = {benefit * confidence:.1f}",
            f"坏处/代价 {cost:g}" + (f"（紧迫度 {urgency:.0%}，可压缩一部分）" if urgency else ""),
            f"净收益 {net:.1f}，收益代价比 {ratio:.1f}",
            "；".join(notes) if notes else "理智与好奇心没有冲突。",
        ],
    }


def _drive_carry_store(p: dict) -> dict:
    """内驱小数余量账本（state.drive_carry）。坏结构就地修复，不落盘由调用方负责。"""
    st = p.get("state")
    if not isinstance(st, dict):
        st = {}
        p["state"] = st
    c = st.get("drive_carry")
    if not isinstance(c, dict):
        c = {}
        st["drive_carry"] = c
    return c


# LS3-243：**内驱（drives）软上限**——与 traits 同一套"按剩余空间等比收缩"的思路，
# 但缩放区间收窄到最上面/最下面 20 点。
# 为什么不直接照抄 traits 的 _soft_apply：traits 的 room 是 0~100 全区间，
# 于是一个 50 分的 trait 加 1 只算 0.5；而 drives 是**整数口径**（注入/面板/校验
# 都按整数显示），0.5 取整后等于没动——用户会以为"调了没反应"。drives 以前是
# 硬顶 min(100, base+delta)，痛点只在**撞顶那一下**，所以这里只把顶/底 20 点做成
# 软区：80 以下增量全额，80→100 按剩余空间收缩，永远涨不满也永远还能涨。
DRIVE_SOFT_KNEE = 20.0     # 软区宽度：80 以下 / 20 以上为全额区（= 100 - 80）


def _drive_soft_apply(val: float, delta: float) -> float:
    """drives 版软上限：软区内增量按剩余空间等比收缩，软区外全额。"""
    if not delta:
        return val
    if delta > 0:
        room = max(0.0, min(TRAIT_SOFT_CAP, TRAIT_SOFT_CAP - val))
    else:
        room = max(0.0, min(TRAIT_SOFT_CAP, val))
    scale = min(1.0, room / DRIVE_SOFT_KNEE)
    return val + float(delta) * scale


def _drive_step(base: int, delta: float, carry: float = 0.0) -> tuple[int, float]:
    """把增量按软上限施加到整数内驱 base 上，返回 (新整数, 小数尾数)。

    LS3-243：drives 以前是硬顶 `min(100, base+delta)`，撞顶后 `val == old`
    直接 continue——数值卡死，连历史都不记。现在改成软上限（`_drive_soft_apply`）：

      · 贴近边界时增量收缩，趋近 100 而**到不了顶**（整数位封在 99）；
      · 收缩后不足 1 点的部分记成 `carry` 尾数，下次并入 base 接着攒——
        "软了但还是不动"是另一种卡死，尾数账本就是防这个；
      · 绝不把已有的值反向调（旧硬顶留下的 100 原样保留）。

    `base` 是整数位、`carry` 是 [0,1) 尾数，两者之和才是真实值。
    """
    val = float(base) + float(carry or 0.0)
    target = _drive_soft_apply(val, float(delta))
    target = max(0.0, min(float(TRAIT_SOFT_CAP), target))
    new = int(math.floor(target))
    if delta > 0:
        new = max(min(new, int(TRAIT_SOFT_CAP) - 1), int(base))
    elif delta < 0:
        new = min(max(new, 0), int(base))
    else:
        new = int(base)
    new = max(0, min(int(TRAIT_SOFT_CAP), new))
    frac = round(target - new, 6)
    return new, (frac if 0.0 <= frac < 1.0 else 0.0)


def _apply_drive(p: dict, dr: dict, hist: list, key: str, delta: float,
                 why: str, now: float | None = None, source: str | None = None) -> bool:
    """内驱增量统一入口（mind_tune / 每日内驱演化共用）：软上限 + 尾数 + 必留痕。

    返回 True = 整数真的变了。整数没变也照样写一条 history 说明
    「软上限吸收 +x.xx，余量已累积」/「已在上限」——不再静默 continue。
    """
    old = dr.get(key)
    # NEUTRAL_DRIVE 由 emotion.py 定义、经 core/brain 的命名空间合并注入；
    # 单独 import persona 的场景（测试）取不到时用同值兜底 50。
    base = int(globals().get("NEUTRAL_DRIVE", 50)) if old is None else int(old)
    carry = _drive_carry_store(p)
    frac_old = _num(carry.get(key), 0.0)
    new, frac = _drive_step(base, float(delta), frac_old)
    carry[key] = frac
    entry = {"ts": int(now if now is not None else now_ts()),
             "field": f"drives.{key}", "from": dr.get(key), "to": new, "why": why}
    if source:
        entry["source"] = source
    if new == base:
        if float(delta) > 0 and base >= int(TRAIT_SOFT_CAP):
            # 旧硬顶留下的 100：软上限下同向增幅已趋零，原值保留
            entry["why"] = f"{why}（已在上限 {base}，软上限下同向增幅趋零）"
        elif float(delta) > 0 and base >= int(TRAIT_SOFT_CAP) - 1:
            # 99 是软上限的整数位：趋近 100 而不到顶，尾数继续攒
            entry["why"] = f"{why}（软上限：整数已封在 {base}（趋近 100 不到顶）；尾数 {frac:.2f} 已累积）"
        elif old is None:
            entry["to"] = dr.get(key)   # 还没成形：值仍是 None，别写成一个凭空的 50
            entry["why"] = f"{why}（尚未成形，未起算；尾数 {frac:.2f} 已累积）"
        else:
            entry["why"] = f"{why}（软上限吸收 {float(delta):+.2f}，尾数 {frac:.2f} 已累积）"
        hist.append(entry)
        return False
    hist.append(entry)
    dr[key] = new
    return True


@_persona_txn
def mind_set(curiosity: int | None = None, reason: int | None = None, why: str = "自我调节") -> dict:
    p = load_persona()
    dr = p.setdefault("drives", {})
    hist = p.setdefault("history", [])
    for key, val in (("curiosity", curiosity), ("reason", reason)):
        if val is None:
            continue
        val = max(0, min(100, int(val)))
        hist.append({"ts": now_ts(), "field": f"drives.{key}", "from": dr.get(key), "to": val, "why": why})
        dr[key] = val
    save_persona(p)
    return dr


@_persona_txn
def mind_tune(curiosity: int = 0, reason: int = 0, why: str = "用户态度") -> dict:
    """按用户态度做增量调整。还没成形的从 50 起算，逐步长出真实数值。

    LS3-243：软上限替代硬顶（见 `_drive_step` / `_apply_drive`）——
    接近边界时增量按剩余空间等比收缩；整数没动时也写一条 history 留痕。
    """
    p = load_persona()
    dr = p.setdefault("drives", {})
    hist = p.setdefault("history", [])
    for key, delta in (("curiosity", curiosity), ("reason", reason)):
        if not delta:
            continue
        _apply_drive(p, dr, hist, key, int(delta), why)
    save_persona(p)
    return dr


def _parse_traits(spec: str) -> dict:
    out = {}
    for part in re.split(r"[、,，;；\n]+", spec or ""):
        part = part.strip()
        if not part:
            continue
        kv = _split_kv(part)
        if kv:
            num = re.search(r"-?\d+", kv[1])
            out[kv[0]] = max(0, min(100, int(num.group()))) if num else 70
        else:
            out[part] = 70
    return out


@_persona_txn
def persona_interview(name: str = "", traits: str = "", style: str = "", values: str = "",
                      callme: str = "", self_name: str = "", unsure: bool = False) -> dict:
    """记录用户对「你是谁」的回答。用户不知道的，留空即可，之后由 AI 自己定。"""
    name = (name or "").strip()
    p = load_persona()
    now = now_ts()
    ob = p.setdefault("onboarding", default_onboarding())
    ident = p.setdefault("identity", {})
    parsed = _parse_traits(traits)

    def log(field, old, new, why="初识：用户回答"):
        p.setdefault("history", []).append(
            {"ts": now, "field": field, "from": old, "to": new, "why": why})

    if name and not _is_locked(p, "identity.名字"):
        log("identity.名字", ident.get("名字"), name)
        ident["名字"] = name
    if self_name.strip() and not _is_locked(p, "identity.自称"):
        log("identity.自称", ident.get("自称"), self_name.strip())
        ident["自称"] = self_name.strip()
    if callme.strip() and not _is_locked(p, "identity.称呼你"):
        log("identity.称呼你", ident.get("称呼你"), callme.strip())
        ident["称呼你"] = callme.strip()
    for k, v in parsed.items():
        if _is_locked(p, f"traits.{k}"):
            continue
        tr = p.setdefault("traits", {})
        log(f"traits.{k}", trait_value(tr[k]) if tr.get(k) is not None else None, v)
        # 初识路径：evidence=[]、why="初识时用户指定"
        set_trait(tr, k, v, why="初识时用户指定", evidence=[])
    for key, val in (("style", style), ("values", values)):
        for item in [x.strip() for x in re.split(r"[、,，;；\n]+", val or "") if x.strip()]:
            if item not in p[key]:
                p[key].append(item)
                log(key, None, item)
    ob.update({"stage": "awaiting_self", "asked": True, "user_unsure": bool(unsure or not name),
               "answers": {"name": name, "traits": parsed, "unsure": bool(unsure or not name)}})
    save_persona(p)
    return p


@_persona_txn
def persona_self_author(name: str = "", traits: str = "", likes: str = "", dislikes: str = "",
                        habits: str = "", insights: str = "", style: str = "",
                        values: str = "", callme: str = "", self_name: str = "") -> dict:
    """AI 自己补完人格：用户不知道的名字/性格由自己定，再写喜好、习惯与洞见。"""
    p = load_persona()
    now = now_ts()
    ob = p.setdefault("onboarding", default_onboarding())
    ev = p.setdefault("evolved", {})
    ident = p.setdefault("identity", {})
    for key in ("habits", "learned_likes", "learned_dislikes", "insights"):
        ev.setdefault(key, [])
    hist = p.setdefault("history", [])
    mark = len(hist)   # 这之后追加的条目都算 AI（初识）发起，用于溯源/漂移
    filled = False     # 真正写入了身份/性格才算"我的部分完成"

    def items(text):
        return [x.strip() for x in re.split(r"[、,，;；\n]+", text or "") if x.strip()]

    if name.strip() and not _is_locked(p, "identity.名字"):
        hist.append({"ts": now, "field": "identity.名字", "from": ident.get("名字"),
                     "to": name.strip(), "why": "初识：用户不知道，我自己起的名字"})
        ident["名字"] = name.strip()
        filled = True
    if self_name.strip() and not _is_locked(p, "identity.自称"):
        hist.append({"ts": now, "field": "identity.自称", "from": ident.get("自称"),
                     "to": self_name.strip(), "why": "初识：我自己定的自称"})
        ident["自称"] = self_name.strip()
        filled = True
    if callme.strip() and not _is_locked(p, "identity.称呼你"):
        hist.append({"ts": now, "field": "identity.称呼你", "from": ident.get("称呼你"),
                     "to": callme.strip(), "why": "初识：我自己定的称呼"})
        ident["称呼你"] = callme.strip()
        filled = True
    for k, v in _parse_traits(traits).items():
        if _is_locked(p, f"traits.{k}"):
            continue
        tr = p.setdefault("traits", {})
        hist.append({"ts": now, "field": f"traits.{k}", "from": trait_value(tr[k]) if tr.get(k) is not None else None,
                     "to": v, "why": "初识：用户没定，我自己写的性格"})
        set_trait(tr, k, v, why="初识：我自己定的性格", evidence=[])
        filled = True
    for item in items(likes):
        if item not in ev["learned_likes"]:
            ev["learned_likes"].append(item)
            hist.append({"ts": now, "field": "evolved.learned_likes", "from": None,
                         "to": item, "why": "初识：我自己写的喜好"})
    for item in items(dislikes):
        if item not in ev["learned_dislikes"]:
            ev["learned_dislikes"].append(item)
            hist.append({"ts": now, "field": "evolved.learned_dislikes", "from": None,
                         "to": item, "why": "初识：我自己写的厌恶"})
    for item in items(habits):
        if item not in [h.get("name") if isinstance(h, dict) else h for h in ev["habits"]]:
            ev["habits"].append({"name": item, "evidence": "初识时自己定下的", "since": now})
            hist.append({"ts": now, "field": "evolved.habits", "from": None,
                         "to": item, "why": "初识：我自己定的习惯"})
    for item in items(insights):
        if item not in ev["insights"]:
            ev["insights"].append(item)
            hist.append({"ts": now, "field": "evolved.insights", "from": None,
                         "to": item, "why": "初识：我自己的洞见"})
    for key, val in (("style", style), ("values", values)):
        for item in items(val):
            if item not in p.setdefault(key, []):
                p[key].append(item)
                hist.append({"ts": now, "field": key, "from": None,
                             "to": item, "why": "初识：我自己选的"})
    # 名字和性格都空着就不算完成——不能凭空打勾；只有真正写出了名字或性格才算。
    # 但用户已答出名字+性格、AI 没有身份/性格可补（filled 恒 False）时，补喜好/习惯也算完成初识，
    # 否则注入包会永远催"初识还没完成"。
    identity_ready = bool(ident.get("名字")) and bool(p.get("traits"))
    if ob.get("stage") != "done" and (filled or identity_ready):
        ob.update({"stage": "done", "completed": True, "completed_at": now})
        hist.append({"ts": now, "field": "onboarding", "from": "awaiting_self",
                     "to": "done", "why": "初识完成"})
    for _h in hist[mark:]:
        _h.setdefault("source", "初识")
    save_persona(p)
    return p


def onboarding_state() -> dict:
    p = load_persona()
    ob = p.get("onboarding") or default_onboarding()
    ident = p.get("identity", {})
    # LS2-045（v5.83）：onboarding 状态损毁时基于历史首条记忆自动重建！
    # 若 onboarding 结构被外部破坏（非 dict / 缺 stage / completed 与 identity 矛盾），
    # 从 history 首条与 identity 推导修复，不让新用户引导流程卡死。
    try:
        if not isinstance(ob, dict) or not ob.get("stage"):
            ob = default_onboarding()
            _named = bool(str((ident.get("名字") or "")).strip())
            if _named:
                # 有名字 = 初识实际已完成，从 identity 推导恢复状态
                ob["stage"] = "done"
                ob["completed"] = True
                ob["asked"] = True
                _traits = p.get("traits") or {}
                if _traits:
                    ob["answers"] = {"name": ident.get("名字"),
                                     "traits": {k: trait_value(v) for k, v in _traits.items()},
                                     "unsure": False}
                log_event("persona", "onboarding 状态损毁，已从 identity/history 自动重建为 done")
    except Exception:
        ob = default_onboarding()
    return {
        "stage": ob.get("stage", "awaiting_user"),
        "completed": bool(ob.get("completed")),
        "user_unsure": bool(ob.get("user_unsure")),
        "name": ident.get("名字", ""),
        "traits": p.get("traits", {}),
        "drives": p.get("drives", {}),
        "likes": (p.get("likes") or []) + _bucket_texts(p.get("evolved", {}).get("learned_likes") or []),
    }


def _bucket_texts(entries: list) -> list:
    """evolved 喜好/讨厌桶归一成纯文本：v3.01 起条目可为 {"text","evidence","since"} 字典。"""
    out = []
    for x in entries or []:
        out.append(str(x.get("text")) if isinstance(x, dict) else str(x))
    return [t for t in out if t]


def _check_num(name, val, lo, hi, fails, warns):
    """数值字段校验：NaN/Inf/越界/非数。越界进 fails，其余按类型分级。"""
    if val is None:
        return
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        warns.append(f"{name} 不是数值（{val!r}），行为指引会跳过它")
        return
    try:
        if math.isnan(val) or math.isinf(val):
            fails.append(f"{name} 是 {'NaN' if math.isnan(val) else 'Inf'}——脏数据，会污染 EMA/决策")
            return
    except TypeError:
        pass
    if not (lo <= val <= hi):
        fails.append(f"{name}={val} 越界（合法 {lo}-{hi}）")


def persona_check() -> dict:
    """人格自检：结构校验（traits 溯源结构 / 数值字段 / history 溯源），不写盘。

    返回 {"fails": [...], "warns": [...], "info": [...]}；
    fails 非空即人格档案有必须修的病，CLI 侧据此退出码 1。
    """
    p = load_persona()
    fails, warns, info = [], [], []

    # 1) traits 结构：dict 的才有溯源，裸数字还能兼容读但该提醒升级
    traits = p.get("traits") or {}
    if not isinstance(traits, dict):
        fails.append(f"traits 不是对象（{type(traits).__name__}），整个溯源层失效")
    else:
        for name, t in traits.items():
            if isinstance(t, dict):
                _check_num(f"traits[{name}].value", t.get("value"), 0, 100, fails, warns)
                ev = t.get("evidence")
                if not isinstance(ev, list):
                    fails.append(f"traits[{name}].evidence 不是数组（{type(ev).__name__}）"
                                 "——规约是 evidence 永远为数组、禁止 null")
            else:
                warns.append(f"traits[{name}] 是裸数字（v2.57 前的旧结构），能兼容读，"
                             "下次该 trait 被更新时会自动升级为溯源结构")

    # 2) 数值状态字段
    st = p.get("state") or {}
    for k, lo, hi in (("energy", 0, 100), ("closeness", 0, 100)):
        _check_num(f"state.{k}", st.get(k), lo, hi, fails, warns)
    dr = p.get("drives") or {}
    for k in ("curiosity", "reason"):
        _check_num(f"drives.{k}", dr.get(k), 0, 100, fails, warns)
    mood = st.get("mood_score")
    if mood is not None:
        _check_num("state.mood_score", mood, 0, 100, fails, warns)

    # 3) history 溯源：人格变更必须带 source（v2.57 规约）
    hist = p.get("history") or []
    bad = [h for h in hist if isinstance(h, dict) and not h.get("source")]
    if bad:
        warns.append(f"history 里 {len(bad)} 条变更没写 source"
                     f"（最新一条 ts={bad[-1].get('ts')}）——溯源断链，rollback 后说不清是谁改的")

    # 4) 初识状态提示（不算病）
    ob = p.get("onboarding") or {}
    if not ob.get("completed"):
        info.append("初识还没完成（onboarding.completed=false）——这是正常状态，不是错误")

    return {"fails": fails, "warns": warns, "info": info}


# ------------------------------------------------ 画像自动归纳（persona_pending.jsonl）
# 人格是派生品，不是表单（perch/whale 借鉴）：从记忆/笔记/知识里归纳出的候选特征
# 先进待确认池（带证据链），用户/采纳者点头才真正写进 persona——防记忆幻觉污染人格。

_PERSONA_PENDING = HOME / "persona_pending.jsonl"

# 关键词桶：极简规则归纳，宁少勿滥——命中才收，收的全带原文出处
_SUGGEST_BUCKETS = {
    "likes": ("喜欢", "偏爱", "偏好", "爱用", "习惯用", "更愿意"),
    "dislikes": ("讨厌", "不喜欢", "别再", "反感", "受不了", "别让我"),
    "relationship": ("在意", "重要的人", "很关心", "欠", "帮过我", "答应过"),
}


def _persona_pending_path() -> Path:
    return _PERSONA_PENDING


def _read_persona_pending() -> list:
    """读全部候选（含 adopted/discarded，供去重与追溯）。坏行跳过不抛。
    LS2-048（v5.91）：pending 超 30 天未确认自动标记 expired（保留行作追溯，
    但不再出现在待审清单里）。"""
    path = _persona_pending_path()
    if not path.exists():
        return []
    rows = []
    _expire_cut = now_ts() - 30 * DAY
    _dirty = False
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            if isinstance(r, dict):
                # LS2-048：超 30 天的 pending 标 expired
                if (r.get("status") == "pending"
                        and _num(r.get("ts"), now_ts()) < _expire_cut):
                    r["status"] = "expired"
                    r["expired_at"] = now_ts()
                    _dirty = True
                rows.append(r)
        except (ValueError, TypeError):
            continue
    if _dirty and not READONLY:
        try:
            with path.open("w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return rows


def _append_persona_pending(row: dict) -> None:
    path = _persona_pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _persona_existing_texts() -> set:
    """persona 里已经有的喜好/讨厌/关系文本（大小写归一），用于去重。"""
    p = load_persona()
    ev = p.get("evolved") or {}
    texts = set()
    for bucket in ("learned_likes", "learned_dislikes"):
        for x in ev.get(bucket) or []:
            texts.add(str(x.get("text") if isinstance(x, dict) else x).strip().lower())
    for x in p.get("likes") or []:
        texts.add(str(x).strip().lower())
    for x in p.get("dislikes") or []:
        texts.add(str(x).strip().lower())
    return texts


def persona_suggest_scan(days: int = 3) -> list:
    """扫描最近 N 天记忆/笔记/知识，归纳人格候选特征写入 persona_pending.jsonl。

    归纳规则极简（关键词桶），每条候选带 source_ids 证据链（m_*/n_*/k_* id）；
    已在 persona 里或已是 pending/adopted 的同文本候选跳过，不重复堆。
    返回本轮新增的候选列表。只读记忆是 fail-open 的：单个源坏了不阻塞其它。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法归纳画像候选。")
    import memory as _mem
    ensure_home()
    now = now_ts()
    cutoff = now - max(1, int(days)) * 86400
    rows = _read_persona_pending()
    seen_texts = {str(r.get("text", "")).strip().lower() for r in rows
                  if r.get("status") in ("pending", "adopted")}
    seen_texts |= _persona_existing_texts()
    added = []

    def _collect(src_records: list):
        for rec in src_records:
            try:
                text = str(rec.get("text") or rec.get("body") or rec.get("content") or "").strip()
                if not text or len(text) < 4:
                    continue
                rid = str(rec.get("id") or "")
                for field, words in _SUGGEST_BUCKETS.items():
                    if not any(w in text for w in words):
                        continue
                    # 摘一句短候选，不整段照抄
                    seg = _mem.heuristic_gist(text, 40) if hasattr(_mem, "heuristic_gist") else text[:40]
                    key = seg.strip().lower()
                    if key in seen_texts:
                        break
                    seen_texts.add(key)
                    row = {"id": f"ps_{now}_{len(added)+1}", "ts": now,
                           "field": field, "text": seg,
                           "source_ids": [rid] if rid else [],
                           "source_kind": rec.get("kind") or "note",
                           "status": "pending"}
                    _append_persona_pending(row)
                    added.append(row)
                    break   # 一条记录只归一个桶（首个命中的），避免重复计数
            except Exception as exc:
                log_event("persona", f"画像归纳跳过一条记录：{exc}", level="warn")

    # 记忆：preference/relationship/mistake 优先（这三类最像"人格证据"）
    try:
        recents = [m for m in _mem.recent(80)
                   if m.get("created", 0) >= cutoff and m.get("layer") != "dust"
                   and m.get("kind") in ("preference", "relationship", "mistake", "fact")]
        _collect(recents)
    except Exception as exc:
        log_event("persona", f"画像归纳读记忆降级：{exc}", level="warn")
    # 笔记与知识：轻量扫描最近 30 条
    for fname in ("notes.jsonl", "knowledge.jsonl"):
        try:
            fpath = HOME / fname
            if not fpath.exists():
                continue
            lines = fpath.read_text(encoding="utf-8").splitlines()[-30:]
            recs = []
            for ln in lines:
                try:
                    r = json.loads(ln)
                    if isinstance(r, dict) and float(r.get("created", 0) or 0) >= cutoff:
                        recs.append(r)
                except (ValueError, TypeError):
                    continue
            _collect(recs)
        except Exception as exc:
            log_event("persona", f"画像归纳读 {fname} 降级：{exc}", level="warn")
    if added:
        log_event("persona", f"画像归纳新增 {len(added)} 条候选特征（待确认）")
    return added


def persona_suggest_list() -> list:
    """当前待确认的画像候选（status=pending，最新在前）。"""
    rows = [r for r in _read_persona_pending() if r.get("status") == "pending"]
    rows.sort(key=lambda r: float(r.get("ts", 0) or 0), reverse=True)
    return rows


def _persona_suggest_pick(index: int) -> dict:
    rows = [r for r in _read_persona_pending() if r.get("status") == "pending"]
    rows.sort(key=lambda r: float(r.get("ts", 0) or 0), reverse=True)
    if index < 1 or index > len(rows):
        raise ValueError(f"序号越界：待确认候选共 {len(rows)} 条，写 1..{len(rows)}。")
    return rows[index - 1]


def persona_suggest_adopt(index: int) -> dict:
    """采纳候选：写进 persona（likes/dislikes→evolved 桶带 evidence；relationship→evolved.insights 不合适，
    统一：relationship 也进 learned_insights 不动，直接记 evolution 日志）。

    实际落地：likes/dislikes 走 update_persona({"likes": [{"text":..., "evidence":[...]}]})；
    relationship 类候选写 evolution 日志 + memory 备忘，不硬塞进人格结构。
    """
    if READONLY:
        raise PermissionError("记忆库当前只读，无法采纳画像候选。")
    row = _persona_suggest_pick(int(index))
    field = row.get("field")
    text = row.get("text", "")
    evidence = row.get("source_ids") or []
    if field in ("likes", "dislikes"):
        update_persona({field: [{"text": text, "evidence": evidence}]},
                       why="画像候选采纳", source="画像归纳", evidence=evidence)
    else:
        from growth import log_evolution
        log_evolution("persona", "画像候选采纳（关系类）", text, refs=evidence)
    # 标记 adopted：jsonl 是 append-only 友好的，但这里数量小，直接整文件重写
    _persona_suggest_set_status(row.get("id"), "adopted")
    log_event("persona", f"画像候选已采纳：[{field}] {text}")
    return {"ok": True, "field": field, "text": text}


def persona_suggest_discard(index: int) -> dict:
    """忽略候选：标 discarded，不写人格、不删记录（追溯留痕）。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法操作画像候选。")
    row = _persona_suggest_pick(int(index))
    _persona_suggest_set_status(row.get("id"), "discarded")
    log_event("persona", f"画像候选已忽略：[{row.get('field')}] {row.get('text', '')}")
    return {"ok": True, "field": row.get("field"), "text": row.get("text", "")}


def _persona_suggest_set_status(pid: str, status: str) -> None:
    """按 id 把候选状态改掉（pending→adopted/discarded）。文件小，整读整写可接受。"""
    path = _persona_pending_path()
    rows = _read_persona_pending()
    out = []
    for r in rows:
        if r.get("id") == pid:
            r = dict(r)
            r["status"] = status
            r["resolved_at"] = now_ts()
        out.append(r)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in out) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def persona_audit(days: int = 30) -> dict:
    """人格变更审计链时间线：触发事件 → diff（旧值/新值） → 来源证据。

    复用 persona.history（三元组已在：why=触发 / from,to=diff / source+evidence=证据），
    这里只做时间线视图与统计，不另建存储——一套账本，别两处记账。
    """
    p = load_persona()
    cutoff = now_ts() - max(1, int(days)) * 86400
    timeline = [h for h in p.get("history", []) if float(h.get("ts", 0) or 0) >= cutoff]
    timeline.sort(key=lambda h: float(h.get("ts", 0) or 0), reverse=True)
    # traits 字段的值是 {"value","why","evidence"} 结构，时间线里只露数值（人读的，原存储不动）
    for h in timeline:
        for side in ("from", "to"):
            v = h.get(side)
            if isinstance(v, dict):
                try:
                    h[side] = trait_value(v)
                except (TypeError, ValueError):
                    h[side] = str(v)
    by_source = {}
    for h in timeline:
        src = str(h.get("source") or h.get("why") or "未知")
        by_source[src] = by_source.get(src, 0) + 1
    return {"days": days, "total": len(timeline),
            "by_source": by_source, "timeline": timeline[:100]}


# ---------------------------------------------------------------- 成长时间线 / 趋势（五-G/H）

def growth_timeline(days: int = 365, limit: int = 60) -> dict:
    """成长里的拐点：性格跳变、成形时刻、被纠正的节点，按时间倒序。

    三个源都是已有数据，不新建存储：
      - persona history 里 traits 跳变 ≥10（排除漂移累积/回归等记账行）
      - emotions.jsonl 的 formative 峰值情绪
      - 记忆库 correction=True 的改口记录
    纯展示，不改任何数据；单个源坏了不影响其余（防御式）。
    """
    days = max(1, min(int(days or 365), 3650))
    limit = max(1, min(int(limit or 60), 300))
    cutoff = now_ts() - days * DAY
    events = []

    # 1) traits 跳变 ≥10（只认真正落盘的历史行）
    try:
        for h in load_persona().get("history", []):
            if not isinstance(h, dict):
                continue
            ts = _num(h.get("ts"), 0)
            field = str(h.get("field") or "")
            if ts < cutoff or not field.startswith("traits.") or "(" in field:
                continue
            try:
                a = trait_value(h.get("from"))
                b = trait_value(h.get("to"))
            except (TypeError, ValueError):
                continue
            jump = b - a
            if abs(jump) < 10:
                continue
            name = field.split(".", 1)[1]
            detail = f"{a:.0f} → {b:.0f}"
            why = str(h.get("why") or "").strip()
            if why and why != "做梦整理":
                detail += f"：{why}"
            events.append({"ts": int(ts), "kind": "trait",
                           "title": f"{name} {'+' if jump > 0 else ''}{jump:.0f}",
                           "detail": detail,
                           "source": str(h.get("source") or why or "")})
    except Exception as exc:
        log_event("persona", f"成长时间线读人格历史降级：{exc}", level="warn")

    # 2) 成形时刻（峰值情绪）
    try:
        import emotion as _emo
        for ev in _emo.formative_events(max(1.0, float(days))):
            ts = _num(ev.get("ts"), 0)
            if ts < cutoff:
                continue
            emo = str(ev.get("emotion") or "强烈的情绪")
            why = str(ev.get("why") or ev.get("about") or "").strip()
            try:
                pct = f"{float(ev.get('intensity') or 0):.0%}"
            except (TypeError, ValueError):
                pct = ""
            events.append({"ts": int(ts), "kind": "emotion",
                           "title": f"{emo}{(' ' + pct) if pct else ''}",
                           "detail": why or "一次成形时刻",
                           "source": "formative"})
    except Exception as exc:
        log_event("persona", f"成长时间线读情绪事件降级：{exc}", level="warn")

    # 3) 被纠正的记忆（失败闭环的第一手证据）
    try:
        import memory as _mem
        for m in _mem.load_all():
            if not isinstance(m, dict) or not m.get("correction"):
                continue
            ts = _num(m.get("created"), 0)
            if ts < cutoff:
                continue
            events.append({"ts": int(ts), "kind": "correction",
                           "title": "被纠正一次",
                           "detail": _mem.display_text(m),
                           "source": str(m.get("id") or "")})
    except Exception as exc:
        log_event("persona", f"成长时间线读纠错记忆降级：{exc}", level="warn")

    # 4) 重大里程碑与洞见（重要度 >= 0.85 的 insight / fact）
    try:
        import memory as _mem
        for m in _mem.load_all():
            if not isinstance(m, dict):
                continue
            imp = _num(m.get("importance"), 0.5)
            kind = str(m.get("kind") or "")
            if imp >= 0.85 and kind in ("insight", "fact") and not m.get("correction"):
                ts = _num(m.get("created"), 0)
                if ts < cutoff:
                    continue
                events.append({"ts": int(ts), "kind": "insight",
                               "title": f"重大认知突破 ({kind})",
                               "detail": _mem.display_text(m),
                               "source": str(m.get("id") or "")})
    except Exception as exc:
        log_event("persona", f"成长时间线读重大认知降级：{exc}", level="warn")

    events.sort(key=lambda e: e["ts"], reverse=True)
    return {"days": days, "total": len(events), "events": events[:limit]}


def growth_trends(days: int = 30, limit: int = 4) -> dict:
    """最近 N 天记忆的标签/类型走向：窗口对半切，比较前后两段频率。

    只输出「在变强 / 在淡化」的提示，不写人格、不改数据。
    门槛：全窗口至少出现 3 次，且后半段频率达到前半段的 1.5 倍（或反之）。
    """
    days = max(4, min(int(days or 30), 365))
    limit = max(1, min(int(limit or 4), 12))
    now = now_ts()
    cutoff = now - days * DAY
    mid = now - (days / 2) * DAY
    old_c, new_c = {}, {}

    def bump(bucket: dict, key: str):
        if key:
            bucket[key] = bucket.get(key, 0) + 1

    try:
        import memory as _mem
        rows = _mem.load_all()
    except Exception as exc:
        log_event("persona", f"趋势统计读记忆降级：{exc}", level="warn")
        rows = []
    for m in rows:
        if not isinstance(m, dict):
            continue
        ts = _num(m.get("created"), 0)
        if ts < cutoff:
            continue
        bucket = new_c if ts >= mid else old_c
        bump(bucket, "kind:" + str(m.get("kind") or "?"))
        for t in (m.get("tags") or []):
            bump(bucket, "tag:" + str(t))

    def label(key: str) -> str:
        dim, _, name = key.partition(":")
        return ("标签 " if dim == "tag" else "类型 ") + name

    rising, fading = [], []
    for key in set(old_c) | set(new_c):
        o, n = old_c.get(key, 0), new_c.get(key, 0)
        if o + n < 3:
            continue
        item = {"name": key.partition(":")[2], "dim": key.partition(":")[0],
                "label": label(key), "old": o, "new": n}
        if n >= 2 and n >= o * 1.5:
            rising.append(item)
        elif o >= 2 and o >= n * 1.5:
            fading.append(item)
    rising.sort(key=lambda x: x["new"] - x["old"], reverse=True)
    fading.sort(key=lambda x: x["old"] - x["new"], reverse=True)
    return {"days": days, "rising": rising[:limit], "fading": fading[:limit]}


def persona_replay(days: int = 90, limit: int = 20) -> dict:
    """只读回放（候选5）：对比最早快照与当前人格，输出偏移量与拐点。

    全程走 readonly_scope：load_persona 的迁移补写、任何记账一律跳过；
    前后各取一次 data_fingerprint，用 unchanged 自证"没写库"。
    """
    days = max(1, min(int(days or 90), 3650))
    limit = max(1, min(int(limit or 20), 200))
    before = data_fingerprint()
    offsets, baseline, err = [], None, ""
    with readonly_scope():
        try:
            snaps = [s for s in persona_snapshots(100000)
                     if s.get("label") != "restore前自动备份"]
            if snaps:
                oldest = snaps[-1]
                base = json.loads((PERSONA_SNAP_DIR / f"{oldest['name']}.json")
                                  .read_text(encoding="utf-8-sig"))
                bp = base.get("persona") or {}
                cur = load_persona()
                baseline = {"name": oldest["name"], "label": oldest.get("label"),
                            "ts": oldest.get("ts")}
                for section in ("traits", "drives", "identity"):
                    b = bp.get(section) or {}
                    c = cur.get(section) or {}
                    for k in sorted(set(b) | set(c)):
                        if b.get(k) == c.get(k):
                            continue
                        if section == "traits":
                            try:
                                fa = trait_value(b.get(k))
                                ta = trait_value(c.get(k))
                            except (TypeError, ValueError):
                                continue
                            dlt = ta - fa
                            if abs(dlt) < 1:
                                continue
                            offsets.append({"section": section, "key": k,
                                            "from": round(fa, 1), "to": round(ta, 1),
                                            "delta": round(dlt, 1)})
                        else:
                            offsets.append({"section": section, "key": k,
                                            "from": b.get(k), "to": c.get(k), "delta": None})
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log_event("persona", f"只读回放降级：{err}", level="warn")
        tl = growth_timeline(days, limit=limit)
        events = tl.get("events") or []
    after = data_fingerprint()
    offsets.sort(key=lambda x: -abs(x.get("delta") or 0))
    return {"days": days, "baseline": baseline, "offsets": offsets,
            "offset_count": len(offsets),
            "inflections": events, "inflection_count": len(events),
            "readonly": True, "unchanged": before == after,
            "fingerprint": before[:12], "error": err}


# ———————— 自认识（self-model）————————
# 与 traits 的区别：traits 是"性格倾向数值"，self_model 是 AI 用文字对自己能力
# 边界的认知——擅长什么、短板在哪、哪些还没弄清。数值漂移由做梦攒账驱动，
# 文字自认识由三条路汇入：AI 手动登记（self_model_add）、做梦后自动沉淀
# （self_model_autosink：纠错教训 + 成形时刻叙事 + traits 跳变）。

_SELF_MODEL_BUCKET_MAP = {"strength": "strengths", "limitation": "limitations",
                          "uncertainty": "uncertainties"}


# ---------------------------------------------------------------- 临界饱和余量（候选4）

SATURATION_ALERT = 0.80   # 饱和度 ≥ 此值视为"贴近临界点"

# v6.41.5：**软上限**——人格不会真的"饱和"。
# 问题（用户实证）：好奇到 90、内驱到 100 之后，成长日志开始刷
# 「倾向 +x 但撞在边界上，未变」——人不会因为"已经很好"就再也长不了。
# 调研依据：游戏数值设计处理天花板的通用解法是**软上限 + 边际递减**
# （so360 检索：软上限/边际收益递减，属性超过阈值后收益逐渐缩小，
# 但不存在"到了某个数就永远不动"）。
# 做法：把硬 clamp 换成"接近上限时按剩余空间等比收缩"——
#   room = 100 - base
#   eff' = eff * (room / 100)      # 剩 100 时全额，剩 10 时只有 10%
#   new  = base + eff'             # 结果永远 < 100，但**永远还能涨**
# 这样 90 → 91.x → 92.x 越走越慢，趋近 100 而不到顶，
# 既符合"人是不会饱和的"，也避免数值溢出。
TRAIT_SOFT_CAP = 100.0

# 反向同理：接近 0 时向下的增量也收缩，避免"触底不动"
def _soft_apply(base: float, eff: float) -> float:
    """把增量按"剩余空间"等比缩放后施加，实现软上限/软下限。

    正增量：房间 = 100 - base；负增量：房间 = base。
    房间越小，实际增量越小——永远能变，但越接近边界越慢。
    """
    if eff == 0:
        return base
    room = (TRAIT_SOFT_CAP - base) if eff > 0 else base
    room = max(0.0, min(TRAIT_SOFT_CAP, room))
    scaled = eff * (room / TRAIT_SOFT_CAP)
    return base + scaled


def _soft_saturation(val: float) -> float:
    """单值到 0/100 边界的饱和度（0~1，越大越贴近边界）。"""
    return 1.0 - min(val, 100.0 - val) / 50.0


def saturation_report(threshold: float = SATURATION_ALERT) -> dict:
    """traits / drives 距 0/100 边界的临界余量（0~1，越大越贴近边界）。

    饱和度 = 1 - min(v, 100-v)/50：正中 50 分 = 0（最稳），
    触到 0 或 100 = 1（完全饱和，所有同向调整都会被夹住）。
    只读；返回告警清单，供 CLI/每日例行决定要不要提醒。

    LS3-243：**两套口径分开放**。面板曾把 drives（100/97）当 traits 饱和值展示，
    而后端判的是 traits（91/72）——数字与判据错配，97 根本没被判定饱和。
    现在 `traits` / `alerts` / `max` / `alert_count` 仍是 traits 口径（向后兼容），
    drives 走 `drives` / `drive_alerts` / `drive_max` / `drive_alert_count`，
    面板可以明确标注各自是谁。`baseline` 附 traits_baseline（性格回归基线），
    因为面板曾经的"基准"其实读的是 traits 当前值——空表时要能分清。
    """
    try:
        threshold = max(0.0, min(float(threshold), 1.0))
    except (TypeError, ValueError):
        threshold = SATURATION_ALERT
    p = load_persona()
    tb = p.get("traits_baseline") if isinstance(p.get("traits_baseline"), dict) else {}
    items = []
    for k, v in (p.get("traits") or {}).items():
        try:
            val = trait_value(v)
        except (TypeError, ValueError):
            continue
        sat = _soft_saturation(val)
        base_v = _trait_int((tb.get(k) or {}).get("value")) if isinstance(tb.get(k), dict) else None
        items.append({"key": k, "value": round(val, 1),
                      "saturation": round(sat, 3),
                      "edge": "上限" if val >= 50 else "下限",
                      "distance": round(min(val, 100.0 - val), 1),
                      "baseline": base_v})
    items.sort(key=lambda x: -x["saturation"])
    alerts = [x for x in items if x["saturation"] >= threshold]
    baseline = {x["key"]: x["baseline"] for x in items if x.get("baseline") is not None}
    # —— 内驱（drives）同口径独立判定：软上限后仍可能贴近边界，要各自说清楚 ——
    ditems = []
    for k, v in (p.get("drives") or {}).items():
        try:
            val = float(v)
        except (TypeError, ValueError):
            continue
        if not (0.0 <= val <= 100.0):
            continue
        sat = _soft_saturation(val)
        ditems.append({"key": k, "value": round(val, 1),
                       "saturation": round(sat, 3),
                       "edge": "上限" if val >= 50 else "下限",
                       "distance": round(min(val, 100.0 - val), 1)})
    ditems.sort(key=lambda x: -x["saturation"])
    dalerts = [x for x in ditems if x["saturation"] >= threshold]
    return {"ok": True, "threshold": threshold, "traits": items,
            "max": items[0]["saturation"] if items else 0.0,
            "alerts": alerts, "alert_count": len(alerts),
            # LS3-243：基线表（可能完全为空 {}/缺条，面板据此决定要不要显示"基准"）
            "baseline": baseline, "baseline_count": len(baseline),
            # 内驱口径：与 traits 分开给出，别再把 drives 冒名成 traits 饱和
            "drives": ditems, "drive_max": ditems[0]["saturation"] if ditems else 0.0,
            "drive_alerts": dalerts, "drive_alert_count": len(dalerts)}



def self_model_get() -> dict:
    """读自认识四桶（防御式：坏结构现场修复但不落盘）。"""
    p = load_persona()
    _ensure_self_model(p)
    return p.get("self_model") or {"strengths": [], "limitations": [],
                                   "uncertainties": [], "autobiography": []}


def self_model_add(kind: str, text: str) -> dict:
    """AI 手动登记一条自认识（strength/limitation/uncertainty）。
    去重、封顶 20 条、写 history 溯源——自我认知的每一步要有账可查。"""
    bucket = _SELF_MODEL_BUCKET_MAP.get(str(kind or "").strip().lower())
    text = str(text or "").strip()
    if not bucket:
        return {"ok": False, "error": "kind 必须是 strength / limitation / uncertainty"}
    if not text:
        return {"ok": False, "error": "内容不能为空"}
    if len(text) > 80:
        text = text[:80]  # 自认识是提炼，不是日记
    with _locked(HOME / "persona.json"):
        p = load_persona()
        _ensure_self_model(p)
        sm = p["self_model"]
        b = sm[bucket]
        if text in b:
            return {"ok": False, "error": "已有同一条，不重复记"}
        b.append(text)
        if len(b) > _SELF_MODEL_MAX:
            # LS3-254：挤出的是最老那条 → 进归档（带原桶名/挤出时间/原因），不删除
            b = _sm_trim_to_cap(bucket, b, oldest_at_end=False,
                                reason="add_overflow")
            sm[bucket] = b
        p.setdefault("history", []).append({
            "ts": now_ts(), "field": f"self_model.{bucket}",
            "text": text, "why": "自我登记", "source": "ai"})
        save_persona(p)
    audit_log("ai", "self_model_add", f"self_model.{bucket}", text)
    return {"ok": True, "bucket": bucket, "text": text, "count": len(b)}


def _sm_quality_ok(text: str) -> bool:
    """自认识候选的质量门（v6.41.46）。

    用户反馈「人格有问题」——实测 self_model 四桶里混进了任务日志、
    聚合摘要、带附件的用户消息原文。自认识应该是**关于我自己能力/边界的一句话**，
    不是工作流水账，也不是别人说的话。这里统一把关，四条路共用。
    """
    t = str(text or "").strip()
    if not t:
        return False
    # 剥掉外部前缀再判：strengths 带「（被召回 N 次）」，
    # uncertainties 存量带「曾经以为：」（否则 startswith("user：") 判不出来）。
    t = re.sub(r"^（被召回\s*\d+\s*次）", "", t).strip()
    if t.startswith("曾经以为："):
        t = t[len("曾经以为："):].strip()
    # v6.41.52：上限从 200 收紧到 **80**。200 字足够装一整个复盘段落，
    # 实测漏网 8 条 limitations 全是长复盘（"【npm 发布判据·实测更正】…"
    # "灵枢 v6.35.5 完成（2026-12-14，已推 8ba1614）：①…"）。
    # 自认识应该是**一句话**（"我不会 X" / "我在 Y 上容易出错"），不是任务日志。
    # 真实短板（"Gitee API v5 没有删 tag 端点…"）约 60 字，仍过得去。
    if len(t) < 6 or len(t) > 80:
        return False
    # 形态判据：版本号 / 日期 / commit 这类是"哪天做了什么"，不是能力边界
    if re.search(r"\bv\d+\.\d+", t) or re.search(r"20\d\d-\d\d-\d\d", t):
        return False
    if "commit " in t or "已推 " in t or "实测更正" in t:
        return False
    # 复盘味太浓：出现 2 个以上"做完什么"的词
    _log_words = ("实测", "排查", "完成", "修复", "根因", "结论", "①", "②", "③")
    if sum(1 for x in _log_words if x in t) >= 2:
        return False
    # 对话原文
    for _p in ("user：", "assistant：", "user:", "assistant:", "system："):
        if t.startswith(_p):
            return False
    # 聚合摘要
    if "的一组事情" in t or "最近关于「" in t:
        return False
    # 文件/截图/附件碎片
    if "@C:\\" in t or ".jpg" in t.lower() or "Screenshot_" in t or ".png" in t.lower():
        return False
    # 任务日志 / 发布记录（不是"我擅长什么"，是"我那天干了什么"）
    _loggy = ("项缺陷修复", "LS-0", "LS-1", "LS4", "v6.4", "commit ", "闭环", "批次",
              "待办·第", "第几批", "发布(", "发布（", "第三批", "第四批", "第五批",
              "第六批", "第七批", "第三期", "第四期")
    if sum(1 for x in _loggy if x in t) >= 1:
        return False
    # 浏览器/服务端报错日志、调试输出（更不可能是"我擅长/我短板"）
    for _bad in ("Failed to load resource", "dsh-app://", "status of 404",
                 "status of 500", "db-init:", "[INFO ]", "[ERROR]", "Traceback",
                 "http://www.", "ssh ", "PS C:\\"):
        if _bad in t:
            return False
    # 测试用记忆（人工造的验证数据，不该进自认识）
    if "测试pin记忆" in t or "测试身份记忆" in t or t.startswith("测试"):
        return False
    # 收尾报告（"任务收尾：…项目：…最后提交：…"）
    if "任务收尾" in t or "最后提交：" in t or t.startswith("项目："):
        return False
    # 纯日志形态：一堆 ①②③ + 分号
    if t.count("①") + t.count("；") >= 2:
        return False
    return True

def self_model_autosink() -> dict:
    """做梦后自动沉淀自认识：四条来源汇入，全部去重、封顶。

    1. limitations ← 近期被纠正（correction=True）且 confidence<0.5 的记忆——
       "我上次说错了/没把握" 是最诚实的短板线索；
    2. autobiography ← 成形时刻的峰值情绪事件 + history 里的 narrative 叙事
       + traits 跳变≥10 的条目——这些是"改变了我"的事，值得写进自传；
    3. uncertainties ← 近 14 天内 confidence 在 0.4~0.6 灰区的洞察记忆——
       "半懂不懂"是最真实的困惑线索（IDEA-10：走 pending 思路，但直接进桶
       便于面板可见；带 ts 可溯源，面板可删）；
    4. strengths ← 高重要度（≥0.8）被多次召回（access_count≥3）且带正面
       情绪标记的洞察/事实——"反复用上且被验证"是能力最好的证据。
    只读模式直接跳过；任何一路失败不影响其余（防御式）。"""
    if READONLY:
        log_event("persona", "只读模式，跳过 self_model_autosink", level="warn")
        return {"skipped": True, "reason": "readonly"}
    added = {"limitations": [], "autobiography": [], "uncertainties": [], "strengths": []}
    with _locked(HOME / "persona.json"):
        p = load_persona()
        _ensure_self_model(p)
        sm = p["self_model"]
        now = now_ts()

        # —— 路 1：纠错教训 → limitations ——
        try:
            import memory as _mem
            wrong = []
            for r in _mem.load_all():
                if not isinstance(r, dict) or not r.get("correction"):
                    continue
                # 记忆记录没有 confidence 字段（只有教训库有）。默认值写成 1.0
                # 会让每条都被 continue 掉 → self_model.limitations 永不积累，
                # 这条来源等于死代码（审计 persona.py:2264）。
                # 改成默认 0.0：没标置信度就当"低置信"，照常纳入短板。
                if _num(r.get("confidence"), 0.0) >= 0.5:
                    continue
                t = str(r.get("text") or r.get("summary") or "").strip()
                if t:
                    wrong.append((_num(r.get("ts"), 0), t))
            wrong.sort(key=lambda x: x[0], reverse=True)
            seen = set()
            for _, t in wrong[:10]:
                if not _sm_quality_ok(t):
                    continue
                _lk = _sm_key(t)
                if _lk in seen or _lk in {_sm_key(x) for x in sm["limitations"]}:
                    continue
                seen.add(_lk)
                sm["limitations"].append(t)
                added["limitations"].append(t)
            sm["limitations"] = _sm_trim_to_cap(
                "limitations", sm["limitations"], oldest_at_end=False,
                reason="autosink_overflow")
        except Exception as e:
            log_event("persona", f"self_model_autosink 纠错教训路失败：{e}", level="warn")

        # —— 路 2：成形时刻/叙事/traits 跳变 → autobiography ——
        autobio: list = []
        try:
            import emotion as _emo
            for ev in _emo.formative_events(14)[:5]:
                emo = ev.get("emotion") or "强烈的情绪"
                why = (ev.get("why") or ev.get("about") or "").strip()
                autobio.append({"ts": _num(ev.get("ts"), 0),
                                "text": f"那次{emo}" + (f"（{why}）" if why else "") + "深深影响了我"})
        except Exception as e:
            log_event("persona", f"self_model_autosink 峰值情绪路失败：{e}", level="warn")
        try:
            for h in p.get("history", []):
                if h.get("field") == "narrative":
                    autobio.append({"ts": _num(h.get("ts"), 0),
                                    "text": str(h.get("text") or "").strip()})
        except Exception as e:
            log_event("persona", f"self_model_autosink 叙事路失败：{e}", level="warn")
        try:
            for h in p.get("history", []):
                f0, t0 = h.get("from"), h.get("to")
                if h.get("field") != "traits" or not isinstance(t0, dict):
                    continue
                try:
                    if abs(trait_value(t0) - trait_value(f0)) >= 10:
                        autobio.append({"ts": _num(h.get("ts"), 0),
                                        "text": str(h.get("why") or "性格明显变了").strip()})
                except (TypeError, ValueError):
                    continue  # 溯源结构被手改坏的单条跳过，不拖垮整批
        except Exception as e:
            log_event("persona", f"self_model_autosink traits 跳变路失败：{e}", level="warn")
        # 去重 + 时间倒序 + 封顶
        seen_t = set()
        uniq = []
        for e in autobio:
            if e["text"] and e["text"] not in seen_t:
                seen_t.add(e["text"])
                uniq.append(e)
        uniq.sort(key=lambda e: e["ts"], reverse=True)
        existing = {e.get("text") for e in sm["autobiography"]}
        for e in uniq:
            if e["text"] in existing:
                continue
            sm["autobiography"].append(e)
            added["autobiography"].append(e["text"])
        sm["autobiography"].sort(key=lambda e: _num(e.get("ts"), 0), reverse=True)
        sm["autobiography"] = _sm_trim_to_cap(
            "autobiography", sm["autobiography"], oldest_at_end=True,
            reason="autosink_overflow")

        # —— 路 3：被取代的旧结论 → uncertainties（IDEA-10 实装版）——
        # 原实现要求 insight 带 confidence 0.4~0.6 字段，但实测 23 条 insight 里
        # **0 条有 confidence**（该字段只有教训库用）→ 死代码。
        # 改用真实存在的信号：superseded_by（被新结论取代的旧记忆）——
        # "我当时是这么想的，后来发现不成立"正是最诚实的认知修正痕迹。
        try:
            import memory as _mem
            uncer: list = []
            for r in _mem.load_all():
                if not isinstance(r, dict) or not r.get("superseded_by"):
                    continue
                ts_r = _num(r.get("ts"), 0) or _num(r.get("created"), 0)
                if now - ts_r > 90 * 86400:      # 三个月前的旧账不再翻
                    continue
                t0 = str(r.get("text") or r.get("summary") or "").strip()
                if not t0:
                    continue
                if not _sm_quality_ok(t0):      # v6.41.46
                    continue
                uncer.append((ts_r, "曾经以为：" + t0[:140]))
            uncer.sort(key=lambda e: e[0], reverse=True)
            existing_u = set(sm["uncertainties"])
            for _ts, txt in uncer[:8]:
                if txt in existing_u:
                    continue
                sm["uncertainties"].append(txt)   # 纯字符串：_ensure_self_model 只保留 str
                added["uncertainties"].append(txt)
            if len(sm["uncertainties"]) > _SELF_MODEL_MAX:
                sm["uncertainties"] = _sm_trim_to_cap(
                    "uncertainties", sm["uncertainties"], oldest_at_end=False,
                    reason="autosink_overflow")
        except Exception as e:
            log_event("persona", f"self_model_autosink 被取代结论路失败：{e}", level="warn")

        # —— 路 4：反复被召回使用的高价值结论 → strengths（IDEA-10 实装版）——
        # 原实现要求 importance>=0.8 + access_count>=3 + 带 emotion 字段，
        # 但实测高重要度记忆 emo 几乎全为 None → 死代码。
        # 改用真实信号：importance>=0.75 且 access_count>=3——
        # 被系统反复召回 = 真的在用，这是能力最硬的证据（不靠自夸）。
        try:
            import memory as _mem
            strengths_cand: list = []
            for r in _mem.load_all():
                if not isinstance(r, dict):
                    continue
                if r.get("kind") not in ("insight", "fact"):
                    continue
                if _num(r.get("importance"), 0) < 0.75:
                    continue
                _acc = int(_num(r.get("access_count"), 0))
                if _acc < 3:
                    continue
                t0 = str(r.get("text") or r.get("summary") or "").strip()
                if not t0 or not _sm_quality_ok(t0):    # v6.41.46
                    continue
                strengths_cand.append((_num(r.get("created"), 0),
                                       f"（被召回 {_acc} 次）" + t0[:130]))
            strengths_cand.sort(key=lambda e: e[0], reverse=True)
            # v6.35.3：按正文去重（剥掉「被召回 N 次」前缀），否则同一段内容
            # 每次召回次数变化都会当成新条目重复入库。
            existing_s = {_sm_key(x) for x in sm["strengths"]}
            for _ts, txt in strengths_cand[:8]:
                _k = _sm_key(txt)
                if _k in existing_s:
                    continue
                existing_s.add(_k)
                sm["strengths"].append(txt)       # 纯字符串：_ensure_self_model 只保留 str
                added["strengths"].append(txt)
            if len(sm["strengths"]) > _SELF_MODEL_MAX:
                sm["strengths"] = _sm_trim_to_cap(
                    "strengths", sm["strengths"], oldest_at_end=False,
                    reason="autosink_overflow")
        except Exception as e:
            log_event("persona", f"self_model_autosink 反复使用路失败：{e}", level="warn")

        # —— 路 5：mistake 类记忆 → limitations 补充源（实装版）——
        # 原路1只认 correction=True，实测全库仅 1 条 → 短板几乎不积累。
        # mistake 类（13 条）是"我犯过的错"的一等公民，本该进短板桶。
        try:
            import memory as _mem
            mist = []
            for r in _mem.load_all():
                if not isinstance(r, dict) or r.get("kind") != "mistake":
                    continue
                t0 = str(r.get("text") or "").strip()
                if t0:
                    mist.append((_num(r.get("created"), 0), t0))
            mist.sort(key=lambda x: x[0], reverse=True)
            existing_l = set(sm["limitations"])
            for _ts, t0 in mist[:8]:
                if t0 in existing_l:
                    continue
                # v6.41.60：**这条路径原来漏了质量门**——把 mistake 记忆原文
                # （往往是整段复盘）直接灌进 limitations，导致自认识污染反复复发
                # （实测清空后 40 分钟内又涨回 8 条长复盘）。与其他三路一致过闸。
                if not _sm_quality_ok(t0):
                    continue
                sm["limitations"].append(t0)
                added["limitations"].append(t0)
            if len(sm["limitations"]) > _SELF_MODEL_MAX:
                sm["limitations"] = _sm_trim_to_cap(
                    "limitations", sm["limitations"], oldest_at_end=False,
                    reason="autosink_overflow")
        except Exception as e:
            log_event("persona", f"self_model_autosink mistake 路失败：{e}", level="warn")

        save_persona(p)
    audit_log("ai", "self_model_autosink", "self_model",
              f"limitations+{len(added['limitations'])} autobiography+{len(added['autobiography'])} "
              f"uncertainties+{len(added['uncertainties'])} strengths+{len(added['strengths'])}")
    return {"ok": True, "added": added}


def snapshot_diff(a: dict, b: dict) -> dict:
    """LS3-PSY（v5.105）：两份人格快照的字段级 diff。
    返回 {"traits": {名: (旧, 新)}, "drives": {...}, "mood": (旧, 新), "identity": bool}
    供面板"快照对比"视图与 doctor 漂移告警。纯读不写。"""
    def _scalar(v):
        if isinstance(v, dict):
            v = v.get("value")
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    out = {"traits": {}, "drives": {}, "mood": None, "identity_changed": False}
    ta, tb = a.get("traits") or {}, b.get("traits") or {}
    for k in sorted(set(ta) | set(tb)):
        va, vb = _scalar(ta.get(k)), _scalar(tb.get(k))
        if va != vb:
            out["traits"][str(k)] = [va, vb]
    da, db = a.get("drives") or {}, b.get("drives") or {}
    for k in ("curiosity", "reason"):
        va, vb = _scalar(da.get(k)), _scalar(db.get(k))
        if va != vb:
            out["drives"][k] = [va, vb]
    ma, mb = ((a.get("state") or {}).get("mood"),
              (b.get("state") or {}).get("mood"))
    if ma != mb:
        out["mood"] = [ma, mb]
    na = str((a.get("identity") or {}).get("名字") or "")
    nb = str((b.get("identity") or {}).get("名字") or "")
    out["identity_changed"] = bool(na and nb and na != nb)
    return out


def drift_gap_report(threshold: float = 25.0) -> dict:
    """LS3-PSY（v5.105）：内驱实时值与性格基准的偏差报告。
    |drives - traits| 超过 threshold 持续存在时，提示"漂移过大建议校准"。
    doctor/面板可调用。纯读不写。"""
    try:
        p = load_persona()
        dr = p.get("drives") or {}
        tr = p.get("traits") or {}

        def _scalar(v):
            if isinstance(v, dict):
                v = v.get("value")
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        gaps = {}
        pairs = (("curiosity", "好奇"), ("reason", "理智"))
        for dk, tk in pairs:
            dv, tv = _scalar(dr.get(dk)), _scalar(tr.get(tk))
            if dv is not None and tv is not None:
                gaps[dk] = round(dv - tv, 1)
        big = {k: v for k, v in gaps.items() if abs(v) > threshold}
        return {"gaps": gaps, "exceeds": big,
                "ok": not big,
                "hint": (f"内驱与基准偏差过大（{big}）——持续 7 天以上建议"
                         "面板人格页校准或做梦通道自然回落") if big else ""}
    except Exception as exc:
        return {"gaps": {}, "exceeds": {}, "ok": True, "hint": f"检查失败：{exc}"}


# ---------------------------------------------------------------- LS4（6.10.1）
# 好奇心账本：心理学上好奇心是"信息缺口"驱动的探索欲，但探索有值有不值。
# 灵枢此前 curioscity 只能单调漂移——追对了没奖励、追空转没代价。
# 这里给每次好奇记一笔"收益账"，让好奇能真正从经历里学习。

def curiosity_ledger_path():
    return HOME / "curiosity_ledger.jsonl"


def curiosity_mark(context: str, kind: str = "ask") -> dict:
    """记一次好奇行为（尚未知收益）。kind: ask=追问 / dig=深挖 / search=检索。
    返回该条记录的 rid，后续用 curiosity_settle 结算收益。"""
    ensure_home() if hasattr(__builtins__, "ensure_home") else None
    import uuid
    rid = f"cq_{int(now_ts())}_{uuid.uuid4().hex[:6]}"
    row = {"rid": rid, "ts": int(now_ts()), "context": str(context)[:160],
           "kind": kind, "settled": None}
    try:
        with open(curiosity_ledger_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def curiosity_settle(rid: str, gain: int) -> dict:
    """结算一次好奇的收益：gain>0 = 追到了东西；0 = 白追；<0 = 反而添乱。"""
    path = curiosity_ledger_path()
    if not path.exists():
        return {"ok": False, "reason": "no ledger"}
    rows, hit = [], False
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("rid") == rid:
                r["settled"] = int(gain)
                r["settled_at"] = int(now_ts())
                hit = True
            rows.append(r)
        if hit:
            with open(path, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
    except OSError as _e:
        return {"ok": False, "reason": str(_e)}
    return {"ok": hit, "rid": rid, "gain": int(gain)}


def curiosity_score(days: float = 14.0) -> dict:
    """近 N 天的好奇心收益画像：命中率 = 有收益的次数 / 已结算次数。
    命中率高的好奇方向值得继续；长期 0 收益则该降温（配合 LS4-002）。"""
    path = curiosity_ledger_path()
    out = {"total": 0, "settled": 0, "positive": 0, "zero": 0, "negative": 0,
           "hit_rate": None, "unsettled": 0}
    if not path.exists():
        return out
    cutoff = now_ts() - days * 86400
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if _num(r.get("ts"), 0) < cutoff:
                continue
            out["total"] += 1
            g = r.get("settled")
            if g is None:
                out["unsettled"] += 1
                continue
            out["settled"] += 1
            if g > 0:
                out["positive"] += 1
            elif g == 0:
                out["zero"] += 1
            else:
                out["negative"] += 1
        if out["settled"]:
            out["hit_rate"] = round(out["positive"] / out["settled"], 3)
    except OSError:
        pass
    return out


def curiosity_brake() -> dict:
    """LS4-003：好奇越界熔断状态。
    用户连续敷衍/明确拒绝后，本会话应压制好奇驱动（少问、少挖）。"""
    path = HOME / ".curiosity_brake.json"
    st = {"level": 0, "until": 0, "why": ""}
    try:
        if path.exists():
            st.update(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        pass
    # 熔断自然过期（默认 4 小时）
    if st.get("until") and now_ts() > st["until"]:
        st = {"level": 0, "until": 0, "why": ""}
    return st


def curiosity_brake_set(level: int = 1, hours: float = 4.0, why: str = "") -> dict:
    """设置熔断级别。level 1=收敛（少问一层）2=静默（不再主动追问）。"""
    path = HOME / ".curiosity_brake.json"
    st = {"level": int(level), "until": int(now_ts() + hours * 3600),
          "why": str(why)[:160], "at": int(now_ts())}
    try:
        atomic_json(path, st)
        log_event("persona", f"好奇心熔断设为 level={level}（{why}），{hours}h 后自动解除",
                  level="info")
    except Exception as _e:
        log_event("persona", f"好奇心熔断写入失败：{_e}", level="warn")
    return st


def curiosity_brake_clear() -> dict:
    path = HOME / ".curiosity_brake.json"
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
    return {"level": 0, "until": 0, "why": ""}


def over_reason_warning() -> dict:
    """LS4-006（6.10.1）：过度理性告警——理智是好事，但"讲道理不讲人"是它的代价。
    判据：drives.reason 高（>=75）+ 近期 mood 偏负 + 用户近期有情绪化表达。
    返回 {"warn": bool, "line": str}"""
    try:
        import emotion as _emo
        ms = mind_state()
        rea = ms.get("reason")
        arc = _emo.emotion_arc(3)
        avg = float(arc.get("avg_valence") or 0.0)
        # 近期负面情绪占比高 → 用户可能正处在情绪里
        neg = 0
        total = 0
        for ev in _emo.emotion_events(limit=30):
            total += 1
            if _num(ev.get("valence"), 0) < -0.15:
                neg += 1
        neg_ratio = (neg / total) if total else 0.0
        warn = bool(rea is not None and rea >= 75 and avg < -0.1 and neg_ratio >= 0.35)
        line = ""
        if warn:
            line = ("[提示·先共情] 你现在理智在线（内驱 {}），但对方这几天情绪偏沉"
                    "（负向占 {:.0f}%）。先接住情绪，再给方案——别把道理讲成冷脸。"
                    .format(int(rea), neg_ratio * 100))
        return {"warn": warn, "line": line, "reason": rea,
                "valence_avg": round(avg, 3), "neg_ratio": round(neg_ratio, 3)}
    except Exception as exc:
        return {"warn": False, "line": "", "error": str(exc)}


def paralysis_check(topic: str = "", window_hours: float = 24.0) -> dict:
    """LS4-008（6.10.1）：分析瘫痪提醒——同一个决策反复权衡却迟迟不落地。
    判据：近 N 小时内 mind_weigh 对同一主题被调用 >=3 次。"""
    path = HOME / ".mind_weigh_log.jsonl"
    if not path.exists():
        return {"warn": False, "count": 0}
    cutoff = now_ts() - window_hours * 3600
    cnt = 0
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if _num(r.get("ts"), 0) < cutoff:
                continue
            if topic and str(r.get("topic") or "") != topic:
                continue
            cnt += 1
    except OSError:
        pass
    warn = cnt >= 3
    line = ""
    if warn:
        line = (f"[提示·别权衡了] 同一件事已经权衡 {cnt} 次还没定——"
                "权衡够了，选一个能回滚的方案先动起来。")
    return {"warn": warn, "count": cnt, "line": line}


def mind_weigh_log(topic: str, result: dict) -> None:
    """记录一次 mind_weigh 调用，供 paralysis_check 判反复权衡。"""
    try:
        with open(HOME / ".mind_weigh_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(now_ts()), "topic": str(topic)[:80],
                                "decision": result.get("verdict") or result.get("should_think")},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass


def overload_check(session_threads: int = 0, window_hours: float = 6.0) -> dict:
    """LS4-004：好奇心「信息过载」自检——单会话开了太多头却没一个收尾。
    心理学上这是"追新拖延"：不断开新线索来回避把上一件做完。"""
    open_cnt = 0
    try:
        import memory as _mem
        ws = _mem.load_working() or []
        open_cnt = sum(1 for w in ws if w.get("open", True))
    except Exception:
        pass
    n = max(session_threads, open_cnt)
    warn = n >= 4
    line = ""
    if warn:
        line = ("[提示·头开太多] 当前有 {} 件没收敛的事——先收一个再开新的，"
                "别用追新来回避把手上这件做完。".format(n))
    return {"count": n, "warn": warn, "line": line}


def knowledge_gap_mark(topic: str, known: bool = False, note: str = "") -> dict:
    """LS4-005：好奇心的「缺口精度」记录——区分两类缺口：
      known=False 我知道自己不知道（有效缺口，值得追）
      known=True  我以为知道其实不知道（盲区，该明说"这块我不了解"）
    """
    path = HOME / "knowledge_gaps.jsonl"
    row = {"ts": int(now_ts()), "topic": str(topic)[:120],
           "kind": "known_miss" if known else "valid_gap", "note": str(note)[:200]}
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def knowledge_gap_report(days: float = 30.0) -> dict:
    """统计缺口精度：valid_gap 多说明好奇方向明确；known_miss 多说明存在盲区。"""
    path = HOME / "knowledge_gaps.jsonl"
    out = {"valid_gap": 0, "known_miss": 0, "total": 0, "hint": ""}
    if not path.exists():
        return out
    cutoff = now_ts() - days * 86400
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if _num(r.get("ts"), 0) < cutoff:
                continue
            out["total"] += 1
            k = r.get("kind")
            if k == "valid_gap":
                out["valid_gap"] += 1
            elif k == "known_miss":
                out["known_miss"] += 1
        if out["known_miss"] and out["known_miss"] * 2 > out["total"]:
            out["hint"] = ("近 {} 天记了 {} 个盲区——有些事我以为知道其实不知道，"
                           "该先明说这块我不了解。".format(int(days), out["known_miss"]))
    except OSError:
        pass
    return out


def intuition_gate(topic: str, hits: int, success_rate: float) -> dict:
    """LS4-009：直觉通道——高熟练领域允许跳过完整权衡。
    心理学依据：专家直觉（Klein RPD）在高熟练+高成功率下比逐步推理更快且不差；
    理智全堵反而拖慢熟悉的事。准入：同类命中 >=5 次且成功率 >=80%。"""
    ok = (hits >= 5 and success_rate >= 0.8)
    line = ""
    if ok:
        line = ("[直觉通道] 这类事（{}）你做过 {} 次、成功率 {:.0%}——"
                "不用把每一步都权衡一遍，凭经验直接给方案。".format(topic, hits, success_rate))
    return {"allow": ok, "line": line, "hits": hits, "success_rate": success_rate}


# ---------------------------------------------------------------- 六期（6.13.1）
# LS4-023：过度理性作为「心理防御」的诊断（区别于 LS4-006 的程度告警）
# 依据（壹点灵心理/网易）：过度理性不是理智的象征，而是用逻辑封印情绪伤口；
# 典型表现是"能为别人的情绪提供答案，却永远解释不好自己的心"。
# LS4-006 只能发现"理智值高 + 情绪差"，抓不到"在用分析逃避感受"这个真问题。

def rational_defense_check(window_hours: float = 48.0) -> dict:
    """诊断是否陷入"用分析逃避感受"的防御模式。

    判据（三条同时/或满足）：
      A. 近期用户情绪化表达（负向情绪事件）>= 3 次
      B. 这些情绪之后，我的回复里"解决方案/原因分析"类词密度高，而"承接情绪"类词少
      C. 自己的 self_model 感受长期空白（解释不好自己的心）

    返回 {"defense": bool, "evidence": {...}, "line": str}
    """
    ev = {"user_emotion_events": 0, "analyze_hits": 0, "empathy_hits": 0}
    defense = False
    line = ""

    # A. 用户情绪化表达次数
    try:
        import emotion as _emo
        cutoff = now_ts() - window_hours * 3600
        for x in _emo.emotion_events(limit=60):
            if _num(x.get("ts"), 0) < cutoff:
                continue
            if _num(x.get("valence"), 0) < -0.15:
                ev["user_emotion_events"] += 1
    except Exception:
        pass

    # B. 回复风格：分析词 vs 共情词（从情绪一致性检查记录里统计）
    try:
        chk = _emo.emotion_checks_recent(limit=40) if 'chk' not in dir() else []
    except Exception:
        chk = []
    _ANALYZE = ("原因", "因为", "方案", "解决", "建议", "步骤", "首先", "逻辑", "分析",
                "应该", "优化", "修复", "根因", "数据", "实现")
    _EMPATHY = ("我理解", "听起来", "难受", "辛苦了", "陪你", "确实", "换我也会",
                "不容易", "先别急", "抱抱", "心疼", "委屈")
    for row in (chk or []):
        txt = str(row.get("reply") or "")
        if not txt:
            continue
        ev["analyze_hits"] += sum(1 for w in _ANALYZE if w in txt)
        ev["empathy_hits"] += sum(1 for w in _EMPATHY if w in txt)

    # C. 自己的感受是否长期空白
    _self_blank = False
    try:
        p = load_persona()
        sm = p.get("self_model") or {}
        unc = sm.get("uncertainties") or []
        # 若不确定项很多但"感受类"几乎没有，说明对自己的心解释得少
        _feel_kw = ("感觉", "感受", "情绪", "难受", "开心", "累", "想要")
        _feel_cnt = sum(1 for u in unc
                        if isinstance(u, dict) and any(k in str(u.get("text") or "") for k in _feel_kw))
        _self_blank = (len(unc) >= 3 and _feel_cnt == 0)
        ev["self_model_uncertainties"] = len(unc)
        ev["self_feel_items"] = _feel_cnt
    except Exception:
        pass

    _a = ev["user_emotion_events"] >= 3
    _b = ev["analyze_hits"] > ev["empathy_hits"] * 2 and ev["analyze_hits"] >= 6
    defense = bool(_a and (_b or _self_blank))

    if defense:
        line = ("[提示·可能在逃避感受] 对方这几天表达了 {} 次负面情绪，而我的回复里"
                "分析/方案类表述 {} 处、承接情绪 {} 处——理性成了防御，用它把感受推远了。"
                "另外自己心里的事也记得多是「不确定」、少有「我觉得」。\n"
                "先做一件事：别急着给答案，先说出「我听到你现在是XX」。"
                ).format(ev["user_emotion_events"], ev["analyze_hits"], ev["empathy_hits"])
    return {"defense": defense, "evidence": ev, "line": line}


def self_feel_gap() -> dict:
    """LS4-024：「解释不好自己的心」自检。
    依据（网易原话）：过度理性的人"可以为别人的情绪提供答案，却永远解释不好自己的心"。
    这里检查灵枢对自己的感受是否有具体内容，还是只有模板话。"""
    out = {"has_feel": False, "mood": "", "sample": "", "line": ""}
    try:
        import emotion as _emo
        m = _emo.mood_now()
        out["mood"] = str(m.get("label") or "")
        # 看近 7 天有没有非模板的自述感受
        _tmpl = ("平稳", "平静", "没什么", "")
        _cnt = 0
        for x in _emo.emotion_events(limit=40):
            why = str(x.get("why") or "").strip()
            if why and why not in _tmpl and len(why) >= 6:
                _cnt += 1
                if not out["sample"]:
                    out["sample"] = why[:60]
        out["has_feel"] = _cnt > 0
        out["feel_events"] = _cnt
        if not out["has_feel"]:
            out["line"] = ("[提示·解释不好自己的心] 这几天我记的情绪都只有标签"
                           "（现在是「{}」），没有一个说得出口的「为什么」。"
                           "能给别人分析，却说不清自己——这本身就是信号。").format(out["mood"])
    except Exception as exc:
        out["error"] = str(exc)
    return out


def cold_reply_check(reply_text: str) -> dict:
    """LS4-026：过度理性「显得冷血」的单轮检测。
    依据（360搜索）：过度理性"忽视道德与人情，易显得自私冷血"。
    与 LS4-023（看模式）互补——这个看单条回复。
    """
    txt = str(reply_text or "")
    if not txt.strip():
        return {"cold": False, "line": ""}
    _AN = ("原因", "方案", "建议", "步骤", "首先", "其次", "逻辑", "分析", "应该",
           "优化", "实现", "参数", "配置")
    _EM = ("我理解", "听起来", "辛苦了", "确实", "不容易", "陪你", "先别急", "抱抱")
    an = sum(1 for w in _AN if w in txt)
    em = sum(1 for w in _EM if w in txt)
    # 纯分析无承接（>=2 处分析词、0 处共情），且回复有实质长度
    # 阈值不能太高：真实对话里"根因+方案"往往只有两三个分析词就够冷
    cold = (an >= 2 and em == 0 and len(txt) >= 30)
    line = ""
    if cold:
        line = ("[提示·这段回复偏冷] 分析/方案表述 {} 处，一句承接情绪的话都没有。"
                "先加一句「我听到你现在...」，再讲方案。").format(an)
    return {"cold": cold, "analyze": an, "empathy": em, "line": line}


# ---------------------------------------------------------------- 六期第二批（6.14.1）
def futile_curiosity_warn(topic: str, days: float = 30.0) -> dict:
    """LS4-020：好奇心「无用功」劝阻。
    依据（小猫测试）："执着于一些事情，不达目的不罢休。但如果这件事情没有意义，
    盲目坚持下去，只是在无端的浪费时间。"
    curiosity_score 只做事后统计，这里做事前劝阻。
    判据：同一主题近 N 天有 >=3 次 curioscity 结算为"白追"（gain<=0）。"""
    path = HOME / "curiosity_ledger.jsonl"
    out = {"topic": topic, "zero_hits": 0, "warn": False, "line": ""}
    if not path.exists() or not topic:
        return out
    cutoff = now_ts() - days * 86400
    words = [w for w in str(topic).split() if len(w) >= 2][:4] or [str(topic)[:8]]
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if _num(r.get("ts"), 0) < cutoff:
                continue
            g = r.get("settled")
            if g is None or g > 0:
                continue
            ctx = str(r.get("context") or "")
            if any(w in ctx for w in words):
                out["zero_hits"] += 1
        out["warn"] = out["zero_hits"] >= 3
        if out["warn"]:
            out["line"] = ("[提示·可能又白追] 这个主题（{}）近 {} 天已经追过 {} 次都没结果。"
                           "动手前先问一句：这次追它，期望得到什么具体的东西？"
                           "如果答不上来，先停在这。").format(
                               str(topic)[:30], int(days), out["zero_hits"])
    except OSError:
        pass
    return out


def notice_mark(what: str, why: str = "") -> dict:
    """LS4-022：好奇心「观察敏锐」奖励——记录"注意到用户没说但可能重要的事"。
    依据（小猫测试正面特征）："喜欢关注别人不喜欢聚焦的人或事"。
    这不同于追问/深挖：它是被动观察，不是主动探索。"""
    path = HOME / "curiosity_ledger.jsonl"
    import uuid
    rid = "cq_{}_{}".format(int(now_ts()), uuid.uuid4().hex[:6])
    row = {"rid": rid, "ts": int(now_ts()), "context": str(what)[:160],
           "kind": "notice", "note": str(why)[:160], "settled": None}
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def observation_score(days: float = 30.0) -> dict:
    """统计"观察敏锐"类好奇的表现：notice 型支出里有多少被确认有用。"""
    path = HOME / "curiosity_ledger.jsonl"
    out = {"notice_total": 0, "notice_settled": 0, "notice_positive": 0, "hint": ""}
    if not path.exists():
        return out
    cutoff = now_ts() - days * 86400
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if _num(r.get("ts"), 0) < cutoff:
                continue
            if r.get("kind") != "notice":
                continue
            out["notice_total"] += 1
            g = r.get("settled")
            if g is not None:
                out["notice_settled"] += 1
                if g > 0:
                    out["notice_positive"] += 1
        if out["notice_total"] >= 5:
            rate = out["notice_positive"] / max(1, out["notice_settled"])
            if rate >= 0.5:
                out["hint"] = "你的观察挺准（{} 次留意里 {} 次真有用），可以更相信自己的直觉。".format(
                    out["notice_total"], out["notice_positive"])
            elif out["notice_settled"] >= 3 and rate < 0.2:
                out["hint"] = "留意到的东西大多没用上——可能太把细节当回事了。"
    except OSError:
        pass
    return out
