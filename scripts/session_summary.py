#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话摘要的触发与落盘（附录 C · P2 收尾）。

三件事：
  1. **触发规则**：每 N 轮 / 水位 ≥60% / 用户显式要求，三者任一即触发；
  2. **落盘**：`~/.brain-memory/sessions/summaries/<session>.md`，保留最近 3 版；
  3. **回滚**：`rollback(n)` 把上一版恢复成当前版（摘要漂移时的人工兜底）。

摘要生成复用 summarizer.summarize()（模型可选、fail-open）。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

KEEP_VERSIONS = 3


def _keep_versions() -> int:
    """LS2-112（v5.91）：版本轮转深度可配置——config.json 的
    session_summary_keep_versions 覆盖默认 3。"""
    try:
        import core
        v = int((core.load_config() or {}).get("session_summary_keep_versions") or KEEP_VERSIONS)
        return max(1, min(10, v))
    except Exception:
        return KEEP_VERSIONS
DEFAULT_TURNS = 8
DEFAULT_PCT = 0.60


def summaries_dir(home=None) -> Path:
    return Path(home or _home()) / "sessions" / "summaries"


def _home():
    try:
        import core
        return core.HOME
    except Exception:
        return Path.home() / ".brain-memory"


def _paths(session_id: str, home=None) -> list[Path]:
    """[当前, .1, .2] 三个版本槽。LS2-112（v5.91）：深度走 _keep_versions() 可配置。"""
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(session_id or "default"))
    base = summaries_dir(home)
    _kv = _keep_versions()
    return [base / f"{safe}.md"] + [base / f"{safe}.{i}.md" for i in range(1, _kv)]


# ---------------------------------------------------------------- 触发

def decide(turns_since_last: int = 0, used_pct: float | None = None,
           force: bool = False, cfg: dict | None = None) -> dict:
    """返回 {trigger: bool, reason: str}。三个条件任一满足就触发。"""
    cfg = cfg or {}
    every = int(cfg.get("summary_turns") or DEFAULT_TURNS)
    pct_th = float(cfg.get("summary_pct") or DEFAULT_PCT)
    if force:
        return {"trigger": True, "reason": "force（用户/命令显式要求）"}
    if used_pct is not None and float(used_pct) >= pct_th * 100:
        return {"trigger": True, "reason": f"水位 {float(used_pct):.0f}% ≥ {pct_th * 100:.0f}%"}
    if turns_since_last >= every:
        return {"trigger": True, "reason": f"距上次摘要 {turns_since_last} 轮 ≥ {every}"}
    return {"trigger": False, "reason": f"未触发（{turns_since_last} 轮 / "
                                        f"{'—' if used_pct is None else f'{float(used_pct):.0f}%'}）"}


# ---------------------------------------------------------------- 落盘 / 读取 / 回滚

