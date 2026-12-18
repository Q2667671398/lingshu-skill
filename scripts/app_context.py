#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 · APP 实时上下文视图（v5.34，替代插件快照方案）

为什么换：原来靠插件在 agent/pre-step 抓 decision.messages 写快照，必须先
重载插件才生效，而且只能看到"那一刻"。APP 宿主本身把**整场会话的事件流**
实时落盘到：

    ~/.app/sessions/<项目目录>/<session-id>/session.v4.jsonl.zstd

本模块直接读它——不用插件、不用重载、随事件实时更新，而且字段比快照全
（system/user/assistant/tool、注入、错误、重试、审批、目标、todo）。

    brain.py context status [--session ID]   实时水位 + 构成 + 健康（一屏）
    brain.py context messages [--role R]     重建出的实时消息列表
    brain.py context tools                   工具调用/失败统计
    brain.py context errors                  本次会话的错误 / 重试 / 失败工具
    brain.py context plan                    建议折叠区间（只建议，不动手）
    brain.py context sessions                列出所有会话（最近的在前）

只读：本模块绝不写会话文件、不改注入、不动任何消息。
"""
from __future__ import annotations

import glob
import json
import os
import time
from pathlib import Path

import core

APP_HOME = Path.home() / ".dsh"
SESSIONS_ROOT = APP_HOME / "sessions"
WORKSPACE_INDEX = APP_HOME / "storages" / "workspace.json"
SESSION_FILE = "session.v4.jsonl.zstd"
PRESSURE = ".context-pressure.json"
FOLDS = "context-folds.json"

FOLD_MIN_RUN = 4      # 连续可折叠 >=4 条才算一段
KEEP_RECENT = 6       # 末尾这几条不建议折叠
MSG_CAP = 600         # messages 命令默认最多列多少条

# LS3-244：多会话并行的判定窗口（秒）。
# 实测有 4 个会话在 20 秒内同时活跃（多窗口 + 子智能体），它们的
# session.v4.jsonl.zstd 的 mtime 只差几秒——此时"按 mtime 取最新"**分不出**
# 用户正在说的那个，只能承认"会话未知"，不许拿别人的数字冒充。
AMBIGUOUS_WINDOW_SEC = 90

# 已知的「宿主/灵枢自己注入」来源：摘对话时要剔掉，否则人格块会被当成用户原话。
INJECTED_KINDS = {
    "skill-invocation", "time-context", "runtime-context", "skill-catalog",
    "goal", "user-approval", "tool-jobs",
}


# ---------------------------------------------------------------- 定位会话

def _load_json(path: Path):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8", errors="replace") or "null")
    except Exception as _e:
        core.log_event("app_context", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
        pass
    return None


def _encode_part(part: str) -> str:
    """APP 的目录名转义：ASCII 保留字母数字与 ._-，其余 ASCII 变 '-'，非 ASCII 变 ~XXXX。

    实测 `E:\\<用户名>\\文档\\程序` → `--E-~4E01~539A~540C-~6587~6863-~7A0B~5E8F--`。
    """
    out = []
    for ch in part:
        if ch.isascii() and (ch.isalnum() or ch in "._-"):
            out.append(ch)
        elif ch.isascii():
            out.append("-")
        else:
            out.append("~%04X" % ord(ch))
    return "".join(out)


def session_dir_name(cwd: str) -> str:
    """把工作目录路径编码成 APP 的会话项目目录名（不依赖列目录，可直连）。"""
    p = Path(cwd)
    parts = [p.drive.rstrip(":")] + list(p.parts[1:])
    return "--" + "-".join(_encode_part(x) for x in parts if x) + "--"


def _workdir(cwd: str | None = None) -> str:
    """当前「工作区」目录：显式参数 > 启动时记下的 cwd > 进程 cwd。

    v6.42：面板启动后会把 cwd 切到数据目录（为了不再锁住技能目录），
    所以这里不能再直接信 os.getcwd()——否则面板里的水位会去数据目录下
    找会话、一个都找不到。LINGSHU_STARTUP_CWD 是切换前由 panel_server 记下的。
    """
    return cwd or os.environ.get("LINGSHU_STARTUP_CWD") or os.getcwd()


def _constructed_session(cwd: str | None, session_id: str) -> Path | None:
    """不走列目录，直接按编码规则拼出会话文件路径。"""
    if not session_id:
        return None
    base = _workdir(cwd)
    cand = SESSIONS_ROOT / session_dir_name(base) / session_id / SESSION_FILE
    return cand if cand.is_file() else None


def _find_workspace(cwd: str | None = None):
    """找包含当前目录的工作区条目（取最长前缀）。返回 (path, sessionIds) 或 (None, [])。"""
    idx = _load_json(WORKSPACE_INDEX)
    if not isinstance(idx, dict):
        return None, []
    ws = ((idx.get("tables") or {}).get("workspaces") or {})
    if not isinstance(ws, dict):
        return None, []
    want = os.path.normcase(os.path.abspath(_workdir(cwd)))

    def _norm(p: str) -> str:
        return os.path.normcase(os.path.abspath(p))

    best, best_len = None, -1
    for _wid, w in ws.items():
        if not isinstance(w, dict):
            continue
        p = w.get("path")
        if not isinstance(p, str) or not p:
            continue
        try:
            wp = _norm(p)
        except Exception as _e:
            core.log_event("app_context", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
        if want == wp or want.startswith(wp + os.sep):
            if len(wp) > best_len:
                best, best_len = w, len(wp)
    if best is None:
        return None, []
    ids = best.get("sessionIds")
    return best.get("path"), ([str(x) for x in ids] if isinstance(ids, list) else [])


def _workspace_session_ids(cwd: str | None = None) -> list[str]:
    return _find_workspace(cwd)[1]


def _glob_session(session_id: str) -> Path | None:
    if not session_id:
        return None
    hits = glob.glob(str(SESSIONS_ROOT / "*" / session_id / SESSION_FILE))
    return Path(hits[0]) if hits else None


def list_sessions() -> list[dict]:
    """所有会话，按文件 mtime 倒序。"""
    out = []
    for p in glob.glob(str(SESSIONS_ROOT / "*" / "*" / SESSION_FILE)):
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({
            "session": Path(p).parent.name,
            "project": Path(p).parent.parent.name,
            "path": p,
            "mtime": int(st.st_mtime),
            "bytes": st.st_size,
        })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _env_session_id() -> str:
    """宿主注入的当前会话 id（唯一权威来源）。非 DSH 宿主进程/子智能体取不到 → ''。"""
    return (os.environ.get("DSH_SESSION_ID") or "").strip()


def _session_id_of(path: Path | str) -> str:
    """会话文件路径 → 会话 id（目录名 session-<id> 去掉前缀）。"""
    name = Path(path).parent.name or ""
    return name[len("session-"):] if name.startswith("session-") else name


def session_candidates(cwd: str | None = None) -> list[dict]:
    """候选会话文件（按 mtime 倒序），带 age_sec。

    工作区已知就只列该工作区的会话；工作区里一个文件都没有时，才退到全局列表。
    """
    out: list[dict] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = str(p)
            if key in seen:
                return
            seen.add(key)
            st = os.stat(key)
        except OSError:
            return
        out.append({
            "session": _session_id_of(p),
            "path": str(p),
            "mtime": int(st.st_mtime),
            "age_sec": max(0, int(time.time() - st.st_mtime)),
            "bytes": st.st_size,
        })

    ws_path, ids = _find_workspace(cwd)
    base = ws_path or _workdir(cwd)
    for sid in ids:
        p = _constructed_session(base, sid) or _glob_session(sid)
        if p:
            _add(p)
    # 直接枚举项目目录：workspace.json 的 sessionIds 未必及时收录**刚开的新会话**
    # （实测当前会话就不在名单里），只认名单会漏掉"正在说的那个"。
    try:
        for h in glob.glob(str(SESSIONS_ROOT / session_dir_name(base) / "*" / SESSION_FILE)):
            _add(Path(h))
    except OSError:
        pass
    if not out:
        for r in list_sessions():
            _add(Path(r["path"]))
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def resolve_session(session: str | None = None, cwd: str | None = None) -> dict:
    """定位会话并**如实报告不确定性**（LS3-244）。

    返回：
      path          Path | None       选中的会话文件（ambiguous 时可能为 None）
      session_id    str               会话 id
      source        str               explicit|env|workspace-active|workspace-newest|fuzzy|none
      authoritative bool              是否来自权威来源（显式 --session 或 DSH_SESSION_ID）
      ambiguous     bool              True = 多会话并行、mtime 分不出谁是谁 → 不许猜
      candidates    list[dict]        候选（session/path/mtime/age_sec/bytes），最近在前
      reason        str               一句话说明（给用户看）

    规则：
      · 显式 session / DSH_SESSION_ID → 权威路径，原样保留（v6.42 的既有逻辑）。
      · 取不到 env：窗口内 **>=2 个会话在写** → 判「会话未知」，不选任何一个。
      · 只有 1 个活跃 / 都静默 → 取唯一活跃（或最近写入的那个），并标注来源。
    """
    res: dict = {"path": None, "session_id": "", "source": "none",
                 "authoritative": False, "ambiguous": False,
                 "candidates": [], "reason": ""}

    def _done(p: Path | None, source: str, authoritative: bool = False,
              ambiguous: bool = False, reason: str = "") -> dict:
        if p is not None:
            res["path"] = str(p)
            res["session_id"] = _session_id_of(p)
        res["source"] = source
        res["authoritative"] = authoritative
        res["ambiguous"] = ambiguous
        res["reason"] = reason
        return res

    # 1) 显式 id：先按当前 cwd 拼，再试列目录，最后才模糊匹配
    if session:
        p = _constructed_session(cwd, session) or _glob_session(session)
        if p:
            return _done(p, "explicit", True)
        try:
            hits = glob.glob(str(SESSIONS_ROOT / "*" / f"*{session}*" / SESSION_FILE))
        except OSError:
            hits = []
        paths = [Path(h) for h in hits]
        if len(paths) == 1:
            return _done(paths[0], "fuzzy", True, reason=f"按「{session}」模糊匹配到 1 个会话")
        if len(paths) > 1:
            paths.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            return _done(paths[0], "fuzzy", False, True,
                         reason=f"按「{session}」模糊匹配到 {len(paths)} 个会话，无法确定是哪个")
        return _done(None, "none", reason=f"指定会话「{session}」不存在")

    # 2) 权威来源（v6.42）：宿主注入的当前会话 id。环境变量只属于本进程，零歧义。
    _env_sid = _env_session_id()
    if _env_sid:
        p = _constructed_session(cwd, _env_sid) or _glob_session(_env_sid)
        if p:
            return _done(p, "env", True)
        # env 有值但文件不在（面板常驻进程里 env 可能是上一轮遗留）→ 继续找，但记下原因
        res["reason"] = f"DSH_SESSION_ID={_env_sid} 但找不到对应会话文件"

    # 3) 取不到 env：看候选，多个同时在写就判「会话未知」，绝不按 mtime 猜一个
    cands = session_candidates(cwd)
    res["candidates"] = cands
    if not cands:
        return _done(None, "none", reason=res["reason"] or "没有会话文件")
    active = [c for c in cands if c["age_sec"] <= AMBIGUOUS_WINDOW_SEC]
    if len(active) >= 2:
        names = "、".join(c["session"][:12] for c in active[:5])
        more = f" 等 {len(active)} 个" if len(active) > 5 else ""
        return _done(None, "ambiguous", False, True,
                     reason=(f"未取到 DSH_SESSION_ID，且 {len(active)} 个会话在 {AMBIGUOUS_WINDOW_SEC} 秒内"
                             f"同时活跃（{names}{more}）——按 mtime 分不出哪个是当前会话"))
    if len(active) == 1:
        c = active[0]
        return _done(Path(c["path"]), "workspace-active", False,
                     reason="唯一活跃会话（{} 秒前写入）".format(c["age_sec"]))
    c = cands[0]
    return _done(Path(c["path"]), "workspace-newest", False,
                 reason="无活跃会话，取最近写入的那个（{} 秒前）".format(c["age_sec"]))


# 最近一次 find_session / resolve_session 的判定结果（供需要区分"权威/猜的"的调用方读取）。
_LAST_RESOLUTION: dict | None = None


def last_resolution() -> dict | None:
    """最近一次会话判定结果（含 source / ambiguous / candidates）。"""
    return _LAST_RESOLUTION


def find_session(session: str | None = None, cwd: str | None = None,
                 allow_guess: bool = False) -> Path | None:
    """定位要读的会话文件（只读入口；需要明确判定请用 resolve_session）。

    优先用「编码规则直拼路径」而不列目录——实测 Python 枚举该目录在某些
    环境下会返回空，但按确定路径直接 open 是可靠的。

    LS3-244：取不到 DSH_SESSION_ID 且多会话并行时**不再猜** → 返回 None
    （调用方应转为「会话未知」）；确实需要"随便给一个"的老调用方传 allow_guess=True。
    """
    global _LAST_RESOLUTION
    r = resolve_session(session, cwd)
    _LAST_RESOLUTION = r
    if r["ambiguous"] and not allow_guess:
        return None
    p = r.get("path")
    return Path(p) if p else None


def _read_pressure_for_session(sid: str, max_age_sec: int = 86400) -> dict | None:
    """按会话读它**自己的**压力样本（`.context-pressure-<sid 末40位>.json`），绝不跨会话兜底。

    采集器文件名是 `String(sid).slice(-40)` 归一化后的结果（会带截断残片，如
    `.context-pressure-ion-3953d6f7-...json`），不能按 sid 反推拼名；这里按
    "文件名包含 sid 末 30 位" 匹配。匹配不到返回 None，由调用方决定怎么兜底。
    """
    if not sid:
        return None
    try:
        tail = str(sid)[-30:]
        if not tail:
            return None
        for f in glob.glob(str(core.HOME / ".context-pressure*.json")):
            if tail not in Path(f).name:
                continue
            d = _load_json(Path(f))
            if not isinstance(d, dict) or not d.get("available"):
                continue
            ts = float(d.get("ts") or 0)
            if ts <= 0 or (core.now_ts() - ts) > max_age_sec:
                continue
            if not (float(d.get("pct") or 0) > 0 or float(d.get("pressure_tokens") or 0) > 0):
                continue
            return d
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- 读事件

def read_events(path: Path) -> list[dict]:
    """解压并逐行解析。容忍：文件正在被写（末行可能撕裂）、zstd 被拒。"""
    try:
        import zstandard
    except Exception:
        return []
    try:
        with zstandard.ZstdDecompressor().stream_reader(path.read_bytes()) as r:
            text = r.read().decode("utf-8", errors="replace")
    except Exception:
        # 正在写导致读失败：再试一次
        try:
            time.sleep(0.05)
            with zstandard.ZstdDecompressor().stream_reader(path.read_bytes()) as r:
                text = r.read().decode("utf-8", errors="replace")
        except Exception:
            return []
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            o = json.loads(ln)
        except Exception:
            continue  # 撕裂的末行直接跳过
        if isinstance(o, dict):
            out.append(o)
    return out


def _msg_of(ev: dict) -> dict | None:
    """取出事件里的消息体。

    ⚠ 两种形态都要认（2026-11-28 实测踩过）：
      · assistant/message、tool/result、system/message → data = {turn, step, message:{...}}
      · user/message → **data 本身就是消息**（有 role/content，没有 message 键）
    只认前一种会把**所有用户消息整条丢掉**（症状：摘要里"没读到用户消息"、
    user 计数偏少）。
    """
    d = ev.get("data") or {}
    m = d.get("message")
    if isinstance(m, dict):
        return m
    if isinstance(d.get("role"), str) and "content" in d:
        return d
    return None


def _turn_starts(events: list[dict]) -> list:
    """[(seq, turn)]，按 seq 升序。"""
    starts = []
    for ev in events:
        if ev.get("type") != "turn/start":
            continue
        t = (ev.get("data") or {}).get("turn")
        s = ev.get("seq")
        if isinstance(t, int) and isinstance(s, int):
            starts.append((s, t))
    starts.sort()
    return starts


def _turn_for_seq(starts: list, seq) -> int | None:
    """消息归属哪一轮：取 seq <= 消息 seq 的最后一个 turn/start；
    若消息出现在第一个 turn/start 之前（如首条 inbox 注入），归给紧接着的那一轮。"""
    if not isinstance(seq, int):
        return None
    prev = None
    for s, t in starts:
        if s <= seq:
            prev = t
        else:
            return prev if prev is not None else t
    return prev


def _text_len(m: dict) -> tuple[int, int]:
    """(text 字符, reasoning 字符)。"""
    t = r = 0
    c = m.get("content")
    if isinstance(c, str):
        return len(c), 0
    for part in (c or []):
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            t += len(str(part.get("text") or ""))
        elif part.get("type") == "reasoning":
            r += len(str(part.get("text") or ""))
    return t, r


def _first_text(m: dict, n: int = 80) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c[:n]
    for part in (c or []):
        if isinstance(part, dict) and part.get("type") == "text":
            return str(part.get("text") or "")[:n]
    return ""


def reconstruct_messages(events: list[dict]) -> list[dict]:
    """把事件流重建成消息序列（按 id 去重，保持首次出现顺序）。"""
    seen = {}
    order = []
    def add(seq, m, turn=None, step=None):
        if not isinstance(m, dict):
            return
        mid = m.get("id") or f"seq:{seq}"
        if mid in seen:
            return
        t, r = _text_len(m)
        seen[mid] = {
            "seq": seq,
            "id": mid,
            "role": m.get("role") or "unknown",
            "source": (m.get("source") or {}).get("kind") or "",
            # §54：宿主 compaction 的 checkpoint（summary 替代片段）——已压过，别再压
            "is_checkpoint": ((m.get("source") or {}).get("kind") == "compact-checkpoint"),
            "chars": t,
            "reasoning": r,
            "tool_call_id": m.get("toolCallId") or "",
            "tool_call_ids": [
                str(p.get("id"))
                for p in (m.get("content") or [])
                if isinstance(p, dict) and p.get("type") == "tool-call" and p.get("id")
            ],
            "has_tool_call": any(
                isinstance(p, dict) and p.get("type") == "tool-call"
                for p in (m.get("content") or [])
            ) if not isinstance(m.get("content"), str) else False,
            "is_error": bool(m.get("isError")),
            "turn": turn,
            "step": step,
            "preview": _first_text(m),
        }
        order.append(mid)

    starts = _turn_starts(events)
    for ev in events:
        t = ev.get("type")
        seq = ev.get("seq", 0)
        d = ev.get("data") or {}
        turn, step = d.get("turn"), d.get("step")
        if turn is None:
            # user/message 等不带 turn：按 turn/start 的 seq 推归属
            turn = _turn_for_seq(starts, seq)
        if t in ("system/message", "user/message", "assistant/message", "tool/result"):
            add(seq, _msg_of(ev), turn, step)
        elif t == "agent/inbox/spliced":
            for m in (d.get("inserted") or []):
                add(seq, m, turn, step)
    return [seen[k] for k in order]


def completed_turns(events: list[dict]) -> tuple[set, int]:
    """(已结束的 turn 集合, 最大 turn 号)。未结束的轮（正在进行）绝不折叠。"""
    done, mx = set(), 0
    for ev in events:
        d = ev.get("data") or {}
        t = d.get("turn")
        if isinstance(t, int):
            mx = max(mx, t)
        if ev.get("type") == "turn/end" and isinstance(t, int):
            done.add(t)
    return done, mx


# ---------------------------------------------------------------- 分析

def analyze(path: Path) -> dict:
    events = read_events(path)
    msgs = reconstruct_messages(events)

    by_role, by_source = {}, {}
    text_chars = reasoning_chars = 0
    for m in msgs:
        by_role[m["role"]] = by_role.get(m["role"], 0) + 1
        src = m["source"] or "host"
        by_source[src] = by_source.get(src, 0) + 1
        text_chars += m["chars"]
        reasoning_chars += m["reasoning"]

    tools = {}
    tool_errors = []
    turns = []
    errors = []
    retries = []
    approvals = []
    goals = []
    todos = None
    meta = {}
    context_window = None

    for ev in events:
        t = ev.get("type")
        d = ev.get("data") or {}
        if t == "session":
            meta = {"session": ev.get("id"), "cwd": ev.get("cwd"),
                    "preset": ev.get("agentPreset"), "created": ev.get("createdAt")}
        elif t == "request/context":
            context_window = d.get("contextWindow")
            meta.setdefault("provider", d.get("provider"))
            meta.setdefault("model", d.get("model"))
        elif t == "turn/start":
            turns.append(d.get("turn"))
        elif t == "turn/end":
            reason = d.get("reason") or {}
            if reason.get("kind") == "error":
                err = reason.get("error") or {}
                errors.append({"turn": d.get("turn"), "message": err.get("message"),
                               "code": err.get("code")})
            elif reason.get("kind") and reason.get("kind") != "completed":
                errors.append({"turn": d.get("turn"), "message": f"turn 结束：{reason.get('kind')}",
                               "code": reason.get("kind")})
        elif t == "tool/call":
            name = d.get("name") or "?"
            tools[name] = tools.get(name, 0) + 1
        elif t == "tool/result":
            m = _msg_of(ev) or {}
            if m.get("isError"):
                tool_errors.append({"tool": m.get("source", {}).get("kind"),
                                    "text": _first_text(m, 120)})
        elif t == "llm/retry":
            f = d.get("failure") or {}
            retries.append({"turn": d.get("turn"), "step": d.get("step"),
                            "retry": d.get("retry"), "code": f.get("code"),
                            "message": f.get("message")})
        elif t == "approval/decided":
            approvals.append({"id": d.get("id"), "outcome": d.get("outcome")})
        elif t == "goal/change":
            g = d.get("goal") or {}
            goals.append({"op": d.get("operation"), "id": g.get("id"),
                          "phase": g.get("phase")})
        elif t == "todo/write":
            todos = d.get("todos")

    # v5.68 起采集器按会话隔离写 .context-pressure-<sid>.json，别再只读旧全局文件。
    # 会话 id 必须与上面 find_session 选中的是同一个，否则多会话并行时会读串。
    # 水位样本：与会话选择**同源**——都按文件 mtime 取最新。
    # 为什么不按 sid 拼文件名：采集器用 `String(sid).slice(-40)` 归一化，会在前面留下
    # 截断残片（实测文件名是 `.context-pressure-ion-3953d6f7-....json`），按 sid 反推
    # 根本拼不上；一旦拼错就会落到"取最新"兜底，反而读到别的会话的数字。
    # 多会话并行时，"正在说的那个会话"文件一定在写，mtime 最新即可对齐。
    _sid_full = _session_id_of(path)
    press = _read_pressure_for_session(_sid_full) if _sid_full else None
    _press_matched = press is not None
    if press is None:
        try:
            if hasattr(core, "_load_pressure_sample"):
                # 兜底：本会话样本缺失时取"最新那份"——多会话并行时它可能属于别人，
                # 所以下面用 _press_matched=False 把它标出来，别当成本会话的数字。
                press = core._load_pressure_sample(86400)
        except Exception:
            press = None
    if press is None:
        press = _load_json(core.HOME / PRESSURE) if hasattr(core, "HOME") else None
    press = press if isinstance(press, dict) else {}
    completed, max_turn = completed_turns(events)
    plans = plan_turns(msgs, completed, max_turn)

    # 「宿主口径」与「折叠后口径」并列：APP 的水位是**宿主自己的 tokenMeter**，
    # 它按会话历史算；灵枢的折叠只改**本次请求发出去的 messages**（插件 contextFold 开才生效）。
    # 所以会出现"灵枢压了、APP 显示没降"——把两个数一起给出来，才不至于误判成没生效。
    _eff = simulate_folds(msgs, load_folds())
    _win = (press.get("context_window") or context_window) or 0
    # 折叠后的百分比必须**与真实 pct 同源**，否则两个口径打架：
    #   pct 来自 tokenMeter（provider 真值），而 tokens_after 是"字符/2"的估算。
    #   直接拿估算 tokens 除窗口，会算出比压缩前更大的荒谬值——实测 68.9% 却显示
    #   "折叠后 82.8%（省 28.2%）"。正确做法：用**压缩比**去缩放真值 pct。
    _before_tok = _eff.get("tokens_before") or 0
    _after_tok = _eff.get("tokens_after") or 0
    _real_pct = press.get("pct")
    if _before_tok and _after_tok and isinstance(_real_pct, (int, float)):
        _eff_pct = round(float(_real_pct) * (_after_tok / _before_tok), 1)
    elif _win:
        _eff_pct = round(_after_tok / _win * 100, 1)
    else:
        _eff_pct = None

    return {
        "session_file": str(path),
        "meta": meta,
        "context_window": context_window,
        "pressure": {
            "pct": press.get("pct"),
            "tokens": press.get("pressure_tokens"),
            "window": press.get("context_window") or context_window,
            "source": press.get("source"),
            "age_sec": (int(time.time()) - int(press.get("ts") or 0)) if press.get("ts") else None,
            "matched": _press_matched,
        },
        "totals": {
            "messages": len(msgs),
            "text_chars": text_chars,
            "reasoning_chars": reasoning_chars,
            "by_role": by_role,
            "by_source": by_source,
            "turns": len(turns),
        },
        "tools": tools,
        "tool_errors": tool_errors,
        "errors": errors,
        "retries": retries,
        "approvals": approvals,
        "goals": goals,
        "todos": todos,
        "plan": plans,
        "effective": {
            "tokens_before": _eff["tokens_before"],
            "tokens_after": _eff["tokens_after"],
            "pct": _eff_pct,
            "saved_pct": _eff["saved_pct"],
            "folded_turns": _eff["folded_turns"],
        },
        "_messages": msgs,
        "_events": len(events),
    }


# ---------------------------------------------------------------- 折叠建议

def plan_ranges(msgs: list[dict]) -> list[dict]:
    """建议折叠区间：只挑「纯文本、非工具、非 system」的连续段。

    保守：>=FOLD_MIN_RUN 条；末尾 KEEP_RECENT 条一律保留。
    """
    if not msgs:
        return []
    keep_from = len(msgs) - KEEP_RECENT
    out = []
    cur = []
    def flush():
        if len(cur) >= FOLD_MIN_RUN:
            out.append({
                "from": cur[0]["seq"], "to": cur[-1]["seq"],
                "messages": len(cur),
                "characters": sum(x["chars"] for x in cur),
                "message_ids": [x["id"] for x in cur],
            })
        cur.clear()
    for idx, m in enumerate(msgs):
        ok = (m["role"] in ("user", "assistant")
              and not m["tool_call_id"] and m["chars"] > 0 and idx < keep_from)
        if ok:
            cur.append(m)
        else:
            flush()
    flush()
    return out


# ---------------------------------------------------------------- 折叠账本

def folds_path() -> Path:
    return Path(core.HOME) / FOLDS


def _fold_enabled() -> bool:
    """插件侧 contextFold 是否已打开（决定折叠是否真的作用于请求）。"""
    try:
        cfg = _load_json(Path(core.HOME) / "config.json") or {}
        return bool(cfg.get("contextFold"))
    except Exception:
        return False


def load_folds() -> dict:
    d = _load_json(folds_path())
    if not isinstance(d, dict) or not isinstance(d.get("folds"), list):
        return {"version": 1, "folds": []}
    return d


def fold_economics() -> dict:
    """v6.32.5（LS3-220）：折叠经济性归因报告。

    账本字段是 chars_before / chars_after（不是 saved）——v6.32.5 首版读错字段，
    误报"折叠空转"，实际压缩率 99.3%。这里按真实字段重算，并把最关键的一项
    单独拎出来：**applied 比例**。账本只记"能折多少"，真正替换消息要 contextFold
    开关（默认关），所以"折了 65 次只生效 1 次"才是该看的信号。
    """
    doc = load_folds()
    folds = doc.get("folds") or []
    total = len(folds)
    before = sum(int(f.get("chars_before") or 0) for f in folds)
    after = sum(int(f.get("chars_after") or 0) for f in folds)
    saved = max(0, before - after)
    applied = sum(1 for f in folds if f.get("applied"))
    ratio = round((1 - after / before) * 100, 1) if before else 0.0
    # 最近 7 天
    import time as _t
    cutoff = _t.time() - 7 * 86400
    recent = sum(1 for f in folds if int(f.get("created") or 0) >= cutoff)
    last_ts = int(folds[-1].get("created") or 0) if folds else 0

    if total == 0:
        verdict = "从未折叠（长会话不多时正常）"
    elif applied == 0:
        verdict = ("⚠ 账本记了 %d 轮可折（理论可省 %d 字符 / %.1f%%），"
                   "但**一次都没真正生效**——contextFold 默认关闭；"
                   "确认要省钱就把 config.contextFold 打开" % (total, saved, ratio))
    elif applied < total * 0.5:
        verdict = ("折叠已生效 %d/%d 轮（可省 %.1f%%）——大量轮次只是记账未应用，"
                   "可检查 contextFold 的生效条件" % (applied, total, ratio))
    else:
        verdict = "折叠正常工作：%d/%d 轮已生效，压缩率 %.1f%%" % (applied, total, ratio)

    return {
        "total_folds": total,
        "applied_folds": applied,
        "chars_before": before,
        "chars_after": after,
        "saved_chars": saved,
        "compress_ratio_pct": ratio,
        "recent_7d_folds": recent,
        "last_fold_ts": last_ts,
        "verdict": verdict,
    }


def save_folds(doc: dict) -> None:
    p = folds_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _full_text(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    out = []
    for p in (c or []):
        if isinstance(p, dict) and p.get("type") == "text":
            out.append(str(p.get("text") or ""))
    return "\n".join(out)


def turn_cost(msgs: list[dict], turn: int) -> dict:
    """一整轮的**真实上下文成本**：正文 + 推理，以及条数。

    为什么不能只算对话正文：实测 turn1 的对话正文只有 352 字，而整轮占 4 万字符——
    绝大部分是 reasoning 与工具输出。只按正文报"压缩比"会严重低估真实收益。
    """
    g = [m for m in msgs if m.get("turn") == turn]
    return {
        "messages": len(g),
        "text_chars": sum(m["chars"] for m in g),
        "reasoning_chars": sum(m["reasoning"] for m in g),
        "total_chars": sum(m["chars"] + m["reasoning"] for m in g),
        "tool_results": sum(1 for m in g if m.get("tool_call_id")),
    }


def turn_tool_digest(events: list[dict], turn: int) -> str:
    """该轮的工具活动摘要（谁调了几次、失败几次）——折叠后别把"做过什么"一起丢掉。"""
    counts: dict[str, int] = {}
    errs = 0
    starts = _turn_starts(events)
    for ev in events:
        t = (ev.get("data") or {}).get("turn")
        if t is None:
            t = _turn_for_seq(starts, ev.get("seq"))
        if t != turn:
            continue
        if ev.get("type") == "tool/call":
            name = (ev.get("data") or {}).get("name") or "?"
            counts[name] = counts.get(name, 0) + 1
        elif ev.get("type") == "tool/result":
            m = _msg_of(ev) or {}
            if m.get("isError"):
                errs += 1
    if not counts:
        return ""
    parts = [f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])]
    tail = f"（失败 {errs} 次）" if errs else ""
    return "、".join(parts) + tail


def turn_turns(events: list[dict], turn: int) -> list[dict]:
    """取某一轮的真实**对话**文本（给摘要器用）。

    只收真正的人机对话：
      · user/message 且 source.kind == 'user'（**排除灵枢自己的注入块**
        skill-invocation，以及 time-context/runtime-context/skill-catalog/goal 等宿主上下文——
        实测这些块含"必须/不要/别"等词，会被摘要器当成"约束/未决/原话"三段同时抽中，
        把整份人格注入塞进摘要）；
      · assistant/message 且 source.kind == 'model'；
      · 跳过 role=tool（工具输出是噪音，不是对话）。
    单条截到 2000 字，避免某个大块独占摘要。
    """
    seen = set()
    out = []
    starts = _turn_starts(events)
    for ev in events:
        m = _msg_of(ev)
        if not isinstance(m, dict):
            continue
        t = (ev.get("data") or {}).get("turn")
        if t is None:
            t = _turn_for_seq(starts, ev.get("seq"))
        if t != turn:
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        kind = ((m.get("source") or {}).get("kind") or "")
        # 用**排除表**而不是白名单：未知但真实的来源要保留，已知的注入/上下文才剔掉。
        if kind in INJECTED_KINDS:
            continue
        mid = m.get("id")
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        txt = _full_text(m).strip()
        if not txt:
            continue
        out.append({"role": role, "text": txt[:2000]})
    return out


def incremental_prev(turn: int, folds: list | None = None) -> str:
    """v6.32.13（LS3-221）：取"上一代"摘要，供增量折叠接续。

    背景：折叠原来是**整体重放**——每一轮各自独立生成摘要，前面折过的内容
    不再进入后面那次的输入，于是多代折叠后早期细节彻底丢失（只剩最后一代）。
    改成多代叠加：第 N 轮折叠时，把**第 N-1 轮（及更早）已应用的摘要**作为
    `prev_summary` 传进去，模型/抽取器在"已有摘要 + 本轮新增"上做增量。

    取哪一条：按 turn 升序找**小于当前 turn 的、已应用且未还原的最后一条**。
    只取一条而不是全部：多代链条本身已经是"前一代摘要 + 新内容"的叠加结果，
    把更早的也塞进去等于重复叠加，反而把上下文撑大。

    返回空串表示没有上一代（首次折叠），调用方按原逻辑处理。
    """
    pool = folds if folds is not None else (load_folds().get("folds") or [])
    best = None
    for f in pool:
        try:
            ft = int(f.get("turn") or 0)
        except (TypeError, ValueError):
            continue
        if ft >= int(turn or 0):
            continue
        if f.get("restored"):
            continue
        # v6.32.13：**不再要求 applied**。原以为"记账未应用的摘要没进过上下文、接它没意义"，
        # 但实测真实账本里 65 条有 61 条是"记账未应用"（contextFold 长期默认关），
        # 只有 1 条真应用过且后来被还原 —— 严格过滤会让增量链永远建立不起来。
        # 摘要内容本身是有效的历史压缩结果，用作 prev 参考没有副作用；
        # 真正要排除的是"已还原"（那条内容又回到上下文里了，再接就是重复）。
        text = f.get("summary")
        if not isinstance(text, str) or not text.strip():
            continue
        if best is None or ft > int(best.get("turn") or 0):
            best = f
    if not best:
        return ""
    return str(best.get("summary") or "").strip()


def fold_chain(turn: int, folds: list | None = None) -> list:
    """返回该 turn 的折叠"世代链"（从早到晚），供报告/排查用。

    只包含已应用的祖先，按 turn 升序；当前 turn 自己不在里面。
    """
    pool = folds if folds is not None else (load_folds().get("folds") or [])
    chain = []
    for f in pool:
        try:
            ft = int(f.get("turn") or 0)
        except (TypeError, ValueError):
            continue
        if ft < int(turn or 0) and not f.get("restored") \
                and isinstance(f.get("summary"), str) and f["summary"].strip():
            chain.append({"turn": ft, "id": f.get("id"), "chars": len(f["summary"])})
    return sorted(chain, key=lambda x: x["turn"])


def plan_turns(msgs: list[dict], completed: set, max_turn: int, keep_turns: int = 2) -> list[dict]:
    """按轮出折叠建议：只挑**已结束**的轮，且不碰最近 keep_turns 轮。"""
    groups: dict[int, list] = {}
    for m in msgs:
        t = m.get("turn")
        if isinstance(t, int):
            groups.setdefault(t, []).append(m)
    out = []
    for t in sorted(groups):
        if t not in completed or t > max_turn - keep_turns:
            continue
        g = groups[t]
        # §54：这一轮里已经有宿主 checkpoint（summary 替代过），不再折叠——避免重复压缩。
        if any(x.get('is_checkpoint') for x in g):
            continue
        out.append({
            "turn": t,
            "messages": len(g),
            "characters": sum(x["chars"] for x in g),
            "has_tool": any(x.get("has_tool_call") or x.get("tool_call_id") for x in g),
            "message_ids": [x["id"] for x in g],
        })
    return out


def create_fold(turn: int, path: Path, max_chars: int = 1200,
                keep_turns: int = 2, force: bool = False,
                replace: bool = False) -> dict:
    """把一整轮压成一条五段式摘要，记进账本（不直接改上下文，改由插件应用）。"""
    import uuid

    from summarizer import normalize_turns, summarize

    events = read_events(path)
    msgs = reconstruct_messages(events)
    completed, max_turn = completed_turns(events)

    if turn not in completed and not force:
        raise ValueError(f"turn {turn} 还没结束（已结束：{sorted(completed)}）；确需折叠加 --force")
    if turn > max_turn - keep_turns and not force:
        raise ValueError(f"turn {turn} 落在最近 {keep_turns} 轮保留区内（最大轮 {max_turn}）；确需折叠加 --force")

    group = [m for m in msgs if m.get("turn") == turn]
    if not group:
        raise ValueError(f"turn {turn} 没有可折叠的消息")

    turns = turn_turns(events, turn)
    if not turns:
        raise ValueError(f"turn {turn} 没有正文文本（全是工具调用？）")

    cost = turn_cost(msgs, turn)
    chars_before = cost["total_chars"] or sum(len(t["text"]) for t in turns)
    digest = turn_tool_digest(events, turn)
    # v6.32.13（LS3-221）：多代叠加——把**上一代已应用的摘要**作为 prev_summary 传进去，
    # 让本次折叠在"已有摘要 + 本轮新增"上做增量，而不是各折各的（整体重放）。
    # 这样早期细节不会因为后面又折了几代就彻底消失。
    _prev = incremental_prev(turn)
    res = summarize(normalize_turns(turns), prev_summary=_prev, max_chars=max_chars)
    summary = str(res.get("text") or "").strip()
    if not summary:
        raise ValueError("摘要生成失败（空结果）")

    doc = load_folds()
    entry = {
        "id": "f_" + uuid.uuid4().hex[:10],
        "session": (path.parent.name),
        "turn": turn,
        "message_ids": [m["id"] for m in group],
        "seq_from": min(m["seq"] for m in group),
        "seq_to": max(m["seq"] for m in group),
        "chars_before": chars_before,
        "chars_after": len(summary),
        "summary": summary,
        # v6.32.13（LS3-221）：记录这一代接在谁后面（世代链），
        # 排查"某段细节哪一代丢的"时直接看这条链就够。
        "prev_turn": (fold_chain(turn)[-1]["turn"] if fold_chain(turn) else None),
        # 注意：chain_depth 是"账本里有多少代祖先"，**不是**"摘要被叠加了几层"。
        # incremental_prev 只取最近一代（prev），而那一代本身已经是叠加结果，
        # 所以实际叠加深度始终是 2（上一代摘要 + 本轮），不会随祖先数量膨胀。
        "chain_depth": len(fold_chain(turn)) + 1,
        "tool_digest": digest,
        "cost": cost,
        "source": res.get("source"),
        "warnings": res.get("warnings") or [],
        "created": int(time.time()),
        "applied": False,
        "restored": False,
    }
    if replace:
        # 同一会话同一轮已有折叠时，把旧的标成已还原并由新条目取代（保留审计痕迹）
        for f in doc["folds"]:
            if (isinstance(f, dict) and f.get("turn") == turn
                    and f.get("session") == entry["session"]
                    and not f.get("restored")):
                f["restored"] = True
                f["superseded_by"] = entry["id"]
    doc["folds"].append(entry)
    save_folds(doc)
    return entry


def restore_fold(fold_id: str) -> dict:
    doc = load_folds()
    for f in doc["folds"]:
        if isinstance(f, dict) and f.get("id") == fold_id:
            f["restored"] = True
            save_folds(doc)
            return f
    raise ValueError(f"没有这个折叠：{fold_id}")


def search_folds(kw: str) -> list[dict]:
    kw = (kw or "").strip().lower()
    if not kw:
        return []
    return [f for f in load_folds()["folds"]
            if isinstance(f, dict) and not f.get("restored")
            and kw in str(f.get("summary") or "").lower()]


def render_folds(doc: dict) -> list[str]:
    items = [f for f in doc.get("folds", []) if isinstance(f, dict)]
    if not items:
        return ["（还没有折叠记录。用 `context fold --turn N` 折一整轮）"]
    out = []
    for f in items:
        state = ("已还原" if f.get("restored") else
                 ("生效中" if f.get("applied") else "待应用"))
        out.append(f"{f.get('id')}  turn{f.get('turn')}  {f.get('chars_before', 0)}→"
                   f"{f.get('chars_after', 0)} 字  [{state}]  {f.get('source')}")
        if f.get("tool_digest"):
            out.append(f"    工具：{f['tool_digest']}")
    out.append("（待应用=账本已记，等插件在 agent/pre-step 落地）")
    return out


def render_plan_turns(plans: list[dict]) -> list[str]:
    if not plans:
        return ["暂无建议（没有已结束且不在保留区的轮）。"]
    out = []
    for p in plans:
        flag = "含工具" if p.get("has_tool") else "纯文本"
        out.append(f"turn {p['turn']}：{p['messages']} 条 / {p['characters']} 字符（{flag}）")
    return out


def simulate_folds(msgs: list[dict], doc: dict, max_chars: int = 1600) -> dict:
    """**只读模拟**：把账本里生效中的折叠套到消息序列上，算出真实收益。

    这是给"要不要打开 contextFold"用的验收工具——行为和插件侧
    `context-fold.js` 对齐（同样按 id 匹配、同样做工具配对保护），
    但它不写任何东西、也绝不改宿主。
    """
    active = [f for f in (doc.get("folds") or [])
              if isinstance(f, dict) and not f.get("restored")
              and f.get("summary") and f.get("message_ids")]

    by_id = {}
    for f in active:
        for mid in f["message_ids"]:
            by_id[str(mid)] = f

    # 工具配对保护：被折叠消息声明的 tool-call id，若仍被保留消息引用 → 该折叠跳过
    dropped_calls = {}
    for m in msgs:
        f = by_id.get(str(m.get("id")))
        if not f:
            continue
        for cid in (m.get("tool_call_ids") or []):
            dropped_calls[cid] = f["id"]
    broken = set()
    for m in msgs:
        if str(m.get("id")) in by_id:
            continue
        cid = m.get("tool_call_id") or ""
        if cid and cid in dropped_calls:
            broken.add(dropped_calls[cid])

    usable = [f for f in active if f["id"] not in broken]
    out, emitted, folded = [], set(), 0
    for m in msgs:
        f = by_id.get(str(m.get("id")))
        if not f or f["id"] in broken:
            out.append(m)
            continue
        if f["id"] not in emitted:
            emitted.add(f["id"])
            text = str(f.get("summary") or "")[:max(120, max_chars)]
            digest = str(f.get("tool_digest") or "")
            body = f"{text}\n工具：{digest}" if digest else text
            out.append({
                "id": f"fold-{f['id']}", "role": "user", "source": "lingshu-fold",
                "chars": len(body), "reasoning": 0,
                "tool_call_id": "", "tool_call_ids": [], "has_tool_call": False,
                "is_error": False, "turn": f.get("turn"), "seq": f.get("seq_from", 0),
                "preview": body[:80],
            })
            folded += 1

    def cost(xs):
        return sum(x.get("chars", 0) + x.get("reasoning", 0) for x in xs)

    before, after = cost(msgs), cost(out)
    return {
        "messages_before": len(msgs),
        "messages_after": len(out),
        "chars_before": before,
        "chars_after": after,
        "tokens_before": int(before / 2),
        "tokens_after": int(after / 2),
        "saved_chars": before - after,
        "saved_pct": round((before - after) / before * 100, 1) if before else 0.0,
        "folded_turns": folded,
        "skipped": sorted(broken),
        "messages": out,
    }


def render_preview(st: dict) -> list[str]:
    lines = [
        f"折叠后：{st['messages_before']} → {st['messages_after']} 条消息"
        f"（折了 {st['folded_turns']} 轮）",
        f"字符：{st['chars_before']} → {st['chars_after']}"
        f"（省 {st['saved_chars']}，约 {st['saved_pct']}%）",
        f"估算 token：{st['tokens_before']} → {st['tokens_after']}（chars/2 口径）",
    ]
    if st["skipped"]:
        lines.append(f"⚠ 因工具配对保护跳过 {len(st['skipped'])} 段：{', '.join(st['skipped'])}")
    if not st["folded_turns"]:
        lines.append("（当前没有生效中的折叠，先 `context fold --turn N`）")
    return lines


def autofold(min_pct: float = 60.0, max_turns: int = 3, dry_run: bool = False) -> dict:
    """水位超过阈值时**自动**把可折叠的整轮压成摘要并记账（APP 上下文压缩的自动化入口）。

    分工：本函数只负责"生成摘要 + 记账"；真正把 `decision.messages` 换掉的是插件
    （`context-fold.js`，需 `contextFold: true`）。两边都开启才算"自动压缩"。
    """
    res = resolve_session()
    path = res.get("path")
    if not path:
        if res.get("ambiguous"):
            # v6.41.31：**「会话未知」是跳过，不是失败**。
            # cron 由 DSH 后台 spawn，环境里没有 DSH_SESSION_ID；多会话并行时
            # resolve_session 会如实判 ambiguous（不拿别人的数字冒充）。
            # 原来这里返回 ok=False → cron 记 error + 进补跑循环，每小时刷一条。
            # 但"这一刻分不清是哪个会话"是环境限制、不是任务出错：
            # 该跳过等下次，不该淹没真错误，也不该白跑子进程。
            return {"ok": True, "skipped": "session_unknown",
                    "reason": "会话未知（取不到 DSH_SESSION_ID 且多会话并行，本次跳过）",
                    "session_resolution": res}
        return {"ok": False, "reason": "找不到会话文件"}
    path = Path(path)
    d = analyze(path)
    pct = float((d.get("pressure") or {}).get("pct") or 0.0)
    plan = d.get("plan") or []
    if pct < min_pct:
        return {"ok": True, "skipped": "water_low", "pct": pct, "eligible": len(plan),
                "created": [], "min_pct": min_pct}
    if not plan:
        return {"ok": True, "skipped": "no_eligible_turns", "pct": pct,
                "eligible": 0, "created": [], "min_pct": min_pct}

    doc = load_folds()
    active_turns = {f.get("turn") for f in doc.get("folds", [])
                    if isinstance(f, dict) and not f.get("restored")}
    created = []
    for p in plan:
        if len(created) >= max(1, int(max_turns)):
            break
        t = p.get("turn")
        if t in active_turns:
            continue
        if dry_run:
            created.append({"turn": t, "dry_run": True, "chars": p.get("characters")})
            continue
        try:
            e = create_fold(int(t), path, keep_turns=0, force=True)
            created.append({"turn": t, "id": e["id"], "chars_before": e["chars_before"],
                            "chars_after": e["chars_after"]})
            active_turns.add(t)
        except Exception as exc:  # noqa: BLE001
            created.append({"turn": t, "error": str(exc)[:120]})
    return {"ok": True, "pct": pct, "eligible": len(plan), "created": created,
            "min_pct": min_pct, "dry_run": dry_run}


def render_autofold(r: dict) -> list[str]:
    if not r.get("ok"):
        return [f"自动折叠失败：{r.get('reason')}"]
    if r.get("skipped") == "water_low":
        return [f"水位 {r.get('pct')}% < 阈值 {r.get('min_pct')}% —— 不折叠"
                f"（可折叠轮 {r.get('eligible')} 个待命）"]
    if r.get("skipped") == "session_unknown":
        return [f"跳过：{r.get('reason')}"]
    if r.get("skipped") == "no_eligible_turns":
        return [f"水位 {r.get('pct')}% 已过阈值，但没有可折叠的轮（保留区/未结束）"]
    lines = [f"水位 {r.get('pct')}%，可折叠 {r.get('eligible')} 轮；本次处理 {len(r.get('created') or [])} 个："]
    for c in r.get("created") or []:
        if c.get("error"):
            lines.append(f"   turn{c['turn']} 失败：{c['error']}")
        elif c.get("dry_run"):
            lines.append(f"   turn{c['turn']}（干跑，{c.get('chars')} 字符）")
        else:
            lines.append(f"   turn{c['turn']} → {c['id']}：{c['chars_before']}→{c['chars_after']} 字")
    return lines


# ---------------------------------------------------------------- 渲染

def render_status(d: dict) -> list[str]:
    meta = d.get("meta") or {}
    p = d.get("pressure") or {}
    t = d.get("totals") or {}
    lines = []
    lines.append(f"会话：{meta.get('session') or '?'}  ({(meta.get('cwd') or '')})")
    if meta.get("model"):
        lines.append(f"模型：{meta.get('provider')} / {meta.get('model')}")
    if p.get("pct") is not None:
        # 样本会过期（采集器只在 agent/pre-step 时写；长时间不发消息就没有新样本）。
        # 不标注就会把 2.8 小时前的数字当成"现在"——这正是用户报的"水位不准"。
        _age = p.get("age_sec")
        _stale = ""
        if isinstance(_age, (int, float)) and _age > 600:
            if _age >= 3600:
                _stale = f"  ⚠ 样本已 {_age/3600:.1f} 小时未更新，非当前实时值"
            else:
                _stale = f"  ⚠ 样本已 {int(_age/60)} 分钟未更新，非当前实时值"
        # LS3-244：样本不是本会话的（按"最新那份"兜底来的）必须标出来，别冒充本会话水位。
        if p.get("matched") is False:
            _stale += "  ⚠ 该样本不是本会话的（取的是最近写入的别的会话），仅供参考"
        lines.append(f"水位：{p.get('pct')}%（{p.get('tokens')} / {p.get('window')} token，"
                     f"源 {p.get('source')}）{_stale}")
        eff = d.get("effective") or {}
        if eff.get("folded_turns"):
            _flag = "" if _fold_enabled() else "（⚠ 插件 contextFold 未开，请求尚未用上）"
            lines.append(
                f"折叠后：{eff.get('pct')}%（省 {eff.get('saved_pct')}%，折了 {eff.get('folded_turns')} 轮）{_flag}")
    else:
        lines.append(f"水位：未知（窗口 {p.get('window') or d.get('context_window')}，无实时压力）")
    roles = t.get("by_role", {})
    role_s = "、".join(f"{k} {v}" for k, v in roles.items()) or "—"
    lines.append(f"上下文：{t.get('messages', 0)} 条 / {t.get('turns', 0)} 轮（{role_s}）")
    lines.append(f"字符：正文 {t.get('text_chars', 0)} + 推理 {t.get('reasoning_chars', 0)}")
    src = t.get("by_source", {})
    if src:
        lines.append("来源：" + "、".join(f"{k} {v}" for k, v in src.items()))
    tools = d.get("tools") or {}
    if tools:
        lines.append("工具：" + "、".join(f"{k}×{v}" for k, v in sorted(tools.items(), key=lambda x: -x[1])))
    bad_err = len(d.get("errors") or [])
    bad_retry = len(d.get("retries") or [])
    bad_tool = len(d.get("tool_errors") or [])
    if bad_err or bad_retry or bad_tool:
        lines.append(f"健康：错误 {bad_err} · 重试 {bad_retry} · 工具失败 {bad_tool}（`context errors` 看明细）")
    plans = d.get("plan") or []
    if plans:
        lines.append(f"可折叠 {len(plans)} 轮：" + "；".join(
            f"turn{x['turn']}（{x['messages']} 条/{x['characters']} 字）" for x in plans))
    else:
        lines.append("可折叠：暂无（没有已结束且不在保留区的轮）")
    return lines


def render_messages(d: dict, limit: int = MSG_CAP, role: str | None = None) -> list[str]:
    msgs = d.get("_messages") or []
    if role:
        msgs = [m for m in msgs if m["role"] == role]
    total = len(msgs)
    msgs = msgs[-limit:]
    out = []
    for m in msgs:
        flag = "✗" if m["is_error"] else " "
        rc = f" +推理{m['reasoning']}" if m["reasoning"] else ""
        prev = (m["preview"] or "").replace("\n", " ")
        out.append(f"{flag} seq{m['seq']:<4} [{m['role']:<9}] {m['chars']:>6}字{rc:<10} {prev}".rstrip())
    out.append(f"（共 {total} 条，显示末 {len(msgs)} 条）")
    return out


def render_tools(d: dict) -> list[str]:
    tools = d.get("tools") or {}
    if not tools:
        return ["（本次会话没有工具调用）"]
    total = sum(tools.values())
    out = [f"工具调用共 {total} 次："]
    for k, v in sorted(tools.items(), key=lambda x: -x[1]):
        out.append(f"  {k:<16} ×{v}")
    te = d.get("tool_errors") or []
    if te:
        out.append(f"失败 {len(te)} 次：")
        for e in te[:10]:
            out.append(f"  ✗ {e['text']}")
    return out


def render_errors(d: dict) -> list[str]:
    out = []
    errs = d.get("errors") or []
    retries = d.get("retries") or []
    tool_errors = d.get("tool_errors") or []
    if not (errs or retries or tool_errors):
        return ["（本次会话没有错误）"]
    if errs:
        out.append(f"轮次错误 {len(errs)} 条：")
        for e in errs:
            out.append(f"  turn {e['turn']}：{e['message']}  [{e['code']}]")
    if retries:
        out.append(f"模型重试 {len(retries)} 次：")
        for r in retries:
            out.append(f"  turn {r['turn']} step {r['step']} retry{r['retry']}：{r['code']} {r['message']}")
    if tool_errors:
        out.append(f"工具失败 {len(tool_errors)} 次：")
        for e in tool_errors[:15]:
            out.append(f"  ✗ {e['text']}")
    return out


# ---------------------------------------------------------------- CLI

def render_resolution(res: dict) -> list[str]:
    """会话判定的说明块。ambiguous 时明确报「会话未知」并列出候选，不替用户猜。"""
    lines = []
    if res.get("ambiguous"):
        lines.append("⚠ 会话未知：" + (res.get("reason") or "无法确定当前是哪个会话"))
        lines.append("   下面的数字不保证属于你的会话（可能是别的窗口）——请显式指定后再读：")
        lines.append("   brain.py context status --session <ID>   （或在 DSH 宿主里运行以自动注入 DSH_SESSION_ID）")
        cands = res.get("candidates") or []
        if cands:
            lines.append(f"   候选会话（最近写入在前，共 {len(cands)} 个）：")
            for c in cands[:8]:
                _age = c.get("age_sec", 0)
                _p = ""
                try:
                    _d = _read_pressure_for_session(c.get("session"), 86400)
                    if _d:
                        _p = f"  {float(_d.get('pct') or 0):.0f}%"
                except Exception:
                    _p = ""
                lines.append(f"     {str(c.get('session'))[:44]:<44} {_age} 秒前   {c.get('bytes', 0) // 1024}KB{_p}")
        return lines
    src = res.get("source")
    if src == "explicit":
        pass  # 显式 --session：用户自己指定的，不必多话
    elif src == "env":
        pass  # 权威路径（DSH_SESSION_ID）：正常情况，保持输出干净
    elif src == "workspace-active" and res.get("session_id"):
        lines.append(f"（会话来源：未取到 DSH_SESSION_ID，取唯一活跃会话 {res['session_id'][:12]}…）")
    elif src == "workspace-newest" and res.get("session_id"):
        lines.append(f"（会话来源：未取到 DSH_SESSION_ID，无活跃会话，取最近写入的 {res['session_id'][:12]}…）")
    return lines


def run(args) -> int:
    cmd = getattr(args, "ctx_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    session = getattr(args, "session", None)

    if cmd == "sessions":
        rows = list_sessions()
        if as_json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for r in rows[:30]:
                when = time.strftime("%m-%d %H:%M", time.localtime(r["mtime"]))
                print(f"{r['session']:<44} {when}  {r['bytes'] // 1024:>5}KB  {r['project']}")
        return 0

    res = resolve_session(session)
    last = {k: res.get(k) for k in ("session_id", "source", "authoritative", "ambiguous",
                                    "reason", "candidates")}
    path = res.get("path")
    # v6.41.34：**后台例行任务「会话未知」不是失败**（真正的根因在这里，不在 autofold() 内部）。
    # cron 由 DSH 后台 spawn，环境里没有 DSH_SESSION_ID；多会话并行时 resolve_session
    # 如实判 ambiguous。上一版我只改了 autofold() 函数内部，但 `run()` 在这之前就
    # `return 2` 了 → 那段代码根本走不到，日志照样每小时刷一条 error。
    # cron 的成败判据是 code === 0 || code === 10，所以 return 2 = 失败。
    _bg_task = (str(cmd or "") == "autofold")
    if path is None:
        if res.get("ambiguous"):
            block = render_resolution(res)
            if as_json:
                print(json.dumps({"error": "session_unknown", "reason": res.get("reason"),
                                  "skipped": bool(_bg_task),
                                  "candidates": res.get("candidates") or []},
                                 ensure_ascii=False, indent=2))
            else:
                for line in block:
                    print(line)
                if _bg_task:
                    print("\n[跳过] autofold 是后台例行任务：此刻分不清是哪个会话，"
                          "本次不折叠，下一个周期再试。")
            if _bg_task:
                return 0  # 环境限制，不是任务失败
            return 2  # 状态不可得（与"找不到会话文件"同类；cli 约定里 3 = 鉴权拒绝，别占用）
        print("找不到会话文件（~/.dsh/sessions 下没有 session.v4.jsonl.zstd）。"
              "如果 APP 版本不同，可能改了存储格式。", file=__import__("sys").stderr)
        return 0 if _bg_task else 2

    path = Path(path)
    d = analyze(path)
    d["session_resolution"] = last

    if cmd == "status":
        if as_json:
            print(json.dumps({k: v for k, v in d.items() if not k.startswith("_")},
                             ensure_ascii=False, indent=2))
        else:
            for line in render_resolution(res):
                print(line)
            for line in render_status(d):
                print(line)
        return 0

    if cmd == "messages":
        if as_json:
            print(json.dumps(d.get("_messages") or [], ensure_ascii=False, indent=2))
        else:
            for line in render_messages(d, getattr(args, "limit", MSG_CAP), getattr(args, "role", None)):
                print(line)
        return 0

    if cmd == "tools":
        if as_json:
            print(json.dumps({"tools": d.get("tools"), "errors": d.get("tool_errors")},
                             ensure_ascii=False, indent=2))
        else:
            for line in render_tools(d):
                print(line)
        return 0

    if cmd == "errors":
        if as_json:
            print(json.dumps({"errors": d.get("errors"), "retries": d.get("retries"),
                              "tool_errors": d.get("tool_errors")}, ensure_ascii=False, indent=2))
        else:
            for line in render_errors(d):
                print(line)
        return 0

    if cmd == "plan":
        plans = d.get("plan") or []
        if as_json:
            print(json.dumps({"plan": plans}, ensure_ascii=False, indent=2))
        else:
            for line in render_plan_turns(plans):
                print(line)
            if plans:
                print("\n折叠某一轮：brain.py context fold --turn <N>")
        return 0

    if cmd == "autofold":
        r = autofold(min_pct=float(getattr(args, "min_pct", 60)),
                     max_turns=int(getattr(args, "max_turns", 3)),
                     dry_run=bool(getattr(args, "dry_run", False)))
        if as_json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            for line in render_autofold(r):
                print(line)
        return 0

    if cmd == "preview":
        st = simulate_folds(d.get("_messages") or [], load_folds(),
                            int(getattr(args, "max_chars", 1600)))
        if as_json:
            print(json.dumps({k: v for k, v in st.items() if k != "messages"},
                             ensure_ascii=False, indent=2))
        else:
            for line in render_preview(st):
                print(line)
            show = int(getattr(args, "limit", 0) or 0)
            if show:
                print("\n折叠后的消息尾部：")
                for line in render_messages({"_messages": st["messages"]}, show):
                    print(line)
        return 0

    if cmd == "fold":
        try:
            entry = create_fold(int(args.turn), path,
                                max_chars=int(getattr(args, "max_chars", 1200)),
                                keep_turns=int(getattr(args, "keep_turns", 2)),
                                force=bool(getattr(args, "force", False)),
                                replace=bool(getattr(args, "replace", False)))
        except ValueError as exc:
            print(f"[错误] {exc}", file=__import__("sys").stderr)
            return 1
        if as_json:
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        else:
            print(f"已记账：{entry['id']}  turn{entry['turn']}  "
                  f"{entry['chars_before']}→{entry['chars_after']} 字（源 {entry['source']}）")
            print("等插件在 agent/pre-step 应用后生效；`context folds` 看状态。")
        return 0

    if cmd == "unfold":
        try:
            f = restore_fold(args.id)
        except ValueError as exc:
            print(f"[错误] {exc}", file=__import__("sys").stderr)
            return 1
        print(f"已还原：{f['id']}（turn{f.get('turn')}），之后不再折叠该轮。")
        return 0

    if cmd == "folds":
        doc = load_folds()
        if as_json:
            print(json.dumps(doc, ensure_ascii=False, indent=2))
        else:
            for line in render_folds(doc):
                print(line)
        return 0

    if cmd == "search":
        kw = " ".join(getattr(args, "query", []) or []).strip()
        hits = search_folds(kw)
        if as_json:
            print(json.dumps(hits, ensure_ascii=False, indent=2))
        else:
            if not hits:
                print(f"（没有折叠摘要命中「{kw}」）")
            for f in hits:
                print(f"— {f.get('id')}  turn{f.get('turn')}（原文 {f.get('chars_before')} 字）")
                print(f.get("summary") or "")
        return 0

    print(f"未知的 context 子命令：{cmd}", file=__import__("sys").stderr)
    return 1
