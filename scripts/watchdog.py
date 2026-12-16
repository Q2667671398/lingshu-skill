#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 · 宿主看门狗（B5）

问题：灵枢的定时任务（做梦/备份/体检）全都跑在**宿主进程**里，宿主挂掉时
它们一起死，而且没有任何声音——v3.53 就出现过"插件装着但全停 6 小时，
doctor 仍然全绿"。

分工：
  · 插件侧（lingshu-cron）每回合写一次 `.host-heartbeat.json`；
  · 本模块只负责**判断宿主是否还活着**：心跳过期就记一条失败事件并返回非零。
  · **只告警，绝不尝试自启**——自启很容易变成两个进程互相打架。

用法：
    python scripts/brain.py watchdog             # 看一眼
    python scripts/brain.py watchdog --check     # 给外部调度器用：不新鲜返回非零
    python scripts/brain.py watchdog --max-age-min 10

挂 Windows 任务计划的示例（每 2 分钟一次）：
    schtasks /create /tn "灵枢看门狗" /sc minute /mo 2 /tr ^
      "D:\\ServBay\\packages\\python\\current\\python.exe <仓库>\\scripts\\brain.py watchdog --check"
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import core

HEARTBEAT = ".host-heartbeat.json"
DEFAULT_MAX_AGE_MIN = 10


def path() -> Path:
    return Path(core.HOME) / HEARTBEAT


def load() -> dict | None:
    try:
        p = path()
        if not p.is_file():
            return None
        d = json.loads(p.read_text(encoding="utf-8", errors="replace") or "null")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def check(max_age_min: int = DEFAULT_MAX_AGE_MIN) -> dict:
    """返回 {state, ok, age_sec, ts, pid, max_age_min}。

    state: fresh（新鲜）/ stale（过期）/ missing（从未收到）。
    """
    hb = load()
    now = int(time.time())
    if not hb:
        return {"state": "missing", "ok": False, "age_sec": None,
                "ts": None, "pid": None, "max_age_min": max_age_min}
    try:
        ts = int(hb.get("ts") or 0)
    except Exception:
        ts = 0
    age = now - ts if ts else None
    fresh = age is not None and age <= max_age_min * 60
    return {"state": "fresh" if fresh else "stale", "ok": fresh, "age_sec": age,
            "ts": ts, "pid": hb.get("pid"), "max_age_min": max_age_min}


def alert(d: dict) -> None:
    """记一条可聚合的失败事件（不是每 2 分钟刷一行日志）。"""
    try:
        import failures
        failures.record("watchdog.stale",
                        f"宿主心跳 {d.get('age_sec')} 秒未更新（阈值 {d.get('max_age_min')} 分钟）",
                        ctx={"pid": d.get("pid")})
    except Exception as _e:
        core.log_event("watchdog", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass


def render(d: dict) -> list[str]:
    st = d.get("state")
    mx = d.get("max_age_min")
    if st == "missing":
        return [f"宿主心跳：从未收到（{path().name} 不存在）",
                "  插件可能没装、没跑，或还没升级到带心跳的版本。"]
    age = d.get("age_sec") or 0
    mins = age / 60
    head = (f"宿主心跳：{'新鲜' if st == 'fresh' else '**过期**'}"
            f"（{mins:.1f} 分钟前，pid {d.get('pid')}，阈值 {mx} 分钟）")
    out = [head]
    if st != "fresh":
        out.append("  宿主可能已掉线：定时任务不会自己恢复；重启 APP/插件后心跳会恢复。")
    return out


def run(args) -> int:
    max_age = int(getattr(args, "max_age_min", DEFAULT_MAX_AGE_MIN) or DEFAULT_MAX_AGE_MIN)
    d = check(max_age)
    if getattr(args, "json", False):
        print(json.dumps(d, ensure_ascii=False, indent=2))
    else:
        for line in render(d):
            print(line)
    if d["state"] == "fresh":
        return 0
    if d["state"] == "stale" and getattr(args, "check", False):
        alert(d)
        return 2
    return 3 if d["state"] == "missing" else 2
