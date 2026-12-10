# -*- coding: utf-8 -*-
"""LS8：持续任务——长任务持久化、检查点、断点续跑。

为什么需要：AI 的上下文会满、进程会被杀、会话会中断。如果任务进度只活在
对话里，一断就全没了。这个模块把任务状态落到磁盘，让任务能跨会话继续。

三层状态（对齐业界实践）：
  · 执行态 steps[]  —— 每一步的 id/状态/结果，决定"下一步做什么"
  · 数据态 context   —— 中间产物（检索结果、结论、待办），决定"做出来对不对"
  · 副作用态 effects[] —— 已经产生的外部动作（写了哪个文件、发了哪条消息），
    用于幂等去重，防止重放时重复执行

设计取舍（故意保持简单）：
  · 不做通用工作流引擎——只服务"AI 自己记着要干什么"这个场景
  · 检查点 = 整份 JSON 快照（几十 KB 量级，无需增量）
  · 幂等靠 effects 里的 action_key 去重
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

_HOME = None


def _home() -> Path:
    """延迟解析数据目录——跟 core.HOME 保持一致，但不 import core（避免循环）。"""
    global _HOME
    if _HOME is not None:
        return _HOME
    import core
    _HOME = core.HOME
    return _HOME


def _tasks_dir() -> Path:
    d = _home() / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now() -> int:
    return int(time.time())


def _safe_name(s: str) -> str:
    """任务名 -> 安全文件名（保留中文，去掉路径分隔与特殊字符）。"""
    out = re.sub(r"[\\/:*?\"<>|\s]+", "-", str(s or "").strip())
    out = out.strip("-")[:60]
    return out or "task"


def _path(tid: str) -> Path:
    return _tasks_dir() / (str(tid) + ".json")


def _write(task: dict) -> dict:
    import core
    core.atomic_json(_path(task["id"]), task)
    return task


# ---------------------------------------------------------------- 基本读写
def load(tid: str) -> dict | None:
    """按 id 读任务。不存在返回 None（不抛）。"""
    p = _path(tid)
    if not p.exists():
        return None
    try:
        got = json.loads(p.read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else None
    except Exception:
        return None


def load_all() -> list:
    """读全部任务，按 updated 倒序。坏文件跳过。"""
    out = []
    for f in _tasks_dir().glob("*.json"):
        try:
            t = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(t, dict) and t.get("id"):
                out.append(t)
        except Exception:
            continue
    out.sort(key=lambda x: int(x.get("updated") or 0), reverse=True)
    return out


def create(title: str, steps: list | None = None, *,
           note: str = "", tags: list | None = None) -> dict:
    """新建一个持续任务。所有检查点从这里开始。

    steps 可以给 [str, ...]（只写标题），也可以给 [dict, ...]（带 id/state）。
    """
    tid = "t_" + uuid.uuid4().hex[:10]
    t = {
        "id": tid,
        "title": str(title or "").strip()[:120] or "未命名任务",
        "note": str(note or "").strip()[:500],
        "tags": [str(x)[:30] for x in (tags or [])][:8],
        "created": _now(),
        "updated": _now(),
        "state": "open",              # open / done / paused
        "steps": [],
        "cursor": 0,                  # 执行态：下一个待做步骤的下标
        "context": {},                # 数据态：中间产物
        "effects": [],                # 副作用态：已产生的外部动作
    }
    for i, s in enumerate(steps or []):
        if isinstance(s, dict):
            t["steps"].append({
                "id": str(s.get("id") or ("s%d" % (i + 1))),
                "title": str(s.get("title") or "").strip()[:200],
                "state": str(s.get("state") or "todo"),
                "result": str(s.get("result") or "")[:500],
            })
        else:
            t["steps"].append({
                "id": "s%d" % (i + 1),
                "title": str(s)[:200],
                "state": "todo",
                "result": "",
            })
    return _write(t)


# ---------------------------------------------------------------- 执行态
def _find_step(task: dict, sid: str):
    for i, s in enumerate(task.get("steps") or []):
        if str(s.get("id")) == str(sid):
            return i, s
    return -1, None


def next_step(task: dict) -> dict | None:
    """返回下一个待做步骤（跳过 done/skip）。没有则 None。"""
    for s in (task.get("steps") or []):
        if str(s.get("state") or "todo") in ("todo", "doing", "blocked"):
            return s
    return None


def mark(task_id: str, step_id: str, state: str, result: str = "") -> dict | None:
    """标记某步状态。state: todo/doing/done/skip/blocked"""
    t = load(task_id)
    if t is None:
        return None
    idx, s = _find_step(t, step_id)
    if s is None:
        return None
    ok_states = ("todo", "doing", "done", "skip", "blocked")
    st = str(state or "").lower()
    if st not in ok_states:
        raise ValueError("步骤状态只能是 %s，收到 %r" % ("/".join(ok_states), state))
    s["state"] = st
    if result:
        s["result"] = str(result)[:500]
    # 推进 cursor 到第一个未完成步骤
    t["cursor"] = 0
    for i, x in enumerate(t.get("steps") or []):
        if str(x.get("state") or "todo") not in ("done", "skip"):
            t["cursor"] = i
            break
    else:
        t["cursor"] = len(t.get("steps") or [])
    t["updated"] = _now()
    return _write(t)


def add_step(task_id: str, title: str) -> dict | None:
    """任务中途加一步（很常见：做着做着发现还得补一件事）。"""
    t = load(task_id)
    if t is None:
        return None
    steps = t.setdefault("steps", [])
    steps.append({"id": "s%d" % (len(steps) + 1),
                  "title": str(title or "")[:200],
                  "state": "todo", "result": ""})
    t["updated"] = _now()
    return _write(t)


# ---------------------------------------------------------------- 数据态
def set_context(task_id: str, key: str, value) -> dict | None:
    """写一条中间产物。这就是"数据态"——重算很贵、或外部不可复现的东西存这里。"""
    t = load(task_id)
    if t is None:
        return None
    ctx = t.setdefault("context", {})
    # 限制体积，防止把整篇文档塞进来
    if isinstance(value, str):
        ctx[str(key)[:60]] = value[:4000]
    else:
        try:
            s = json.dumps(value, ensure_ascii=False)
            ctx[str(key)[:60]] = s[:4000]
        except Exception:
            ctx[str(key)[:60]] = str(value)[:4000]
    t["updated"] = _now()
    return _write(t)


def get_context(task_id: str, key: str, default=None):
    t = load(task_id)
    if t is None:
        return default
    return (t.get("context") or {}).get(str(key), default)


# ---------------------------------------------------------------- 副作用态（幂等）
def done_effect(task_id: str, action_key: str) -> bool:
    """这个外部动作是不是已经做过了（幂等检查）。"""
    t = load(task_id)
    if t is None:
        return False
    k = str(action_key)
    return any(str(e.get("key")) == k for e in (t.get("effects") or []))


def mark_effect(task_id: str, action_key: str, detail: str = "") -> dict | None:
    """记一次外部动作，防止重放时重复执行。"""
    t = load(task_id)
    if t is None:
        return None
    eff = t.setdefault("effects", [])
    if any(str(e.get("key")) == str(action_key) for e in eff):
        return t
    eff.append({"key": str(action_key)[:200],
                "detail": str(detail)[:300],
                "at": _now()})
    t["updated"] = _now()
    return _write(t)


def once(task_id: str, action_key: str, fn) -> tuple:
    """幂等执行：已经做过就跳过，没做过就执行并记账。

    返回 (是否真的执行了, 返回值)。这是断点续跑防重复的关键工具。
    """
    if done_effect(task_id, action_key):
        return False, None
    val = fn()
    mark_effect(task_id, action_key, str(val)[:200] if val is not None else "")
    return True, val


# ---------------------------------------------------------------- 生命周期
def finish(task_id: str, summary: str = "") -> dict | None:
    """任务完成。summary 会被记进 note，方便日后回溯。"""
    t = load(task_id)
    if t is None:
        return None
    t["state"] = "done"
    t["finished"] = _now()
    t["updated"] = _now()
    if summary:
        t["summary"] = str(summary)[:1000]
    return _write(t)


def pause(task_id: str, why: str = "") -> dict | None:
    t = load(task_id)
    if t is None:
        return None
    t["state"] = "paused"
    t["paused_why"] = str(why)[:300]
    t["updated"] = _now()
    return _write(t)


def resume(task_id: str) -> dict | None:
    t = load(task_id)
    if t is None:
        return None
    t["state"] = "open"
    t.pop("paused_why", None)
    t["updated"] = _now()
    return _write(t)


def progress(task: dict) -> dict:
    """算进度：总数 / 完成数 / 百分比 / 下一步。"""
    steps = task.get("steps") or []
    total = len(steps)
    done = sum(1 for s in steps if str(s.get("state")) in ("done", "skip"))
    nxt = next_step(task)
    return {
        "total": total,
        "done": done,
        "pct": round(done / total * 100) if total else 0,
        "next": (nxt or {}).get("title", "") if nxt else "",
        "next_id": (nxt or {}).get("id", "") if nxt else "",
    }


def render_brief(task: dict, max_steps: int = 6) -> str:
    """给注入用的一行摘要（不铺满上下文）。"""
    pr = progress(task)
    t = str(task.get("title") or "")[:40]
    if task.get("state") == "done":
        return "[已完成] %s（%d/%d 步）" % (t, pr["done"], pr["total"])
    bits = ["[进行中] %s（%d/%d，%d%%）" % (t, pr["done"], pr["total"], pr["pct"])]
    if pr["next"]:
        bits.append("下一步：" + pr["next"][:40])
    return " ｜ ".join(bits)


def render_detail(task: dict, max_steps: int = 10) -> str:
    """详细视图：步骤清单 + 未完成标亮。"""
    lines = ["# %s" % task.get("title")]
    if task.get("note"):
        lines.append(task["note"])
    lines.append("")
    pr = progress(task)
    lines.append("进度：%d/%d（%d%%）｜状态：%s" % (
        pr["done"], pr["total"], pr["pct"], task.get("state")))
    lines.append("")
    for i, s in enumerate((task.get("steps") or [])[:max_steps]):
        st = str(s.get("state") or "todo")
        mark_ch = {"done": "x", "skip": "-", "doing": ">", "blocked": "!"}.get(st, " ")
        lines.append(" [%s] %s. %s" % (mark_ch, i + 1, str(s.get("title"))[:80]))
        if s.get("result"):
            lines.append("       -> " + str(s["result"])[:100])
    if len(task.get("steps") or []) > max_steps:
        lines.append(" ...（还有 %d 步）" % (len(task["steps"]) - max_steps))
    ctx = task.get("context") or {}
    if ctx:
        lines.append("")
        lines.append("中间产物：")
        for k, v in list(ctx.items())[:5]:
            lines.append("  · %s = %s" % (k, str(v)[:60]))
    return "\n".join(lines)


def stats() -> dict:
    """全局统计：多少进行中、多少已完成。"""
    all_t = load_all()
    open_n = sum(1 for t in all_t if t.get("state") == "open")
    done_n = sum(1 for t in all_t if t.get("state") == "done")
    paused_n = sum(1 for t in all_t if t.get("state") == "paused")
    return {"total": len(all_t), "open": open_n, "done": done_n, "paused": paused_n}


def sweep_done(keep_days: int = 30) -> int:
    """把很久以前完成的任务归档（不删，移到 tasks/archive/）。"""
    import core
    cutoff = _now() - keep_days * 86400
    arch = _tasks_dir() / "archive"
    moved = 0
    for t in load_all():
        if t.get("state") != "done":
            continue
        if int(t.get("finished") or t.get("updated") or 0) > cutoff:
            continue
        arch.mkdir(parents=True, exist_ok=True)
        src = _path(t["id"])
        try:
            src.replace(arch / src.name)
            moved += 1
        except OSError:
            pass
    return moved
