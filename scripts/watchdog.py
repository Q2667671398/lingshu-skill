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
# ENV-02：面板存活探测的连续失败计数（落盘，跨进程有效）
PANEL_FAILS = ".panel-probe-fails.json"
PANEL_FAIL_ALERT_AT = 3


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


def _ping_panel_quick(timeout: float = 1.0):
    """探本机面板 /api/ping（免鉴权）。返回端口或 None。复用 cli 的口径。"""
    try:
        from cli import _ping_panel
        return _ping_panel(timeout=timeout)
    except Exception:
        return None


def check_panel(max_fails: int = PANEL_FAIL_ALERT_AT) -> dict:
    """ENV-02：面板端口存活检查。连续 N 次失败才告警，成功即清零。

    为什么不去每次告警：面板关掉（用户主动退出）是常态，一次探测失败无意义；
    连续 3 次才说明"该开着却掉了"。计数落盘，跨进程有效。
    """
    import json as _json
    p = Path(core.HOME) / PANEL_FAILS
    try:
        st = _json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except Exception:
        st = {}
    port = _ping_panel_quick()
    if port:
        if int(st.get("fails") or 0) != 0:
            try:
                p.write_text('{"fails": 0}\n', encoding="utf-8")
            except OSError:
                pass
        return {"alive": True, "port": port, "fails": 0, "alerted": False}
    fails = int(st.get("fails") or 0) + 1
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps({"fails": fails, "ts": int(time.time())}) + "\n",
                     encoding="utf-8")
    except OSError:
        pass
    alerted = False
    if fails >= max_fails:
        alerted = True
        try:
            import failures
            failures.record("panel.down",
                            f"面板连续 {fails} 次探测无响应（127.0.0.1 无 /api/ping）",
                            ctx={"fails": fails})
        except Exception:
            try:
                core.log_event("watchdog", f"面板连续 {fails} 次无响应",
                               level="warn")
            except Exception:
                pass
    return {"alive": False, "port": None, "fails": fails, "alerted": alerted}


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
    panel = None
    if getattr(args, "panel", False):
        panel = check_panel(int(getattr(args, "panel_max_fails", PANEL_FAIL_ALERT_AT) or PANEL_FAIL_ALERT_AT))
        d = dict(d, panel=panel)
    if getattr(args, "json", False):
        print(json.dumps(d, ensure_ascii=False, indent=2))
    else:
        for line in render(d):
            print(line)
        if panel is not None:
            if panel.get("alive"):
                print(f"面板：存活（端口 {panel['port']}）")
            else:
                print(f"面板：无响应（连续 {panel['fails']} 次）"
                      + ("　→ 已记录告警" if panel.get("alerted") else ""))
    if d["state"] == "fresh":
        # ENV-02：面板连续失败达阈值时，即使宿主心跳正常也返回非零（给外部调度器）
        if panel is not None and not panel.get("alive") and panel.get("alerted"):
            return 2
        return 0
    if d["state"] == "stale" and getattr(args, "check", False):
        alert(d)
        return 2
    return 3 if d["state"] == "missing" else 2
