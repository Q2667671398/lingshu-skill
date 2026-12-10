# -*- coding: utf-8 -*-
"""LS3-TASKRUN：持续任务检查点——让长任务中断后能自动续跑。

解决什么问题：
    agent 干长活时最怕两件事——上下文被压缩、或会话被打断。活干到一半，
    「刚才做到哪、还剩什么」全丢了，只能从头再来或凭记忆瞎猜。

怎么做：
    - 任务开始时 `taskrun start "标题"` 落一个检查点；
    - 干过程中 `taskrun checkpoint "进展"` 追加进度；
    - 中断后 `taskrun resume` 召回最近一个未完成任务，吐出一份「续跑简报」：
      做了什么 / 还剩什么 / 下一步。把这段贴回对话即可无缝续上。
    - 干完 `taskrun done`。

设计取舍：
    - 只依赖 core（拿 HOME 和 JSONL 读写），不碰 memory/brain 重依赖链，
      启动快、也不会踩 cli.py 的隐式全局坑。
    - 检查点存 HOME/_taskrun.jsonl，纯 JSONL、人类可读、可手工修。
    - resume 默认只吐文本（LLM 友好），不吐结构。

用法：
    python taskrun.py start "重构 recall 打分"
    python taskrun.py checkpoint "改完 relevance 权重，待回归"
    python taskrun.py resume
    python taskrun.py done
    python taskrun.py list
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import core


def _store() -> Path:
    core.ensure_home()
    return Path(core.HOME) / "_taskrun.jsonl"


def _now() -> float:
    return time.time()


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(ts))
    except Exception:  # noqa: BLE001
        return str(ts)


def _load() -> list:
    p = _store()
    if not p.is_file():
        return []
    try:
        return core.read_jsonl(p)
    except Exception:  # noqa: BLE001
        return []


def _save(rows: list) -> None:
    core.write_jsonl(_store(), rows)


def _find_open(rows: list):
    """最近的未完成任务（status == open），没有则 None。"""
    for r in reversed(rows):
        if r.get("status") == "open":
            return r
    return None


# ---------------------------------------------------------------- 动作

def cmd_start(title: str, detail: str = "") -> int:
    rows = _load()
    # 已有未完成任务时提醒，避免悄悄叠任务
    open_task = _find_open(rows)
    if open_task:
        sys.stderr.write(
            f"[提示] 已有未完成任务「{open_task.get('title')}」(id={open_task.get('id')})。\n"
            "       先 `done` 或 `drop` 它，或直接 `resume` 接着干。\n"
        )
    rec = {
        "id": "t_" + uuid.uuid4().hex[:10],
        "title": title.strip(),
        "detail": (detail or "").strip(),
        "status": "open",            # open / done / dropped
        "created": _now(),
        "updated": _now(),
        "checkpoints": [],           # [{ts, note}]
    }
    rows.append(rec)
    _save(rows)
    print(f"[started] {rec['id']}  「{rec['title']}」")
    if rec["detail"]:
        print(f"          {rec['detail']}")
    return 0


def cmd_checkpoint(note: str, task_id: str = "") -> int:
    rows = _load()
    task = None
    if task_id:
        task = next((r for r in rows if r.get("id") == task_id), None)
    if task is None:
        task = _find_open(rows)
    if task is None:
        print("[XX] 没有未完成任务，先 `start`。")
        return 1
    task.setdefault("checkpoints", []).append({"ts": _now(), "note": note.strip()})
    task["updated"] = _now()
    _save(rows)
    print(f"[checkpoint] {task['id']}  +{note.strip()}")
    return 0


def cmd_done(task_id: str = "") -> int:
    rows = _load()
    task = None
    if task_id:
        task = next((r for r in rows if r.get("id") == task_id), None)
    if task is None:
        task = _find_open(rows)
    if task is None:
        print("[XX] 没有未完成任务。")
        return 1
    task["status"] = "done"
    task["updated"] = _now()
    _save(rows)
    print(f"[done] {task['id']}  「{task.get('title')}」")
    return 0


def cmd_drop(task_id: str = "") -> int:
    """放弃任务（不是完成）。"""
    rows = _load()
    task = None
    if task_id:
        task = next((r for r in rows if r.get("id") == task_id), None)
    if task is None:
        task = _find_open(rows)
    if task is None:
        print("[XX] 没有未完成任务。")
        return 1
    task["status"] = "dropped"
    task["updated"] = _now()
    _save(rows)
    print(f"[dropped] {task['id']}  「{task.get('title')}」")
    return 0


def cmd_resume(task_id: str = "") -> int:
    rows = _load()
    task = None
    if task_id:
        task = next((r for r in rows if r.get("id") == task_id), None)
    if task is None:
        task = _find_open(rows)
    if task is None:
        print("[resume] 没有未完成任务——没有要续跑的活。")
        return 0

    cps = task.get("checkpoints") or []
    title = task.get("title", "")
    detail = task.get("detail", "")
    lines = []
    lines.append(f"【续跑简报】{title}")
    lines.append(f"任务 id: {task.get('id')}   开始: {_fmt_ts(task.get('created', 0))}"
                 f"   最近活动: {_fmt_ts(task.get('updated', 0))}")
    if detail:
        lines.append(f"目标: {detail}")
    lines.append("")
    if cps:
        lines.append(f"已完成进展（{len(cps)} 条）：")
        for c in cps[-10:]:                      # 最多回放最近 10 条，避免刷屏
            lines.append(f"  · {_fmt_ts(c.get('ts', 0))}  {c.get('note', '')}")
    else:
        lines.append("（尚无进展检查点——任务刚开或还没记进度）")
    lines.append("")
    lines.append("↑ 把上面这段贴回对话，即可从中断处接着干，不必从头再来。")
    print("\n".join(lines))
    return 0


def cmd_list() -> int:
    rows = _load()
    if not rows:
        print("（暂无任务记录）")
        return 0
    print(f"{'状态':<8}{'id':<14}{'最近活动':<14}标题")
    for r in reversed(rows):
        status = {"open": "进行中", "done": "已完成", "dropped": "已放弃"}.get(
            r.get("status"), r.get("status", "?"))
        print(f"{status:<8}{r.get('id', ''):<14}{_fmt_ts(r.get('updated', 0)):<14}"
              f"{r.get('title', '')}")
    return 0


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="taskrun", description="持续任务检查点：长任务中断后续跑")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("start", help="开始一个任务")
    s.add_argument("title", help="任务标题")
    s.add_argument("detail", nargs="?", default="", help="目标/背景（可选）")

    c = sub.add_parser("checkpoint", help="记一条进展")
    c.add_argument("note", help="进展说明")
    c.add_argument("--id", dest="task_id", default="", help="指定任务 id（默认最近的 open 任务）")

    r = sub.add_parser("resume", help="续跑简报")
    r.add_argument("--id", dest="task_id", default="")

    d = sub.add_parser("done", help="标记完成")
    d.add_argument("--id", dest="task_id", default="")

    dp = sub.add_parser("drop", help="放弃任务")
    dp.add_argument("--id", dest="task_id", default="")

    sub.add_parser("list", help="列出所有任务")

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    if a.cmd == "start":
        return cmd_start(a.title, a.detail)
    if a.cmd == "checkpoint":
        return cmd_checkpoint(a.note, a.task_id)
    if a.cmd == "resume":
        return cmd_resume(a.task_id)
    if a.cmd == "done":
        return cmd_done(a.task_id)
    if a.cmd == "drop":
        return cmd_drop(a.task_id)
    if a.cmd == "list":
        return cmd_list()
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
