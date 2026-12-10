#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""缺口记忆（gap memory，#51，§11 六）。

普通记忆存"答案/结论"，这里存**当时没想通的地方**：

    gap_type          缺口类型（思维缺口 / 能力缺口 / 信息缺口）
    unsolved_branch   当时卡在什么地方
    reject_reason     为什么当时没有落地
    latent_potential  未来满足什么条件才可以重启这条分支
    maturity          成熟度 0~1（后台按时间/新线索上涨）

为什么有用：人格成长的驱动力不只来自新输入，也来自"过去遗留的未完成支线"——
缺口成熟到阈值就自己浮出来提醒："很久以前你在这里卡住了，现在的你也许能重新走。"

设计约束：
  · 不新开存储：仍是 `kind=gap` 的记忆，能 recall、能淡忘、能归档；
  · 不改 `remember()` 签名（它被全项目高频调用）——先写再补字段，读改写放在写锁里；
  · `maturity` 只涨不降（缺口要么被解决=标记 done，要么一直留着等）。
"""
from __future__ import annotations

import json

import brain   # 必须走 brain：它才是把各子模块命名空间回灌的入口（
# 单独 import memory 会缺 compile_persona 之类的跨模块名字，实测 NameError）
import core
memory = brain   # load_all/save_all/remember 都从 brain 取
from core import DAY, _num, now_ts

MATURITY_INIT = 0.1
MATURITY_CAP = 0.9
SURFACE_THRESHOLD = 0.6
GAP_KIND = "gap"


def add(text: str, gap_type: str = "思维缺口", unsolved_branch: str = "",
        reject_reason: str = "", latent_potential: str = "",
        maturity: float = MATURITY_INIT, tags=None, importance: float = 0.5) -> str:
    """写入一条缺口记忆，返回 id。"""
    res = memory.remember(
        f"[缺口] {text}",
        kind=GAP_KIND,
        importance=importance,
        tags=["gap", *(tags or [])],
        source="manual",
    )
    # remember() 返回的是 tuple(record, 动作)，不是 id；且 kind 会被内部归一（gap→fact），
    # 所以这里取 id + 在补字段的同一次写锁里把 kind 一并改回。这两点都踩过。
    mid = ""
    if isinstance(res, tuple) and res:
        first = res[0]
        mid = (first.get("id") if isinstance(first, dict) else str(first)) or ""
    elif isinstance(res, dict):
        mid = res.get("id") or ""
    else:
        mid = str(res or "")
    if not mid:
        raise RuntimeError(f"remember() 没返回可用 id：{res!r}")
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = memory.load_all()
        for m in recs:
            if m.get("id") == mid:
                m["kind"] = GAP_KIND          # 覆盖 remember 的归一结果
                m["gap_type"] = gap_type
                m["unsolved_branch"] = str(unsolved_branch or "")[:400]
                m["reject_reason"] = str(reject_reason or "")[:400]
                m["latent_potential"] = str(latent_potential or "")[:400]
                m["maturity"] = min(MATURITY_CAP, max(0.0, float(maturity)))
                m["gap_open"] = True
                break
        memory.save_all(recs)
    return mid


def list_gaps(include_closed: bool = False) -> list:
    rows = [m for m in memory.load_all() if str(m.get("kind") or "") == GAP_KIND]
    if not include_closed:
        rows = [m for m in rows if m.get("gap_open", True)]
    return sorted(rows, key=lambda m: -_num(m.get("maturity"), 0.0))


def age(bump: float = 0.05, min_days: int = 7, cap: float = MATURITY_CAP,
        dry_run: bool = False) -> dict:
    """让"放置够久"的缺口缓慢成熟（只涨不降）。

    为什么按时间：现在没有"新能力/新工具"这类可靠信号（§11 已说明缺信号），
    时间是最朴素也最不容易造假的代理——放久了的坑，值得再想一次。
    """
    if core.READONLY and not dry_run:
        raise PermissionError("记忆库当前只读，无法更新缺口。")
    now = now_ts()
    aged = 0
    touched = []
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = memory.load_all()
        for m in recs:
            if str(m.get("kind") or "") != GAP_KIND or not m.get("gap_open", True):
                continue
            created = _num(m.get("created"), now)
            if (now - created) < int(min_days) * DAY:
                continue
            cur = _num(m.get("maturity"), MATURITY_INIT)
            nxt = min(cap, cur + float(bump))
            if nxt > cur + 1e-9:
                m["maturity"] = round(nxt, 3)
                m["matured_at"] = now
                aged += 1
                touched.append({"id": m.get("id"), "from": round(cur, 3), "to": m["maturity"]})
        if aged and not dry_run:
            memory.save_all(recs)
    return {"aged": aged, "dry_run": dry_run, "items": touched[:20]}


def surface(threshold: float = SURFACE_THRESHOLD) -> list:
    """成熟度到阈值的缺口——该浮出来提醒"当年卡在哪"。"""
    return [m for m in list_gaps()
            if _num(m.get("maturity"), 0.0) >= float(threshold)]


def close(memory_id: str, how: str = "") -> bool:
    """标记缺口已解决（不删原文，留作演化痕迹）。"""
    with core._locked(core.HOME / "hippocampus.jsonl"):
        recs = memory.load_all()
        hit = False
        for m in recs:
            if m.get("id") == memory_id and str(m.get("kind") or "") == GAP_KIND:
                m["gap_open"] = False
                m["gap_closed_at"] = now_ts()
                if how:
                    m["gap_closed_how"] = str(how)[:300]
                hit = True
                break
        if hit:
            memory.save_all(recs)
    return hit


def render(rows: list) -> list[str]:
    if not rows:
        return ["（没有缺口记忆）"]
    out = []
    for m in rows:
        out.append(f"{m.get('id')}  成熟 {round(_num(m.get('maturity'), 0) * 100)}%  "
                   f"[{m.get('gap_type') or '缺口'}] {(m.get('text') or '')[:60]}")
        for key, label in (("unsolved_branch", "卡在"), ("reject_reason", "当时没做"),
                           ("latent_potential", "重启条件")):
            v = (m.get(key) or "").strip()
            if v:
                out.append(f"    {label}：{v[:70]}")
    return out


def run(args) -> int:
    action = getattr(args, "gap_action", None) or "list"
    if action == "add":
        mid = add(args.text, gap_type=args.gap_type or "思维缺口",
                  unsolved_branch=args.unsolved or "", reject_reason=args.reject or "",
                  latent_potential=args.potential or "",
                  maturity=float(getattr(args, "maturity", MATURITY_INIT) or MATURITY_INIT))
        print(f"已记下缺口：{mid}")
        return 0
    if action == "age":
        r = age(bump=float(getattr(args, "bump", 0.05) or 0.05),
                min_days=int(getattr(args, "min_days", 7) or 7),
                dry_run=bool(getattr(args, "dry_run", False)))
        print(f"成熟度更新 {r['aged']} 条" + ("（干跑）" if r["dry_run"] else ""))
        for it in r["items"][:8]:
            print(f"   {it['id']} {it['from']} → {it['to']}")
        return 0
    if action == "surface":
        rows = surface(float(getattr(args, "threshold", SURFACE_THRESHOLD) or SURFACE_THRESHOLD))
        if not rows:
            print(f"还没有成熟到 {SURFACE_THRESHOLD:.0%} 的缺口。")
            return 0
        print("这些坑，现在的你也许能重新走：")
        for line in render(rows):
            print(line)
        return 0
    if action == "close":
        ok = close(args.id, how=getattr(args, "how", "") or "")
        print("已关闭" if ok else "没找到这个缺口")
        return 0 if ok else 1
    for line in render(list_gaps()):
        print(line)
    return 0