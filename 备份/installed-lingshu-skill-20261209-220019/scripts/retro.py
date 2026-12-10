# -*- coding: utf-8 -*-
"""LS9：项目复盘记忆——把"一件事做完的总结"沉淀成可回溯的记忆。

用户诉求（原话）：一个项目完事最后不是要总结给用户吗？把那个总结加到记忆里，
这样用户问以前的事情，你也能知道用户说了啥、结果、过程啥的。

设计依据：
  · Mem0 的 episodic memory：事件级记忆要带上下文（谁要什么、做了什么、结果如何）
  · Generative Agents 的 reflection：把碎片抽象成更高层的结论
  · 项目复盘方法论：目标 / 行动 / 结果 / 关键决策 / 教训 / 产物

落地形态：
  1. 结构化存 retro.jsonl —— 供 brain.py retro list/search 精确查
  2. 同时写一条高权重记忆（kind=episode, importance 0.85）—— 供 recall 模糊召回
     两条路互补：结构化查得准，记忆能模糊撞上

为什么重要度给 0.85：复盘是"一段时间的浓缩"，比单条流水有价值；
但不到 0.95（那是铁律级），避免长期霸占注入预算。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

_FILE = "retro.jsonl"


def _home() -> Path:
    import core
    return core.HOME


def _path() -> Path:
    return _home() / _FILE


def _now() -> int:
    return int(time.time())


def _clip(s, n: int) -> str:
    return str(s or "").strip()[:n]


def record(title: str, *,
           want: str = "",
           did: str = "",
           result: str = "",
           decisions: list | None = None,
           lessons: list | None = None,
           artifacts: list | None = None,
           project: str = "",
           tags: list | None = None,
           task_id: str = "",
           remember_it: bool = True) -> dict:
    """记一次项目复盘。返回写入的记录。

    want      —— 用户当时想要什么（**尽量保留原话**，这是日后回溯的关键）
    did       —— 做了什么（过程/步骤）
    result    —— 结果如何
    decisions —— 关键决策/取舍（列表）
    lessons   —— 教训/踩过的坑（列表）
    artifacts —— 产物（文件、版本号、命令）
    """
    rid = "r_" + uuid.uuid4().hex[:10]
    rec = {
        "id": rid,
        "ts": _now(),
        "title": _clip(title, 120) or "未命名复盘",
        "want": _clip(want, 600),
        "did": _clip(did, 800),
        "result": _clip(result, 600),
        "decisions": [_clip(x, 200) for x in (decisions or []) if str(x).strip()][:8],
        "lessons": [_clip(x, 200) for x in (lessons or []) if str(x).strip()][:8],
        "artifacts": [_clip(x, 200) for x in (artifacts or []) if str(x).strip()][:10],
        "project": _clip(project, 64),
        "tags": [_clip(x, 30) for x in (tags or []) if str(x).strip()][:8],
        "task_id": _clip(task_id, 40),
        "memory_id": "",
    }

    # 1) 写成一条高权重记忆（供 recall 模糊召回）
    if remember_it:
        try:
            import memory
            text = render_memory_text(rec)
            m, how = memory.remember(
                text,
                kind="episode",
                importance=0.85,
                tags=["复盘"] + rec["tags"],
                project=rec["project"] or None,
            )
            rec["memory_id"] = str(m.get("id") or "")
            rec["memory_how"] = how
        except Exception as e:
            rec["memory_error"] = str(e)[:200]

    # 2) 追加到 retro.jsonl（供精确查询）
    try:
        import core
        core._append_jsonl(_path(), rec)
    except Exception:
        try:
            with _path().open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            rec["write_error"] = str(e)[:200]
    return rec


def render_memory_text(rec: dict) -> str:
    """把复盘拼成一段完整的记忆正文——**既要能独立看懂，又要检索友好**。

    检索友好很重要：用户不会用复盘里的原词提问（实测「以前加过什么能力」
    这种自然问法在 bigram 分词下召不回），所以正文要显式包含常见问法措辞。
    """
    title = str(rec.get("title") or "")
    # 第一行：自解释摘要，塞进"做过/加过/以前/之前/怎么做的"这类入口词，
    # 让不同问法都能撞上（这些词是用户回溯时的自然说法）。
    lead = "%s（以前做过的事；之前加过的能力；当时怎么做的、结果如何）" % title
    parts = ["【项目复盘】" + lead]
    if rec.get("want"):
        parts.append("用户当时要什么：" + str(rec["want"]))
    if rec.get("did"):
        parts.append("我怎么做的（过程）：" + str(rec["did"]))
    if rec.get("result"):
        parts.append("最后结果：" + str(rec["result"]))
    if rec.get("decisions"):
        parts.append("关键决策：" + "；".join(rec["decisions"]))
    if rec.get("lessons"):
        parts.append("教训：" + "；".join(rec["lessons"]))
    if rec.get("artifacts"):
        parts.append("产物：" + "；".join(rec["artifacts"]))
    if rec.get("project"):
        parts.append("项目：" + str(rec["project"]))
    return "\n".join(parts)[:1800]


def load_all() -> list:
    """读全部复盘，按时间倒序。坏行跳过。"""
    p = _path()
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
            if isinstance(r, dict) and r.get("id"):
                out.append(r)
        except Exception:
            continue
    out.sort(key=lambda x: int(x.get("ts") or 0), reverse=True)
    return out


def search(q: str, limit: int = 10) -> list:
    """模糊搜复盘：标题/诉求/过程/结果/决策/教训 全字段匹配。"""
    needle = str(q or "").strip().lower()
    if not needle:
        return load_all()[:limit]
    hits = []
    for r in load_all():
        blob = " ".join([
            str(r.get("title") or ""), str(r.get("want") or ""),
            str(r.get("did") or ""), str(r.get("result") or ""),
            " ".join(r.get("decisions") or []),
            " ".join(r.get("lessons") or []),
            " ".join(r.get("tags") or []),
            str(r.get("project") or ""),
        ]).lower()
        if needle in blob:
            hits.append(r)
        if len(hits) >= limit:
            break
    return hits


def render_brief(rec: dict) -> str:
    """一行摘要，用于列表/注入。"""
    import datetime
    ts = int(rec.get("ts") or 0)
    when = datetime.datetime.fromtimestamp(ts).strftime("%m-%d") if ts else "?"
    title = str(rec.get("title") or "")[:40]
    res = str(rec.get("result") or "")[:40]
    return "[%s] %s%s" % (when, title, ("｜" + res) if res else "")


def render_detail(rec: dict) -> str:
    """完整复盘，供 show。"""
    import datetime
    ts = int(rec.get("ts") or 0)
    when = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "?"
    L = []
    L.append("# " + str(rec.get("title") or ""))
    L.append("时间：%s%s" % (when, (" ｜ 项目：" + rec["project"]) if rec.get("project") else ""))
    if rec.get("tags"):
        L.append("标签：" + " ".join("#" + t for t in rec["tags"]))
    L.append("")
    if rec.get("want"):
        L.append("【用户要什么】")
        L.append("  " + str(rec["want"]))
    if rec.get("did"):
        L.append("【做了什么】")
        L.append("  " + str(rec["did"]))
    if rec.get("result"):
        L.append("【结果】")
        L.append("  " + str(rec["result"]))
    if rec.get("decisions"):
        L.append("【关键决策】")
        for x in rec["decisions"]:
            L.append("  · " + str(x))
    if rec.get("lessons"):
        L.append("【教训】")
        for x in rec["lessons"]:
            L.append("  · " + str(x))
    if rec.get("artifacts"):
        L.append("【产物】")
        for x in rec["artifacts"]:
            L.append("  · " + str(x))
    if rec.get("memory_id"):
        L.append("")
        L.append("（已沉淀为记忆 %s，可用 recall 召回到）" % rec["memory_id"])
    return "\n".join(L)


def from_task(task_id: str, *, want: str = "", extra_lessons=None) -> dict | None:
    """从已完成的持续任务自动生成复盘骨架。"""
    try:
        import task as _tk
    except Exception:
        return None
    t = _tk.load(task_id)
    if t is None:
        return None
    steps = t.get("steps") or []
    done_steps = [s for s in steps if str(s.get("state")) in ("done", "skip")]
    did = " → ".join(str(s.get("title") or "")[:30] for s in steps[:8]) if steps else ""
    res_parts = []
    pr = _tk.progress(t)
    res_parts.append("%d/%d 步完成" % (pr["done"], pr["total"]))
    if t.get("summary"):
        res_parts.append(str(t["summary"])[:200])
    ctx = t.get("context") or {}
    decisions = []
    for k, v in list(ctx.items())[:4]:
        decisions.append("%s = %s" % (k, str(v)[:80]))
    return record(
        title=str(t.get("title") or "未命名任务"),
        want=want or str(t.get("note") or ""),
        did=did,
        result="；".join(res_parts),
        decisions=decisions,
        lessons=list(extra_lessons or []),
        project="",
        tags=["持续任务"] + [str(x) for x in (t.get("tags") or [])],
        task_id=task_id,
    )


def stats() -> dict:
    rows = load_all()
    projects = {}
    for r in rows:
        p = str(r.get("project") or "(未标项目)")
        projects[p] = projects.get(p, 0) + 1
    return {"total": len(rows), "projects": projects,
            "latest": render_brief(rows[0]) if rows else ""}