def save(text: str, session_id: str = "default", home=None, meta: dict | None = None) -> dict:
    """写入当前版，按顺序轮转：.1 ← 旧的当前版，.2 ← .1 ...

    LS-039（v5.66）：摘要轮转失败时保留当前版本！
    旧实现在轮转 .1→.2 / .2→.3 过程中若出现 OSError 只是 pass，
    但此时 paths[0].write_text 已经执行——新旧摘要都被破坏。
    修复：先备份旧当前版，轮转失败时中止覆盖并返回失败，绝不丢失旧摘要。
    """
    if not str(text or "").strip():
        return {"ok": False, "reason": "空摘要"}
    paths = _paths(session_id, home)
    paths[0].parent.mkdir(parents=True, exist_ok=True)
    # 先备份旧当前版
    _old_current = None
    if paths[0].exists():
        try:
            _old_current = paths[0].read_text(encoding="utf-8")
        except OSError:
            pass
    for i in range(len(paths) - 1, 0, -1):
        if paths[i - 1].exists():
            try:
                paths[i].write_text(paths[i - 1].read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                # 轮转失败，中止覆盖当前版并返回失败
                if _old_current is not None:
                    try:
                        paths[0].write_text(_old_current, encoding="utf-8")
                    except OSError:
                        pass
                return {"ok": False, "reason": "摘要轮转失败（已保留当前版本）"}
    payload = str(text).rstrip() + "\n"
    if meta:
        payload = f"<!-- {json.dumps(meta, ensure_ascii=False)} -->\n" + payload
    try:
        paths[0].write_text(payload, encoding="utf-8")
    except OSError:
        if _old_current is not None:
            try:
                paths[0].write_text(_old_current, encoding="utf-8")
            except OSError:
                pass
        return {"ok": False, "reason": "新摘要写入失败（已恢复当前版本）"}
    # v6.41.28（M3）：落盘成功 → 旁路回灌一条记忆（幂等，失败不影响返回）
    _bf = {}
    try:
        _bf = _backfill_memory(text, session_id, meta)
    except Exception:
        _bf = {}
    return {"ok": True, "path": str(paths[0]), "chars": len(text),
            "memory_backfill": _bf}
def load(session_id: str = "default", home=None) -> str:
    p = _paths(session_id, home)[0]
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def rollback(session_id: str = "default", home=None, steps: int = 1) -> dict:
    """回滚：把最近一版备份恢复成当前版（保留被替换的那版到 .2）。"""
    paths = _paths(session_id, home)
    steps = max(1, int(steps))
    if steps >= len(paths) or not paths[1].exists():
        return {"ok": False, "reason": "没有可回滚的备份"}
    restored = paths[steps].read_text(encoding="utf-8")
    for i in range(len(paths) - 1, 0, -1):
        if paths[i - 1].exists():
            try:
                paths[i].write_text(paths[i - 1].read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                pass
    paths[0].write_text(restored, encoding="utf-8")
    return {"ok": True, "path": str(paths[0]), "chars": len(restored)}


# ---------------------------------------------------------------- 一步到位

def maybe_summarize(turns: list, *, session_id: str = "default", turns_since_last: int = 0,
                    used_pct: float | None = None, force: bool = False,
                    cfg: dict | None = None, home=None, prev_summary: str = "",
                    max_chars: int = 1500) -> dict:
    """触发判断 → 生成 → 落盘。不触发时不生成（省一次模型/IO）。"""
    from summarizer import summarize
    d = decide(turns_since_last, used_pct, force, cfg)
    if not d["trigger"]:
        return {"ok": True, "skipped": True, "reason": d["reason"]}
    res = summarize(turns, cfg=cfg, prev_summary=prev_summary or load(session_id, home),
                    max_chars=max_chars)
    saved = save(res["text"], session_id, home,
                 meta={"ts": int(time.time()), "source": res["source"], "reason": d["reason"]})
    return {"ok": bool(saved.get("ok")), "skipped": False, "reason": d["reason"],
            "source": res["source"], "chars": res["chars"], "path": saved.get("path"),
            "warnings": res.get("warnings") or [], "text": res["text"]}


# ---------------------------------------------------------------- M3：摘要回灌记忆
def _backfill_memory(text: str, session_id: str, meta: dict | None) -> dict:
    """把会话摘要旁路写进记忆库（幂等：同会话只留一条，反复收尾则更新）。

    v6.41.28（LS3-262 / M3）：用户说「记忆是记住用户和 AI 最后的回答和重点」。
    调研发现「最后的回答」只落在 sessions/summaries/<id>.md，
    既不进召回也不进注入 —— 等于收尾结论写完就烂在磁盘里。

    这里做最小可靠的一步：落盘后写一条 kind=insight 的记忆，
    带 tags=["会话摘要"] + origin 去重键，这样：
      · `recall` 能按语义召回「上次会话的结论」
      · `mem_inject` 的「刚刚发生」/最近记忆段能带出来
      · 幂等：同一会话只保留一条（收尾多次 → 更新最新结论，不堆重复）

    失败绝不影响摘要落盘本身（记忆是增值，不是本体的前置条件）。
    """
    body = str(text or "").strip()
    if not body:
        return {"ok": False, "reason": "空摘要"}
    # 摘要可能很长：记忆正文截断到 1200 字符（全文仍在 summaries/*.md）
    _clip = 1200
    body = body[:_clip] + ("…" if len(body) > _clip else "")
    origin = "session_summary:%s" % (session_id or "default")
    try:
        import memory
        rows = memory.load_all()
        hit = next((m for m in rows
                    if isinstance(m, dict) and m.get("origin") == origin), None)
        if hit:
            # 更新既有那条（幂等）
            hit["text"] = body
            hit["index"] = body
            hit["gist"] = body[:40]
            hit["updated"] = memory.now_ts()
            hit["last_access"] = memory.now_ts()
            _tag = hit.get("tags")
            if not isinstance(_tag, list):
                _tag = []
            if "会话摘要" not in _tag:
                _tag.append("会话摘要")
            hit["tags"] = _tag
            memory.save_all(rows)
            return {"ok": True, "updated": True, "id": hit.get("id")}
        # 新增（source_ids 指向会话）
        rec, how = memory.remember(
            body, "insight", 0.6,
            ["会话摘要"], [],
            "assistant",
        )
        # 补 origin / source_ids 两个字段后回写（remember 不认这两个参数）
        try:
            r2 = memory.load_all()
            for m in r2:
                if isinstance(m, dict) and m.get("id") == rec.get("id"):
                    m["origin"] = origin
                    m["source_ids"] = [session_id or "default"]
                    break
            memory.save_all(r2)
        except Exception:
            pass
        return {"ok": True, "updated": False, "id": rec.get("id"), "how": how}
    except Exception as e:      # 记忆写失败不能连累摘要
        return {"ok": False, "reason": "回灌失败：%s" % e}
