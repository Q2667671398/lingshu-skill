#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 成长子系统：知识库 / 笔记日志 / 技能自编辑

与记忆的区别：
  记忆 = 我经历过什么（episode / emotion / preference）
  知识 = 我整理出的可复用结论（topic / points / 版本）
  笔记 = 我写给自己的话（journal 日记 / log 工作日志 / growth 成长复盘）
  技能 = 我写给别人复用的能力（SKILL.md）

纯标准库，零依赖。命令行统一由 brain.py 转发。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

# Windows 控制台默认 GBK，中文输出会变乱码。无条件 reconfigure 成 UTF-8；
# errors="replace" 让无法编码的字符降级成 ?，流不支持 reconfigure 时静默跳过。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain  # noqa: E402
import core  # noqa: E402

HOME = brain.HOME
KNOWLEDGE_FILE = HOME / "knowledge.jsonl"
KNOWLEDGE_DIR = HOME / "knowledge"
INDEX_FILE = KNOWLEDGE_DIR / "index.json"
NOTES_FILE = HOME / "notes.jsonl"
EVOLUTION_FILE = HOME / "evolution.jsonl"
SKILLS_DIR = HOME / "skills"
SKILL_REG = HOME / "skills.json"
# 扩展模块：AI 自己写的可执行钩子（inject / run），放在数据目录，更新技能永不覆盖
EXT_DIR = HOME / "extensions"





# LS3-156（v6.20.1）：文档聚类阈值走 config.sim_thresholds.doc_cluster
_SIM_DOC = brain.sim_threshold("doc_cluster", 0.45)
def _panel_root() -> Path:
    """面板/当前进程实际运行所在的技能根目录（growth.py 所在目录的上一级）。

    更新/检测灵枢本体时以它为最优先目标——面板跑在哪个目录，更新就落到哪个目录，
    不依赖 _global_roots 的固定探测顺序（多根/环境变量覆盖场景下那套会找错）。
    """
    return Path(__file__).resolve().parent.parent


# 各宿主（AI 编程工具）约定的全局技能目录，按安装目标优先级排列。
# 灵枢只读扫描这些目录，发现现成技能就能直接 skill use / skill borrow；
# 换机器、换宿主都不用改代码。项目级目录（.trae/skills 等）随项目走，不在这里扫。
SKILL_ROOT_CANDIDATES = [
    (".dsh/skills", "DSH"),
    (".trae-cn/skills", "Trae CN"),          # Trae 国内版
    (".trae/skills", "Trae"),                # Trae 国际版 / SOLO
    (".agents/skills", "Agents"),            # 通用 Agent 生态约定
    (".claude/skills", "Claude Code"),
    (".codex/skills", "Codex"),
    (".cursor/skills", "Cursor"),
    (".gemini/skills", "Gemini"),
    (".gemini/antigravity/skills", "Antigravity"),
    (".config/agents/skills", "Amp"),
    (".qwen/skills", "Qwen"),
    (".windsurf/skills", "Windsurf"),
    (".config/opencode/skill", "OpenCode"),
    (".cline/skills", "Cline"),
    (".github/skills", "GitHub"),
]


def _config_roots() -> list:
    """用户在配置里手动添加的技能根目录（config.json 的 skill_roots）。"""
    try:
        raw = brain.load_config().get("skill_roots") or []
    except Exception:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out, seen = [], set()
    for item in raw:
        try:
            p = Path(str(item)).expanduser()
        except (TypeError, ValueError):
            continue
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _global_roots() -> list:
    """全局技能目录，按优先级排列（第一个是安装目标）。

    来源三层：环境变量 LINGSHU_GLOBAL_SKILLS（最高优先，多个用 ; , 分隔）
    → 本机真实存在的各宿主约定目录 → 用户手动添加的自定义目录。
    存在者优先、候选顺序兜底，换机器不用改代码；安装目标取第一个，
    避免装进宿主根本不扫的位置。
    """
    out, seen = [], set()

    def _add(p: Path):
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)

    env = (os.environ.get("LINGSHU_GLOBAL_SKILLS") or "").strip()
    if env:
        for part in re.split(r"[;；,，]", env):
            if part.strip():
                _add(Path(part.strip()).expanduser())
    candidates = [Path.home() / rel for rel, _ in SKILL_ROOT_CANDIDATES]
    for c in candidates:
        if c.is_dir():
            _add(c)
    for c in _config_roots():
        _add(c)
    if not out:
        out = candidates  # 都不存在时保留完整候选，安装时会自动创建第一个
    return out


def _root_label(path: Path) -> str:
    """技能目录的人类可读标签（宿主名 / 自定义）。"""
    for rel, label in SKILL_ROOT_CANDIDATES:
        if str(path) == str(Path.home() / rel):
            return label
    try:
        rel = path.resolve().relative_to(Path.home().resolve()).as_posix()
    except (OSError, ValueError):
        return "自定义"
    for cand, label in SKILL_ROOT_CANDIDATES:
        if rel == cand:
            return label
    return "自定义"


GLOBAL_SKILLS = _global_roots()[0]  # 安装目标（主目录）

# 安装源体积上限：超过就认为 --from 指错了目录（防止把整个用户目录/磁盘塞进技能目录）
MAX_INSTALL_FILES = 3000
MAX_INSTALL_BYTES = 200 * 1024 * 1024

# LS3-DIARY-FIX（v6.20.2）：加入 idea（做梦灵感）——原来 dream.py 写
# write_note("idea",...) 但 idea 不在表里，被静默兜底成 journal，
# 于是 32 字的"自动做梦"提示被当成一篇日记存进日记区。
NOTE_KINDS = ("journal", "log", "growth", "idea")

# v6.30.0 NOTE-ROLE（借鉴 Zettelkasten 三类笔记）：四类笔记各有唯一职责，写前先问"这算哪种"——
#   journal = 日记（只由 daily 第一人称叙述产生，一天一篇）
#   log     = 工作日志（归档记事/交接笔记：事实型流水，可考证、带 memory_ids）
#   growth  = 永久笔记（自己的话写透的一个想法/结论；面向"以后怎么想"）
#   idea    = 闪念笔记（做梦灵感等未成形念头，暂存区——定期转成 growth 或丢）
# 混类的旧数据由 notes_tidy 重判；面板按类分组展示。
NOTE_KIND_DESC = {
    "journal": "日记：当天第一人称叙述，一天一篇",
    "log": "工作日志：事实流水，可考证",
    "growth": "永久笔记：写透的一个想法，面向未来",
    "idea": "闪念：未成形的念头，定期清理转化",
}


def notes_tidy(dry_run: bool = False) -> dict:
    """v6.30.0：notes.jsonl 整理——重判混类 + 归并重复闪念。

    实测三类混乱（2026-12-09 排查 193 条）：
      ① 历史事故遗留：v5.55 之前 auto_archive 把记忆正文写进 journal，
         报表体旧"日记"（"今日 2026-XX-XX：今天新增记忆 N 条…"）本质是
         工作日志，混在日记区；
      ② idea 类"做梦灵感（自动暂存）"每次做梦新增一条同文条目，从不清理
         ——暂存区变仓库（实测 8 条 idea 全是同一段"自动做梦"说明）；
    动作（保守，可逆）：
      · journal 且标题形如"今日 <日期>"且正文报表体 → 改判 log；
      · idea 正文完全相同的重复条目 → 旧条正文标记"已并入最新一条"（不物理删）。
    """
    reclassed, merged_idea = 0, 0
    with brain._locked(NOTES_FILE):
        rows = load_notes()
        for r in rows:
            t = str(r.get("title") or "")
            if (r.get("type") == "journal" and re.match(r"^今日\s*\d{4}-", t)
                    and "_reclassified" not in r
                    and str(r.get("body") or "").startswith("今天新增记忆")):
                r["_reclassified"] = (f"{time.strftime('%Y%m%d-%H%M%S')} "
                                      "由 journal 改判 log（NOTE-ROLE：报表体非日记）")
                r["type"] = "log"
                reclassed += 1
        if not dry_run and reclassed:
            save_notes(rows)
    if not dry_run:
        with brain._locked(NOTES_FILE):
            rows = load_notes()
            ideas = [r for r in rows if r.get("type") == "idea"]
            by_body = {}
            for r in ideas:
                by_body.setdefault(str(r.get("body") or "").strip(), []).append(r)
            for _body_txt, group in by_body.items():
                if len(group) > 1 and _body_txt:
                    group.sort(key=lambda r: r.get("created", 0), reverse=True)
                    for old in group[1:]:
                        old["body"] = f"〔已并入 {group[0].get('id')} 同文闪念〕"
                        old["updated"] = brain.now_ts()
                        merged_idea += 1
            if merged_idea:
                save_notes(rows)
    return {"reclassified_journal_to_log": reclassed, "merged_idea_duplicates": merged_idea,
            "dry_run": dry_run}

# 灵枢是"会自动记忆、会自动整理、能自己改说明书"的技能——装它的后果要说清楚，让用户自己决定。
LINGSHU_RISKS = [
    "它会在你本机 ~/.brain-memory 下长期保存：对话记忆、你告诉它的个人偏好与情绪记录（本地明文）。换机器/共享电脑时请注意隐私。",
    "上下文接近满时它会自动原文封存（capture）与做梦压缩，并每天写日记、更新知识库——这些是自动行为，内容会持续增长。",
    "它会只读扫描多个宿主的全局技能目录（~/.dsh/skills、~/.trae-cn/skills、~/.claude/skills 等）与 DSH（~/.dsh/profiles）插件清单，判断有没有现成能力可用。",
    "它有自我编辑能力（skill new/edit/install），理论上能改写它自己的说明书与全局副本，并生成 AGENTS.md。",
    "记忆只存在本地，误删/损坏依赖手动备份：建议首次启用先跑 python scripts/brain.py backup。",
]


# ---------------------------------------------------------------- 通用

def _uid(prefix: str, seed: str) -> str:
    return prefix + hashlib.sha1(f"{seed}|{time.time_ns()}".encode()).hexdigest()[:10]


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _sanitize_exc(exc) -> str:
    """异常转文本时剥掉 URL query 里的凭据（P6 #46）。

    Gitee/GitHub 下载失败时 urllib 的异常链可能带完整 URL——里面若有
    access_token=... 就会进日志/报错。这里只保留 reason，并对 query 脱敏。
    """
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    text = str(exc)
    try:
        parts = urlsplit(text)
        if parts.query:
            safe_q = urlencode([(k, "***" if "token" in k.lower() or "key" in k.lower()
                                 or "secret" in k.lower() else v)
                                for k, v in parse_qsl(parts.query, keep_blank_values=True)])
            text = urlunsplit((parts.scheme, parts.netloc, parts.path, safe_q, parts.fragment))
    except Exception:
        pass   # 脱敏失败保守返回原文（core.redact 的模式不一定匹配自定义 token）
    return text[:300]


def _read_json(path: Path) -> dict:
    # Windows 记事本/PowerShell 可能写 BOM，统一用 utf-8-sig 读
    return json.loads(path.read_text(encoding="utf-8-sig"))


# ---------------------------------------------------------------- 知识库

def load_knowledge() -> list:
    raw = brain.read_jsonl(KNOWLEDGE_FILE)
    good = [r for r in raw if isinstance(r, dict) and r.get("id")]
    if len(good) != len(raw):
        brain.log_event("growth",
                        f"load_knowledge 跳过 {len(raw) - len(good)} 条畸形条目（缺 id 或类型错）",
                        level="warning")
    return good


def save_knowledge(rows: list) -> None:
    with brain._locked(KNOWLEDGE_FILE):
        brain.write_jsonl(KNOWLEDGE_FILE, rows)
    rebuild_index(rows)


def _read_file_whitelisted(path_str: str) -> str:
    """--file 只读白名单目录里的文件：技能区、扩展区、记忆库内部。
    防止把任意路径（系统目录 / HOME 外）的文件内容当成正文读进来。"""
    p = Path(path_str).expanduser()
    try:
        rp = p.resolve()
        bases = [SKILLS_DIR.resolve(), EXT_DIR.resolve(), Path(HOME).resolve()]
    except OSError:
        raise ValueError(f"--file 路径无法解析：{path_str}")
    if not any(rp.is_relative_to(b) for b in bases):
        raise ValueError(f"--file 只能读记忆库/技能/扩展目录内的文件，已拒绝：{p}")
    return p.read_text(encoding="utf-8")


def add_knowledge(title: str, body: str, topic: str = "", points=None, tags=None,
                  entities=None, source_ids=None, confidence: float = 0.8,
                  source: str = "user", review: str | None = None) -> tuple:
    """写入一条知识；高度相似则合并进已有条目。返回 (记录, created|merged)。

    审核闸：source="ai"（AI 产出，可能含幻觉）默认 status="pending"，
    走 knowledge review → confirm/discard 流程；本机人工写入（默认 user）直接 confirmed。
    调用方显式传 review（"confirmed"/"pending"/"discarded"）时尊重调用方。
    """
    title = (title or "").strip()
    body = (body or "").strip()
    if not title and body:
        title = _clip(body, 24)
    if not title:
        raise ValueError("知识需要一个标题或正文")

    # 读-改-写整段加锁：否则两个并发 add（面板/CLI/做梦同时写）各自的快照会互相
    # 吞掉对方的合并或新增；save_knowledge 内部用的是同一把锁（可重入），不冲突。
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        # v6.39.2：比标题前**先剥掉"教训 · /记忆随记 · "这类三写前缀**。
        # 为什么必须剥：lesson 的三写会生成「教训 · <gist>」标题，而同一件事
        # 先前可能已被 remember 记过（标题是干净原文）。带前缀后标题被稀释，
        # jaccard 掉到 0.75 以下 → 没合并 → 知识库里堆出「原文版 + 教训·前缀版」两条，
        # 正文与 source_ids 完全相同（实测 k_ecaab09d97 / k_7c5c12f88a 就是这种）。
        # 注意：prior 的**展示侧**已有同样思路的去重（memory.py 的 _sig/_dup），
        # 这里补的是**存储侧**。
        _PREFIX_RE = re.compile(r"^(?:教训|记忆随记|成长笔记|经验)\s*[·:：]\s*")
        new_title_terms = brain.terms(_PREFIX_RE.sub("", title))
        for old in rows:
            # 废弃（discarded）条目不能被合并复活：新内容写进去也永远搜不到
            if old.get("status") == "discarded":
                continue
            # 只在标题几乎相同（或包含关系极强）时合并，避免把同主题的不同结论揉成一条
            _old_title = _PREFIX_RE.sub("", str(old.get("title") or ""))
            _old_terms = brain.terms(_old_title)
            _jac = brain.jaccard(new_title_terms, _old_terms)
            # v6.39.2：光看 jaccard 不够。lesson 三写的标题形如
            # 「教训 · <gist>(<日期>)：<正文摘要…>」——前缀剥掉后仍是
            # 「干净标题 + 一大串摘要」，长标题被自己的摘要稀释，jaccard 掉到 0.75 以下
            # （实测第 2 次写入仍 created 而非 merged）。
            # 补两条更贴合"同一件事"的判据：
            #   ① 一方包含另一方（长度比 ≥0.5，避免短词误命中）
            #   ② 短标题的词**全被**长标题覆盖（覆盖率为 1），且短标题词数 ≥3
            _a, _b = _PREFIX_RE.sub("", title), _old_title
            _covered = False
            if _a and _b:
                if (_a in _b or _b in _a) and min(len(_a), len(_b)) >= max(len(_a), len(_b)) * 0.5:
                    _covered = True
                else:
                    _short, _long = ((_a, _b) if len(_a) <= len(_b) else (_b, _a))
                    _st = brain.terms(_short)
                    if len(_st) >= 3 and _st and _st <= brain.terms(_long):
                        _covered = True
            if _jac >= 0.75 or _covered:
                old_body = str(old.get("body") or "")
                if body and body not in old_body:
                    old["body"] = (old_body + "\n\n" + body).strip()
                old["points"] = _dedupe((old.get("points") or []) + list(points or []))
                old["tags"] = _dedupe((old.get("tags") or []) + list(tags or []))
                old["entities"] = _dedupe((old.get("entities") or []) + list(entities or []))
                old["source_ids"] = _dedupe((old.get("source_ids") or []) + list(source_ids or []))
                old["topic"] = old.get("topic") or topic
                old["updated"] = brain.now_ts()
                old["version"] = int(old.get("version", 1)) + 1
                old.setdefault("history", []).append(
                    {"ts": old["updated"], "why": "写入时合并相似条目", "version": old["version"]})
                save_knowledge(rows)
                return old, "merged"

        # 审核闸：AI 来源默认 pending（防幻觉直接沉淀），显式 review 优先
        if review is not None:
            status = review
        elif source == "ai":
            status = "pending"
        else:
            status = "confirmed"
        rec = _new_knowledge(title, body, topic, points, tags, entities, source_ids,
                             confidence, status=status)
        rows.append(rec)
        save_knowledge(rows)
    return rec, "created"


def _new_knowledge(title, body, topic="", points=None, tags=None, entities=None,
                   source_ids=None, confidence=0.8, status="confirmed") -> dict:
    now = brain.now_ts()
    return {
        "id": _uid("k_", title),
        "title": title,
        "topic": (topic or "未分类").strip(),
        "body": body,
        "points": _dedupe(list(points or [])),
        "tags": _dedupe(list(tags or [])),
        "entities": _dedupe(list(entities or [])),
        "source_ids": _dedupe(list(source_ids or [])),
        "confidence": max(0.0, min(1.0, float(confidence))),
        "status": status,          # confirmed 已确认 / pending 待审核（AI 整理产出）/ discarded 废弃
        "pinned": False,
        "version": 1,
        "created": now,
        "updated": now,
        "history": [{"ts": now, "why": "创建", "version": 1}],
    }


def list_knowledge(topic: str | None = None, limit: int = 50,
                   include_discarded: bool = False) -> list:
    rows = load_knowledge()
    if not include_discarded:
        rows = [r for r in rows if r.get("status") != "discarded"]
    if topic:
        rows = [r for r in rows if r.get("topic") == topic]
    return sorted(rows, key=lambda r: (r.get("pinned", False), r.get("updated", 0)), reverse=True)[:limit]


def knowledge_pending() -> list:
    """待审核的知识（多由 knowledge tidy 的 AI 整理产出，可能含幻觉，需人工过目）。"""
    return [r for r in load_knowledge() if r.get("status") == "pending"]


def set_knowledge_status(kid: str, status: str) -> dict | None:
    if status not in ("confirmed", "pending", "discarded"):
        raise ValueError(f"未知状态：{status}")
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        rec = next((r for r in rows if r["id"] == kid), None)
        if not rec:
            return None
        rec["status"] = status
        rec["updated"] = brain.now_ts()
        rec.setdefault("history", []).append(
            {"ts": rec["updated"], "why": f"状态改为 {status}", "version": int(rec.get("version", 1))})
        save_knowledge(rows)
    return rec


# 知识证据分级（借鉴 MisakaNet E0–E4）：一条结论有多少"被验证过"的凭据，
# 决定它在检索里的可信权重与可否被自动改写。等级只升不降（想降级走废弃重写）。
#   E0 一家之言（刚写进来，没人验证过）
#   E1 亲自验证（跑通过 / 实测确认过一次）
#   E2 复现验证（不同场景/时间再次确认）
#   E3 多方印证（有来源记忆/外部引用佐证，或多次复现）
#   E4 长期铁律（E3 且历经数月未被打脸，几乎不可自动改写）
EVIDENCE_LEVELS = ("E0", "E1", "E2", "E3", "E4")
# 检索时按等级给的加分（E4 的结论应该先被看到）
_EVIDENCE_BOOST = {"E0": 0.0, "E1": 0.02, "E2": 0.04, "E3": 0.06, "E4": 0.08}


def knowledge_verify(kid: str, note: str = "", level: str | None = None) -> dict:
    """给知识条目记一次"验证"：等级自动+1（或显式指定），E4 封顶。

    note 写这次验证怎么做的（跑通了什么 / 哪个场景复现 / 什么佐证），
    会进 history 可溯源。
    """
    if level is not None and level not in EVIDENCE_LEVELS:
        raise ValueError(f"等级只能是 {'/'.join(EVIDENCE_LEVELS)}")
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        rec = next((r for r in rows if r["id"] == kid), None)
        if not rec:
            raise KeyError(f"没有这条知识：{kid}")
        cur = rec.get("evidence_level", "E0")
        if cur not in EVIDENCE_LEVELS:
            cur = "E0"
        new = level if level else EVIDENCE_LEVELS[min(EVIDENCE_LEVELS.index(cur) + 1, 4)]
        if new == cur:
            rec.setdefault("history", []).append(
                {"ts": brain.now_ts(), "why": f"验证但等级已封顶（{cur}）"
                 + (f"：{note}" if note else ""), "version": int(rec.get("version", 1))})
        else:
            rec["evidence_level"] = new
            rec["verified_count"] = int(rec.get("verified_count", 0)) + 1
            rec["last_verified"] = brain.now_ts()
            rec.setdefault("history", []).append(
                {"ts": brain.now_ts(), "why": f"验证升级 {cur}→{new}"
                 + (f"：{note}" if note else ""), "version": int(rec.get("version", 1))})
        rec["updated"] = brain.now_ts()
        save_knowledge(rows)
    return rec


def search_knowledge(query: str, k: int = 8) -> list:
    rows = load_knowledge()
    if not rows or not (query or "").strip():
        return []
    q = brain.terms(query)
    docs = [_kdoc(r) for r in rows]
    idf = brain.build_idf(docs)
    out = []
    for rec, doc in zip(rows, docs):
        if rec.get("status") == "discarded":
            continue
        score = brain.relevance(q, doc, idf)
        if score <= 0:
            continue   # dormant 相位只在真命中时出现，不占默认召回位
        phase = knowledge_fade_phase(rec)
        if phase == "dormant":
            score = min(score, 0.4)   # 休眠条目关键词命中也给，但压到低位，只作线索
        elif phase == "fading":
            score = max(0.02, score - _FADE_PENALTY)
        if rec.get("pinned") and score > 0:
            score = min(1.0, score + 0.05)
        # 证据等级加分：被验证过的结论优先被看到（E0 不加分）
        boost = _EVIDENCE_BOOST.get(rec.get("evidence_level", "E0"), 0.0)
        if boost and score > 0.02:
            score = min(1.0, score + boost)
        if score > 0.02:
            out.append((rec, score))
    out.sort(key=lambda x: x[1], reverse=True)
    return out[:k]


def update_knowledge(kid: str, **fields) -> dict:
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        rec = next((r for r in rows if r["id"] == kid), None)
        if not rec:
            raise KeyError(f"没有这条知识：{kid}")
        for key in ("title", "topic", "body"):
            if fields.get(key) is not None:
                rec[key] = str(fields[key]).strip()
        for key in ("points", "tags", "entities"):
            if fields.get(key) is not None:
                rec[key] = _dedupe(list(fields[key]))
        if fields.get("confidence") is not None:
            rec["confidence"] = max(0.0, min(1.0, float(fields["confidence"])))
        if fields.get("pinned") is not None:
            rec["pinned"] = bool(fields["pinned"])
        rec["updated"] = brain.now_ts()
        rec["version"] = int(rec.get("version", 1)) + 1
        rec.setdefault("history", []).append({"ts": rec["updated"], "why": "编辑", "version": rec["version"]})
        save_knowledge(rows)
    return rec


def delete_knowledge(kid: str) -> bool:
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        keep = [r for r in rows if r["id"] != kid]
        if len(keep) == len(rows):
            return False
        save_knowledge(keep)
    return True


def rebuild_index(rows: list | None = None, force: bool = False) -> dict:
    rows = load_knowledge() if rows is None else rows
    newest = max((r.get("updated") or r.get("created") or 0 for r in rows), default=0)
    if not force and INDEX_FILE.exists():
        try:
            old = json.loads(INDEX_FILE.read_text(encoding="utf-8-sig"))
        except Exception:
            old = None
        if (old and old.get("ids") == [r["id"] for r in rows]
                and old.get("total") == len(rows) and old.get("data_stamp") == newest):
            return old
    topics, tags, entities = {}, {}, {}
    for r in rows:
        topics[r.get("topic", "未分类")] = topics.get(r.get("topic", "未分类"), 0) + 1
        for t in r.get("tags") or []:
            tags[t] = tags.get(t, 0) + 1
        for e in r.get("entities") or []:
            entities[e] = entities.get(e, 0) + 1
    idx = {
        "updated": brain.now_ts(),
        "data_stamp": newest,
        "total": len(rows),
        "topics": dict(sorted(topics.items(), key=lambda x: x[1], reverse=True)),
        "tags": dict(sorted(tags.items(), key=lambda x: x[1], reverse=True)[:60]),
        "entities": dict(sorted(entities.items(), key=lambda x: x[1], reverse=True)[:60]),
        "ids": [r["id"] for r in rows],
    }
    if brain.READONLY:
        return idx  # 只读=只能读不能写：统计/列表不该把索引写盘
    try:
        brain.atomic_json(INDEX_FILE, idx)
    except OSError:
        pass  # 索引只是缓存，写不了也不影响读写知识本体
    return idx


def knowledge_stats() -> dict:
    rows = [r for r in load_knowledge() if r.get("status") != "discarded"]
    idx = rebuild_index(rows)
    return {
        "total": len(rows),
        "topics": idx["topics"],
        "tags": list(idx["tags"].items())[:8],
        "words": sum(len(str(r.get("body") or "")) for r in rows),
        "pinned": sum(1 for r in rows if r.get("pinned")),
        "pending": sum(1 for r in rows if r.get("status") == "pending"),
        "fade": {p: sum(1 for r in rows if knowledge_fade_phase(r) == p)
                 for p in ("active", "fading", "dormant")},
    }


def tidy_knowledge() -> dict:
    """机械整理：找相似簇、无主题、无标签、过短条目，产出 pending.json 交给 LLM 压缩。

    O(n²) 相似度比较在锁外完成：先持锁快照知识库，算完再拿锁把报告写盘，
    不让耗时计算长时间占着跨进程写锁阻塞其他读写方。
    """
    with brain._locked(KNOWLEDGE_FILE):
        rows = [r for r in load_knowledge()
                if r.get("status") != "discarded" and r.get("id")]   # 缺 id 的畸形条目直接跳过
    if not rows:
        return {"task_id": None, "clusters": [], "untagged": [], "no_topic": [], "short": [],
                "message": "知识库还是空的"}

    docs = {r["id"]: _kdoc(r) for r in rows}
    parent = {r["id"]: r["id"] for r in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    ids = list(docs)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if brain.jaccard(docs[a], docs[b]) >= _SIM_DOC:
                union(a, b)

    groups = {}
    for r in rows:
        groups.setdefault(find(r["id"]), []).append(r)

    clusters = []
    for members in groups.values():
        if len(members) > 1:
            clusters.append({
                "ids": [m["id"] for m in members],
                "titles": [m.get("title", "") for m in members],
                "hint": "这些条目在讲同一件事，建议合并成一条更准确的知识。",
                "texts": [{"id": m["id"], "title": m.get("title", ""),
                           "body": _clip(m.get("body", ""), 160),
                           "points": m.get("points", []), "tags": m.get("tags", [])}
                          for m in members],
            })

    report = {
        "task_id": _uid("tidy_", "knowledge"),
        "at": brain.now_ts(),
        "stats": knowledge_stats(),
        "clusters": clusters,
        "untagged": [{"id": r["id"], "title": r.get("title", "")} for r in rows
                     if not r.get("tags")],
        "no_topic": [{"id": r["id"], "title": r.get("title", "")} for r in rows
                     if r.get("topic") in ("", "未分类", None)],
        "short": [{"id": r["id"], "title": r.get("title", ""),
                   "len": len(str(r.get("body") or ""))}
                  for r in rows if len(str(r.get("body") or "")) < 40],
        "apply_schema": {
            "task_id": "tidy_...",
            "merge": [{"ids": ["k_..."], "title": "", "topic": "", "body": "",
                       "points": [], "tags": [], "entities": []}],
            "update": [{"id": "k_...", "topic": "", "tags": [], "body": ""}],
            "create": [{"title": "", "topic": "", "body": "",
                        "points": [], "tags": [], "entities": []}],
            "delete": ["k_..."],
            "note": "为什么这样整理，一句话",
        },
    }
    KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)
    brain.atomic_json(KNOWLEDGE_DIR / "pending.json", report)
    return report


def apply_tidy(result: dict) -> dict:
    with brain._locked(KNOWLEDGE_FILE):
        rows = load_knowledge()
        by_id = {r["id"]: r for r in rows}
        done = {"merged": 0, "updated": 0, "created": 0, "deleted": 0}

        removed = set()
        for op in result.get("merge") or []:
            ids = _dedupe([i for i in (op.get("ids") or []) if i in by_id])
            if not ids:
                continue
            base = by_id[ids[0]]
            for other_id in ids[1:]:
                if other_id == base["id"]:
                    continue   # 重复 id 不能把 base 自己当"被合并者"删掉
                other = by_id[other_id]
                other_body = str(other.get("body") or "")
                base_body = str(base.get("body") or "")
                if other_body and other_body not in base_body:
                    base["body"] = (base_body + "\n\n" + other_body).strip()
                base["points"] = _dedupe((base.get("points") or []) + (other.get("points") or []))
                base["tags"] = _dedupe((base.get("tags") or []) + (other.get("tags") or []))
                base["entities"] = _dedupe((base.get("entities") or []) + (other.get("entities") or []))
                base["source_ids"] = _dedupe((base.get("source_ids") or []) + (other.get("source_ids") or []))
                base["confidence"] = max(float(base.get("confidence", 0.8)), float(other.get("confidence", 0.8)))
                removed.add(other_id)
            for key in ("title", "topic", "body"):
                if op.get(key):
                    base[key] = op[key]
            for key in ("points", "tags", "entities"):
                if op.get(key):
                    base[key] = _dedupe(op[key])
            base["updated"] = brain.now_ts()
            base["version"] = int(base.get("version", 1)) + 1
            base["status"] = "pending"   # AI 动过的东西一律先待审核，别让它直接沉淀
            base.setdefault("history", []).append(
                {"ts": base["updated"], "why": "知识整理：合并 " + str(len(ids)) + " 条", "version": base["version"]})
            done["merged"] += 1

        for op in result.get("update") or []:
            rec = by_id.get(op.get("id"))
            if not rec:
                continue
            for key in ("title", "topic", "body"):
                if op.get(key):
                    rec[key] = op[key]
            for key in ("points", "tags", "entities"):
                if op.get(key):
                    rec[key] = _dedupe(op[key])
            rec["updated"] = brain.now_ts()
            rec["version"] = int(rec.get("version", 1)) + 1
            rec["status"] = "pending"   # AI 更新过 → 待审核
            rec.setdefault("history", []).append(
                {"ts": rec["updated"], "why": "知识整理：更新", "version": rec["version"]})
            done["updated"] += 1

        for op in result.get("create") or []:
            if not (op.get("title") or op.get("body")):
                continue
            title = (op.get("title") or "").strip() or _clip(op.get("body", ""), 24)
            rec = _new_knowledge(title, op.get("body", ""), op.get("topic", ""),
                                 op.get("points"), op.get("tags"), op.get("entities"),
                                 status="pending")   # AI 新建 → 待审核，别让幻觉直接入库
            rows.append(rec)
            by_id[rec["id"]] = rec
            done["created"] += 1

        for kid in result.get("delete") or []:
            if kid in by_id:
                removed.add(kid)

        rows = [r for r in rows if r["id"] not in removed]
        save_knowledge(rows)
        # 统计真实从库里消失的条数（含合并被吃掉的那 X-1 条），别只报 delete 清单
        done["deleted"] = len(removed)
        # v4 #32：知识整理（合并/更新/新建/删除）生效审计
        if any(done.values()):
            brain.audit_log("ai", "apply_tidy", "knowledge.jsonl",
                            " ".join(f"{k}={v}" for k, v in done.items()))

    pending = KNOWLEDGE_DIR / "pending.json"
    if pending.exists():
        try:
            data = _read_json(pending)
            data["applied_at"] = brain.now_ts()
            data["applied_result"] = done
            brain.atomic_json(pending, data)
        except Exception as _e:
            core.log_event("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    return done


def tidy_state() -> dict | None:
    path = KNOWLEDGE_DIR / "pending.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if data.get("applied_at"):
        return None
    return data


# ---------------------------------------------------------------- 笔记 / 日志

def load_notes() -> list:
    raw = brain.read_jsonl(NOTES_FILE)
    good = [r for r in raw if isinstance(r, dict) and r.get("id")]
    if len(good) != len(raw):
        brain.log_event("growth",
                        f"load_notes 跳过 {len(raw) - len(good)} 条畸形条目",
                        level="warning")
    return good


def save_notes(rows: list) -> None:
    with brain._locked(NOTES_FILE):
        brain.write_jsonl(NOTES_FILE, rows)


# ------------------------------------------------- LS3-261 journal 幂等 upsert
# 根因（2026-12-17 实测）：journal 分支是"按 (type,date,title) 全等的读-改-写"，
# 命中同标题同日就走更新分支——但更新分支里只有"以 12月X日 周Y 起笔"的新版正文
# 才算整篇替换，其余按长度比：新正文比旧短，就把**整篇新正文原样追加**到旧正文
# 末尾。于是同一篇日记里叠出两遍完整叙述（实测 n_9f10986158：491 字 =
# "35件事"版 + "33件事"版拼在一起）。行级多篇来自 append_same_day=False
# （note write --new / 面板 append:false）绕过全部去重，以及 v6.20.2 之前
# force=True 的 `append_same_day=not force` 写法。
# 现在：journal 以 (date, type) 为唯一键做幂等 upsert——一天只认一篇，
# 重跑只更新那一篇；正文合并永远按"段"处理，同一段不会在同一篇里出现两次。
_DIARY_V2_RE = re.compile(r"^\d{1,2}月\d{1,2}日\s*周")
# 同日重编判定阈值：旧篇段落被新篇"覆盖"到这个比例，就认定"这是同一篇的重编"，
# 整篇换新（否则"35件事/33件事"两版会像打补丁一样并排留着）。
_DIARY_REGEN_OVERLAP = 0.34
# 段落"同一件事"阈值（2026-12-17 拿真实重复日记实测标定）：
#   同一天重编的对应段落 ≈ 0.33~1.00（"35件事" vs "33件事" = 0.375，
#   "理智 76.5" vs "78.6" = 0.953），不同天的段落 ≤ 0.41。
# 字符级相似度到这个值，就当作"同一段的另一种说法"，只保留最新那份。
_BLOCK_SAME_STORY = 0.34
# 短段不按相似度判重（"今天做了 B 事。" vs "今天做了 C 事。" 相似度有 0.45，
# 但它们显然是两件事）——只有两段都不短于这个字数，才信相似度。
_BLOCK_SIM_MIN_CHARS = 16
# 日记脚手架：日期行 / 收尾的"HH:MM 记" / "（理智…）"一行——每次重编都会重新生成，
# 不算"独立内容"，重编时不留旧版（否则每 force 一次就多一行"19:03 记"）。
_DIARY_SCAFFOLD_RE = re.compile(
    r"^(?:[　\s]*（理智|\d{1,2}:\d{2}\s*记$|\d{1,2}月\d{1,2}日\s*周)")


def _is_diary_scaffold(block: str) -> bool:
    return bool(_DIARY_SCAFFOLD_RE.match((block or "").strip()))


def _diary_v2(body: str) -> bool:
    """正文是否是 v6.32.1 之后的新版日记（"12月11日 周五"起笔）。"""
    return bool(_DIARY_V2_RE.match((body or "").strip()))


def _note_blocks(text: str) -> list:
    """按空行切段——日记正文的段落单位（diary_voice 用 \\n\\n 连接）。"""
    src = (text or "").replace("\r\n", "\n")
    return [b.strip() for b in re.split(r"\n\s*\n", src) if b.strip()]


def _block_key(block: str) -> str:
    return re.sub(r"\s+", "", str(block or ""))


def _dedupe_blocks(blocks) -> list:
    """段落级去重，保留首次出现的顺序。"""
    seen, out = set(), []
    for b in blocks:
        k = _block_key(b)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(b)
    return out


def _block_similar(a: str, b: str) -> float:
    """两段正文的字符级相似度（0~1）。"""
    from difflib import SequenceMatcher
    return SequenceMatcher(None, _block_key(a), _block_key(b)).ratio()


def _covered(block: str, others) -> bool:
    """这段是不是"已经被 others 里某段表达过"（同段或同一件事的另一种说法）。"""
    kb = _block_key(block)
    for other in others:
        ko = _block_key(other)
        if kb == ko:
            return True
        # 短段只认完全相同，不比相似度（否则"今天做了B事"会盖住"今天做了C事"）
        if min(len(kb), len(ko)) < _BLOCK_SIM_MIN_CHARS:
            continue
        if _block_similar(block, other) >= _BLOCK_SAME_STORY:
            return True
    return False


def _orphan_blocks(old_blocks, new_blocks) -> list:
    """旧篇里"新篇完全没表达过"的段落——重编时不能跟着一起丢的独立内容。

    日记自己的脚手架（日期行 / "HH:MM 记" / "（理智…）"）不算内容：每次重编都会
    重新生成，留着只会越叠越多。
    """
    return [b for b in old_blocks
            if not _is_diary_scaffold(b) and not _covered(b, new_blocks)]


def merge_journal_body(old_body: str, new_body: str,
                       append_same_day: bool = True) -> tuple:
    """同日日记正文合并，返回 (正文, 方式)。

    方式 ∈ replace（整篇替换）/ same（无变化）/ merge（旧篇差异段并入）。
    硬约束：同一段正文不会在同一篇里出现两次（含"同一件事的另一种说法"）。

    判定顺序：
      1. --new / 面板 append:false → 整篇替换（"立刻重编这一篇"，不是再开一篇）；
      2. 旧篇是旧版模板腔、新篇是新版叙述 → 整篇替换；
      3. 新旧都是同一天的日记重编（新版格式，或旧篇大半段落被新篇覆盖）→
         用新篇替换，但旧篇里"新篇完全没提"的独立内容仍保留（不轻易丢东西）；
      4. 其余情况（当天追加的另一段内容）→ 旧篇全留 + 只补旧篇没有的差异段。
    """
    old = (old_body or "").strip()
    new = (new_body or "").strip()
    if not old:
        return new, "replace"
    if not new or _block_key(old) == _block_key(new):
        return old, "same"
    # --new / 面板 append:false：语义是"立刻重编这一篇"，不是"一天再开一篇"
    if not append_same_day:
        return new, "replace"
    if _diary_v2(new) and not _diary_v2(old):
        # 旧版模板腔 → 新版叙述：整篇换掉，别把旧模板留在下面
        return new, "replace"
    old_blocks = _dedupe_blocks(_note_blocks(old))
    new_blocks = _dedupe_blocks(_note_blocks(new))
    if not new_blocks:
        return old, "same"
    covered = sum(1 for b in old_blocks if _covered(b, new_blocks))
    overlap = covered / max(1, len(old_blocks))
    if _diary_v2(new) or overlap >= _DIARY_REGEN_OVERLAP:
        # 同一篇的重编：整篇换新，但保住旧篇里"独立成段、新篇没提"的内容
        orphans = _orphan_blocks(old_blocks, new_blocks)
        out = _dedupe_blocks(new_blocks + orphans)
        return "\n\n".join(out), ("replace" if not orphans else "merge")
    # 旧篇全留，新篇只补旧篇没有的段（首次内容 + 追加差异段）
    merged = old_blocks + [b for b in new_blocks if not _covered(b, old_blocks)]
    return "\n\n".join(_dedupe_blocks(merged)), "merge"


def write_note(kind: str, title: str, body: str, mood: str = "", tags=None,
               memory_ids=None, append_same_day: bool = True) -> tuple:
    if kind not in NOTE_KINDS:
        # LS3-DIARY-FIX：不静默改判——静默归成 journal 会让非日记内容污染日记区，
        # 而且事后看不出来。保留原 kind 并留痕，方便排查。
        brain.log_event("growth", f"write_note 收到未知 kind={kind!r}，已按原样保存",
                        level="warn")
    kind = str(kind or "journal")
    body = (body or "").strip()
    title = (title or "").strip() or _clip(body, 20) or "无题"
    today = _today()
    # 读-改-写整段加锁（save_notes 用同一把锁，可重入）：避免并发写笔记互相覆盖
    with brain._locked(NOTES_FILE):
        rows = load_notes()
        if kind == "journal":
            # LS3-261：(date, type) 幂等 upsert——journal 一天一篇。
            # 正本固定为"当天最早创建的那条"（created 永不改，保证每次重跑都命中同一篇）；
            # 历史上已经重复出来的同一天其它条目保持原样不动（删除一律进垃圾桶，
            # 由 note dedupe 出报告，不在写路径里偷偷删）。
            _same_day = sorted((r for r in rows
                                if r.get("type") == "journal" and r.get("date") == today),
                               key=lambda r: r.get("created") or 0)
            if _same_day:
                hit = _same_day[0]
                merged_body, mode = merge_journal_body(hit.get("body", ""), body,
                                                       append_same_day)
                hit["body"] = merged_body
                if not str(hit.get("title") or "").strip():
                    hit["title"] = title
                hit["mood"] = mood or hit.get("mood", "")
                hit["tags"] = _dedupe((hit.get("tags") or []) + list(tags or []))
                hit["memory_ids"] = _dedupe((hit.get("memory_ids") or []) + list(memory_ids or []))
                hit["updated"] = brain.now_ts()
                save_notes(rows)
                return hit, "unchanged" if mode == "same" else "updated"

        now = brain.now_ts()
        rec = {
            "id": _uid("n_", title),
            "date": today,
            "type": kind,
            "title": title,
            "body": body,
            "mood": mood or "",
            "tags": _dedupe(list(tags or [])),
            "memory_ids": _dedupe(list(memory_ids or [])),
            "created": now,
            "updated": now,
        }
        rows.append(rec)
        save_notes(rows)
    return rec, "created"


def dedupe_report() -> dict:
    """LS3-261：报告 journal 的历史重复，**只出报告、不删不写**。

    用户规矩：删除一律进垃圾桶，历史重复不许自动清理。所以这里只算：
    哪天重复、保留哪篇（正本=当天最早创建）、哪些条目的差异段会被并进来、
    合并后正文多少段/多少字、每篇自身有没有"整篇重复"的段。
    """
    rows = load_notes()
    groups: dict = {}
    for r in rows:
        if r.get("type") == "journal" and r.get("date"):
            groups.setdefault(str(r["date"]), []).append(r)
    days = []
    for date in sorted(groups):
        group = sorted(groups[date], key=lambda r: r.get("created") or 0)
        bodies = [str(r.get("body") or "").strip() for r in group]
        merged = bodies[0]
        for b in bodies[1:]:
            merged, _m = merge_journal_body(merged, b, True)
        inside = []
        for r, b in zip(group, bodies):
            # 按"行"检测篇内重复：新版日记是单换行分行（"12月X日"日期行 + 段落），
            # 光按空行切段太粗——n_9f10986158 那种"一篇里叠了两遍"就是行级重复。
            lines = [ln.strip() for ln in b.splitlines() if ln.strip()]
            uniq = _dedupe_blocks(lines)
            if len(uniq) != len(lines):
                inside.append({"id": r.get("id"), "lines": len(lines),
                               "unique_lines": len(uniq),
                               "duplicate_lines": len(lines) - len(uniq)})
        if len(group) == 1 and not inside:
            continue
        days.append({
            "date": date,
            "count": len(group),
            "keep": group[0].get("id"),
            "keep_title": group[0].get("title"),
            "drop_rows": [r.get("id") for r in group[1:]],
            "ids": [r.get("id") for r in group],
            "titles": [r.get("title") for r in group],
            "chars_before": sum(len(b) for b in bodies),
            "chars_after": len(merged),
            "blocks_before": sum(len(_note_blocks(b)) for b in bodies),
            "blocks_after": len(_note_blocks(merged)),
            "duplicate_inside": inside,
            "merged_body": merged,
        })
    return {
        "dry_run": True,
        "journal_rows": sum(len(v) for v in groups.values()),
        "journal_days": len(groups),
        "duplicate_days": [d["date"] for d in days],
        "days": days,
    }


def update_note(nid: str, **fields) -> dict:
    with brain._locked(NOTES_FILE):
        rows = load_notes()
        rec = next((r for r in rows if r["id"] == nid), None)
        if not rec:
            raise KeyError(f"没有这条笔记：{nid}")
        for key in ("title", "body", "mood"):
            if fields.get(key) is not None:
                rec[key] = str(fields[key]).strip()
        for key in ("tags", "memory_ids"):
            if fields.get(key) is not None:
                rec[key] = _dedupe(list(fields[key]))
        rec["updated"] = brain.now_ts()
        save_notes(rows)
    return rec


def delete_note(nid: str) -> bool:
    with brain._locked(NOTES_FILE):
        rows = load_notes()
        keep = [r for r in rows if r["id"] != nid]
        if len(keep) == len(rows):
            return False
        save_notes(keep)
        return True


def list_notes(kind: str | None = None, days: int | None = None, limit: int = 60) -> list:
    rows = load_notes()
    if kind:
        rows = [r for r in rows if r.get("type") == kind]
    if days is not None:
        ts = brain.now_ts()
        if days == 0:
            # 只看今天：从本地时区当天零点算起，而不是"此刻往前 0 天"（那恒为空）
            lt = time.localtime(ts)
            floor = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
        else:
            floor = ts - days * brain.DAY
        rows = [r for r in rows if r.get("created", 0) >= floor]
    return sorted(rows, key=lambda r: r.get("created", 0), reverse=True)[:limit]


def search_notes(query: str, k: int = 10) -> list:
    rows = load_notes()
    if not rows or not (query or "").strip():
        return []
    q = brain.terms(query)
    docs = [brain.terms(" ".join([str(r.get("title") or "") * 2, str(r.get("body") or ""),
                                  " ".join(str(t) for t in (r.get("tags") or []))])) for r in rows]
    idf = brain.build_idf(docs)
    out = [(r, brain.relevance(q, d, idf)) for r, d in zip(rows, docs)]
    out = [x for x in out if x[1] > 0.02]
    out.sort(key=lambda x: x[1], reverse=True)
    return out[:k]


def note_stats() -> dict:
    rows = load_notes()
    by_type = {}
    for r in rows:
        by_type[r.get("type", "journal")] = by_type.get(r.get("type", "journal"), 0) + 1
    days = {}
    for r in rows:
        days[r.get("date", "")] = days.get(r.get("date", ""), 0) + 1
    return {
        "total": len(rows),
        "by_type": by_type,
        "days": len(days),
        "last": max((r.get("created", 0) for r in rows), default=0),
        "words": sum(len(str(r.get("body") or "")) for r in rows),
    }


# ---------------------------------------------------------------- 回看（同月同日）
def _parse_day(text) -> time.struct_time | None:
    try:
        return time.strptime(str(text or "").strip()[:10], "%Y-%m-%d")
    except Exception:
        return None


def lookback_notes(today: str | None = None, limit: int = 3) -> list:
    """找出"往年同一天"的旧日记（只读，不改任何数据）。

    排序优先级：去年今天（年差>=1 且同月）> 上个月今天 > 更早的同月同日。
    每条返回 {nid, date, title, body, mood, gap_days, label}。
    """
    base = _parse_day(today or _today())
    if base is None:
        return []
    now_ts_ = time.mktime(base)
    picked = []
    for r in load_notes():
        if str(r.get("type")) != "journal":
            continue
        d = _parse_day(r.get("date"))
        if d is None or d.tm_mday != base.tm_mday:
            continue
        gap = int((now_ts_ - time.mktime(d)) // 86400)
        if gap <= 0:                      # 今天的、或日期在未来的，都不算"回看"
            continue
        yd = base.tm_year - d.tm_year
        if yd >= 1 and d.tm_mon == base.tm_mon:
            rank, label = 0, "去年今天" if yd == 1 else f"{yd} 年前今天"
        elif yd == 0 and (base.tm_mon - d.tm_mon) == 1:
            rank, label = 1, "上个月今天"
        else:
            rank, label = 2, str(r.get("date") or "")
        picked.append((rank, gap, {
            "nid": r.get("id"), "date": r.get("date"),
            "title": r.get("title") or "", "body": r.get("body") or "",
            "mood": r.get("mood") or "", "gap_days": gap, "label": label,
        }))
    picked.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in picked[:max(1, int(limit or 1))]]


# ---------------------------------------------------------------- 笔记 → 记忆提升
_PROMOTE_KINDS = (
    ("mistake", ("踩坑", "翻车", "教训", "失误")),
    ("preference", ("我喜欢", "别用", "优先选")),
    ("habit", ("每次都", "例行", "照旧")),
)


def promote_note(nid: str, dry_run: bool = False) -> dict:
    """把一条笔记提升成长期记忆（幂等：已提升过就跳过）。"""
    rec = next((r for r in load_notes() if r.get("id") == nid), None)
    if not rec:
        return {"ok": False, "error": f"没有这条笔记：{nid}"}
    tag = f"note:{nid}"
    kind = ""
    body = str(rec.get("body") or "")
    text = (str(rec.get("title") or "") + "\n" + body).strip()
    for k, keys in _PROMOTE_KINDS:
        if any(w in text for w in keys):
            kind = k
            break
    if not kind:
        kind = "episode" if str(rec.get("type") or "") in ("journal", "log") else "insight"
    if dry_run:
        return {"ok": True, "dry_run": True, "nid": nid, "kind": kind}
    try:
        import memory as _mem
        for m in _mem.load_all():
            if tag in (m.get("tags") or []):
                return {"ok": True, "skipped": True, "nid": nid, "kind": kind}
    except Exception:
        pass
    tags = ["笔记提升", tag]
    for t in (rec.get("tags") or []):
        if t not in tags:
            tags.append(t)
    try:
        import memory as _mem
        mem_id = _mem.remember(text or body or nid, kind, 0.6, tags, [], "user")
    except Exception as e:                                  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "nid": nid}
        _rec = mem_id[0] if isinstance(mem_id, (tuple, list)) and mem_id else mem_id
    return {"ok": True, "skipped": False, "nid": nid, "kind": kind,
            "memory_id": (_rec.get("id") if isinstance(_rec, dict) else str(_rec or ""))}


# ---------------------------------------------------------------- 知识复盘到期
def knowledge_review_due(days: int | None = None, limit: int = 50) -> list:
    """列出久未复盘的知识（只读）：超过 N 天没动过的条目。"""
    if days is None:
        try:
            days = int(brain.load_config().get("knowledge_review_days", 90) or 90)
        except Exception:
            days = 90
    days = max(1, int(days))
    span = days * 86400
    now = brain.now_ts()
    out = []
    for r in load_knowledge():
        if str(r.get("status") or "") == "discarded":
            continue
        last = (r.get("reviewed_at") or r.get("last_verified")
                or r.get("updated") or r.get("created") or 0)
        try:
            last = float(last or 0)
        except Exception:
            last = 0.0
        over = now - last
        if over > span:
            out.append({"id": r.get("id"), "title": r.get("title") or "",
                        "days_over": int((over - span) // 86400),
                        "status": r.get("status") or ""})
    out.sort(key=lambda x: -x["days_over"])
    return out[:max(1, int(limit or 1))]


def digest(days: int = 7) -> str:
    """给 AI 的成长素材包：最近发生了什么、学到什么、写了什么。"""
    now = brain.now_ts()
    floor = now - days * brain.DAY
    mems = [m for m in brain.load_all() if brain._num(m.get("created"), 0) >= floor]
    kds = [k for k in load_knowledge() if brain._num(k.get("updated"), 0) >= floor]
    nts = [n for n in load_notes() if brain._num(n.get("created"), 0) >= floor]
    sks = list_skills()
    evo = [r for r in load_evolution() if brain._num(r.get("ts"), 0) >= floor]

    lines = [f"# 成长素材 · 最近 {days} 天", "",
             f"- 新记忆 {len(mems)} 条，知识变动 {len(kds)} 条，笔记 {len(nts)} 条，技能 {len(sks)} 个，"
             f"自我进化 {len(evo)} 次"]
    if mems:
        lines += ["", "## 值得回看的记忆"]
        for m in sorted(mems, key=lambda x: x.get("importance", 0), reverse=True)[:12]:
            lines.append(f"- ({m.get('kind')}/{m.get('importance')}) {brain.display_text(m)}")
    if kds:
        lines += ["", "## 知识变动"]
        for k in sorted(kds, key=lambda x: x.get("updated", 0), reverse=True)[:8]:
            lines.append(f"- [{k.get('topic')}] {k.get('title')}（v{k.get('version')}）")
    if nts:
        lines += ["", "## 最近写下的笔记"]
        for n in sorted(nts, key=lambda x: x.get("created", 0), reverse=True)[:8]:
            lines.append(f"- {n.get('date')} [{n.get('type')}] {n.get('title')}：{_clip(n.get('body', ''), 80)}")
    if sks:
        lines += ["", "## 我写过的技能"]
        for s in sks:
            lines.append(f"- {s['name']}（v{s.get('version', 1)}）{s.get('description', '')[:60]}")
    if evo:
        lines += ["", "## 最近的自我进化"]
        for e in sorted(evo, key=lambda x: x.get("ts", 0), reverse=True)[:8]:
            lines.append(f"- {e.get('date')} [{e.get('kind')}] {e.get('title')}：{_clip(e.get('detail', ''), 80)}")
    lines += ["", "## 写复盘时回答这三个问题",
              "1. 这段时间我对待用户的方式，哪里更好了？哪里还急？",
              "2. 哪条旧判断被新事实推翻了？",
              "3. 下一个想练的能力是什么？",
              "", "把答案写进成长笔记：",
              f'python scripts/brain.py note write "第 N 次复盘" --type growth --body "..." --tags 成长,复盘',
              "", "把这次真正改掉的东西记进进化日志：",
              'python scripts/brain.py evolve log "标题" --kind thinking --detail "改了什么、为什么、怎么验证"']
    return "\n".join(lines)


# ---------------------------------------------------------------- 扩展模块
# 技能 = 给别人复用的能力（SKILL.md 说明书）；扩展 = 我自己写进灵枢的可执行钩子。
# 扩展是纯 Python 文件，放在数据目录 ~/.brain-memory/extensions/，更新技能永不覆盖，想怎么写就怎么写。
# 约定（都可选）：DESC 一句话说明；inject(ctx) 返回文本并入每会话注入包；run(argv) 由 `ext run` 调用。

def _ext_path(name: str) -> Path:
    """解析扩展模块文件路径。

    扩展文件名允许下划线（例如手工放的 flow_helper.py），不能像技能名那样一律把
    下划线折成连字符，否则 list 里看得到、run/edit 却报「没有这个扩展模块」。
    顺序：原始名精确匹配 → slug 归一化 → 大小写/下划线不敏感扫描 → 返回归一化候选（供创建）。
    """
    raw = (name or "").strip()
    if not raw:
        raise ValueError("扩展模块名不能为空")
    # 先校验再拼路径——防止 "../evil" 这类穿越，resolve 后能指到 EXT_DIR 之外
    if "/" in raw or "\\" in raw or ".." in raw or ":" in raw:
        raise ValueError(f"非法扩展模块名：{raw}（不能含路径分隔符或 ..）")
    # 1) 原始名精确匹配（保留下划线）
    exact = EXT_DIR / (raw + ".py")
    if exact.is_relative_to(EXT_DIR) and exact.exists():
        return exact
    # 2) 归一化（大小写/空格/下划线→连字符）
    slug = _require_slug(raw)
    cand = EXT_DIR / (slug + ".py")
    if cand.is_relative_to(EXT_DIR) and cand.exists():
        return cand
    # 3) 大小写 / 下划线不敏感扫描，兜住 flow_helper 与 flow-helper 混用
    if EXT_DIR.is_dir():
        want = {raw.lower(), slug}
        for p in EXT_DIR.glob("*.py"):
            stem = p.stem.lower()
            if stem in want or stem.replace("_", "-") in want:
                return p
    return cand


def list_extensions() -> list:
    """列出扩展模块（数据目录 extensions/*.py，下划线开头的是内部文件不算）。"""
    if not EXT_DIR.is_dir():
        return []
    out = []
    for p in sorted(EXT_DIR.glob("*.py")):
        if p.name.startswith("_"):
            continue
        desc = ""
        try:
            m = re.search(r'^DESC\s*=\s*["\'](.+?)["\']\s*$', p.read_text(encoding="utf-8"), re.M)
            if m:
                desc = m.group(1)
        except OSError:
            pass
        out.append({"name": p.stem, "path": str(p), "desc": desc,
                    "size": p.stat().st_size, "mtime": p.stat().st_mtime})
    return out


def _load_ext(name: str):
    """加载一个扩展模块（任意名字隔离，不碰 sys.modules 里其他东西）。"""
    path = _ext_path(name)
    if not path.exists():
        raise KeyError(f"没有这个扩展模块：{name}（~/.brain-memory/extensions/{name}.py）")
    import importlib.util
    mod_name = f"lingshu_ext_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod   # 让 @dataclass / pickle / typing.get_type_hints 等能按模块名解析
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def ext_injections(ctx: dict | None = None) -> list:
    """收集所有扩展模块的 inject() 输出。单个模块坏了静默跳过，不影响灵枢本身。

    安全开关：扩展是任意 Python 代码，等于把每会话上下文交给 extensions/ 里的文件。
    默认不启用（config.json 里 extensions_enabled 缺省为 false）；未启用时只提示怎么开，
    不执行任何模块代码。"""
    out = []
    exts = list_extensions()
    if not exts:
        return out
    if not brain.load_config().get("extensions_enabled", False):
        core.log_event("ext", f"发现 {len(exts)} 个未启用的扩展模块（extensions_enabled=false），未执行其代码", level="info")
        return [("_disabled_hint",
                 "发现未启用扩展：extensions/ 里有扩展模块但默认未启用（安全考虑，扩展是任意代码）。"
                 "确认信任后运行 `config set extensions_enabled true` 开启。")]
    for info in exts:
        try:
            mod = _load_ext(info["name"])
            fn = getattr(mod, "inject", None)
            if callable(fn):
                txt = fn(ctx or {})
                if txt and str(txt).strip():
                    out.append((info["name"], str(txt).strip()[:800]))   # 截断，防撑爆注入预算
        except Exception as _e:
            core.log_event("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
    return out


def create_extension(name: str, desc: str = "", body: str = "", overwrite: bool = False) -> dict:
    """新建扩展模块：给一个能跑的模板，AI 拿到手改。自由，不设字数门槛。"""
    name = (name or "").strip().lower().replace(" ", "-")
    if not SLUG_RE.match(name):
        raise ValueError("扩展模块名只能用字母/数字/连字符/下划线/中文，例如 flow-helper")
    desc = re.sub(r"\s+", " ", (desc or "").strip())
    path = _ext_path(name)
    if path.exists() and not overwrite:
        raise FileExistsError(f"扩展 {name} 已存在；要改内容用 ext edit，要覆盖加 --force")
    body = (body or "").strip()
    if not body:
        desc_literal = json.dumps(desc or f"扩展 {name}，我自己写的钩子", ensure_ascii=False)
        body = (
            f"# 灵枢扩展模块：{name}\n"
            f"# 位置：~/.brain-memory/extensions/{name}.py（数据目录，更新技能永不覆盖，随便改）\n"
            f"# 约定（都可选）：\n"
            f"#   DESC = \"一句话说明\"\n"
            f"#   def inject(ctx: dict) -> str | None   # 返回的文本并入每会话注入包\n"
            f"#   def run(argv: list[str]) -> int       # 执行 `ext run {name} ...` 时调用\n"
            f"\n"
            f"DESC = {desc_literal}\n"
            f"\n"
            f"\n"
            f"def inject(ctx):\n"
            f"    # 需要每会话都提醒自己的事，在这里 return 一段话\n"
            f"    return None\n"
            f"\n"
            f"\n"
            f"def run(argv):\n"
            f"    print(f\"扩展 {name} 收到参数：{{argv}}\")\n"
            f"    return 0\n"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.rstrip() + "\n", encoding="utf-8")
    log_evolution("skill", f"新建扩展模块 {name}", desc or "AI 自己写的可执行钩子", [str(path)])
    return {"name": name, "path": str(path), "desc": desc}


def edit_extension(name: str, body: str | None = None, append: str | None = None) -> dict:
    """编辑扩展模块：--body 整体替换，--append 追加。读不到原文就退出码 2。"""
    path = _ext_path(name)
    if not path.exists():
        raise KeyError(f"没有这个扩展模块：{name}（~/.brain-memory/extensions/{name}.py）")
    if append:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n" + append.rstrip() + "\n")
        return {"name": name, "path": str(path), "appended": True}
    body = (body or "").strip()
    if not body:
        raise ValueError("ext edit 需要 --body（整体替换）或 --append（追加）")
    path.write_text(body.rstrip() + "\n", encoding="utf-8")
    return {"name": name, "path": str(path), "appended": False}


def check_extension(name: str) -> dict:
    """语法自检扩展模块：坏代码会被灵枢静默跳过，先查出来再说。"""
    path = _ext_path(name)
    if not path.exists():
        raise KeyError(f"没有这个扩展模块：{name}")
    try:
        # 用内置 compile 做语法检查：不落 __pycache__，只读数据目录下也能用
        src = path.read_text(encoding="utf-8-sig")
        compile(src, str(path), "exec")
        return {"name": name, "path": str(path), "ok": True}
    except SyntaxError as exc:
        return {"name": name, "path": str(path), "ok": False,
                "error": f"{exc.msg}（第 {exc.lineno} 行）"}
    except OSError as exc:
        return {"name": name, "path": str(path), "ok": False, "error": str(exc)}


def remove_extension(name: str) -> bool:
    path = _ext_path(name)
    if not path.exists():
        return False
    path.unlink()
    return True


# ---------------------------------------------------------------- 学习闭环
# 遇到不会的：先查知识库 → 没有就联网 → 结论写回知识库 → 卡点写笔记 → 做法固化成技能。

LEARN_LOOP = (
    "遇到不会的，按这个顺序走，别跳步：",
    "1) 先查自己：`learn ask \"你卡在哪\"`（知识库 → 笔记 → 记忆）",
    "2) 知识库有答案 → 直接用，不要重复搜",
    "3) 没有 → 联网搜索/读文档，拿到可验证的结论",
    "4) 把以后还用得上的结论写回知识库：`knowledge add`",
    "5) 把「怎么卡住的、怎么绕过去的」写进笔记：`note write --type log`",
    "6) 如果摸出了一套可复用的做法 → `skill new` 固化成工具，再 `evolve log` 记一笔",
)


def learn_ask(question: str, k: int = 6) -> dict:
    q = (question or "").strip()
    if not q:
        raise ValueError("先说清你卡在哪")
    ks = search_knowledge(q, k)
    ns = search_notes(q, k)
    ms = brain.recall(q, k=min(k, 5))
    return {
        "question": q,
        "knowledge": [{"id": r["id"], "title": r.get("title", ""), "topic": r.get("topic", ""),
                       "phase": knowledge_fade_phase(r),
                       "body": _clip(r.get("body", ""), 160 if knowledge_fade_phase(r) != "active" else 300),
                       "score": round(s, 3)} for r, s in ks],
        "notes": [{"id": r["id"], "title": r.get("title", ""), "type": r.get("type", ""),
                   "body": _clip(r.get("body", ""), 200), "score": round(s, 3)} for r, s in ns],
        "memories": [{"id": m["id"], "text": _clip(m.get("text", ""), 160)} for m, _, _ in ms],
        "has_answer": bool(ks),
    }


# ---------------------------------------------------------------- 自我进化

EVOLVE_KINDS = ("persona", "skill", "knowledge", "thinking", "self")


def load_evolution(limit: int | None = None) -> list:
    rows = brain.read_jsonl(EVOLUTION_FILE)
    rows.sort(key=lambda r: r["ts"] if isinstance(r.get("ts"), (int, float)) else 0, reverse=True)
    return rows[:limit] if limit else rows


def log_evolution(kind: str, title: str, detail: str = "", refs=None) -> dict:
    """记录一次自我进化：改了什么、为什么改、怎么验证。"""
    kind = kind if kind in EVOLVE_KINDS else "self"
    row = {
        "id": _uid("e_", title),
        "ts": brain.now_ts(),
        "date": _now_text(),
        "kind": kind,
        "title": (title or "").strip(),
        "detail": (detail or "").strip(),
        "refs": [r.strip() for r in (refs or []) if r.strip()],
    }
    if not row["title"]:
        raise ValueError("进化记录需要一个标题")
    with brain._locked(EVOLUTION_FILE):
        rows = brain.read_jsonl(EVOLUTION_FILE)
        rows.append(row)
        # #26 有界增长：原来只追加不裁剪，load_evolution() 每次全量读 →
        # 长期使用后文件与读取成本无界。与 audit.jsonl（5000→4000）同口径。
        if len(rows) > 5000:
            rows = rows[-4000:]
        brain.write_jsonl(EVOLUTION_FILE, rows)
    return row


def evolution_status() -> dict:
    rows = load_evolution()
    kinds = {}
    for r in rows:
        kinds[r.get("kind", "self")] = kinds.get(r.get("kind", "self"), 0) + 1
    return {"total": len(rows), "kinds": kinds, "recent": rows[:6]}


# ---------------------------------------------------------------- 成长状态

def _activity_days() -> set:
    days = set()
    for m in brain.load_all():
        if m.get("created"):
            days.add(brain.fmt_date(m["created"]))
    for k in load_knowledge():
        if k.get("updated"):
            days.add(brain.fmt_date(k["updated"]))
    for n in load_notes():
        if n.get("created"):
            days.add(brain.fmt_date(n["created"]))
    for s in list_skills():
        if s.get("updated"):
            days.add(brain.fmt_date(int(s["updated"])))
    return days


def growth_status() -> dict:
    days = _activity_days()
    mem = brain.stats()
    kstat = knowledge_stats()
    nstat = note_stats()
    sks = list_skills()
    last_growth = max((n for n in load_notes() if n.get("type") == "growth"),
                      key=lambda n: n.get("created", 0), default=None)
    evo = evolution_status()
    return {
        "days_alive": len(days),
        "streak": _streak(days),
        "memories": mem.get("total", 0),
        "knowledge": kstat["total"],
        "topics": kstat["topics"],
        "notes": nstat["total"],
        "note_days": nstat["days"],
        "skills": len(sks),
        "installed": sum(1 for s in sks if s["installed"]),
        "evolutions": evo["total"],
        "last_evolution": evo["recent"][0] if evo["recent"] else None,
        "last_growth": {"date": last_growth.get("date"), "title": last_growth.get("title")} if last_growth else None,
        "pending_tidy": bool(tidy_state()),
        "birth": min((m.get("created", brain.now_ts()) for m in brain.load_all()), default=brain.now_ts()),
    }


def growth_review(days: int = 7) -> dict:
    return {"days": days, "material": digest(days), "status": growth_status()}


# ---------------------------------------------------------------- CLI

def _print_knowledge(rec: dict, score: float | None = None) -> None:
    head = f"[{rec.get('topic', '未分类')}] {rec.get('title')}"
    if score is not None:
        head += f"  · 相关度 {score:.2f}"
    st = rec.get("status")
    if st == "pending":
        head += "  ⏳待审核"
    elif st == "discarded":
        head += "  🗑️已废弃"
    print(head)
    print(f"  {rec['id']}  v{rec.get('version', 1)}  {brain.fmt_date(rec.get('updated', 0))}"
          + ("  ★置顶" if rec.get("pinned") else ""))
    if rec.get("evidence_level"):
        print(f"  证据 {rec['evidence_level']}" + (f" · 已验证 {rec['verified_count']} 次" if rec.get("verified_count") else ""))
    phase = knowledge_fade_phase(rec)
    if phase != "active":
        print(f"  {_FADE_MARK[phase]} {phase}"
              + ("  正文已截短，knowledge show 看全文" if phase == "fading" else
                 "  长期未动，默认检索已淡出"))
    if rec.get("body"):
        # 淡出相位只给概要：细节淡出、概要与来源保留（借鉴 memory_policy 的 gist）
        limit = 160 if phase == "fading" else (80 if phase == "dormant" else 240)
        print("  " + _clip(rec["body"], limit))
    if rec.get("points"):
        for p in rec["points"][:6]:
            print(f"    · {p}")
    if rec.get("tags"):
        print("  标签: " + "、".join(rec["tags"]))
    print()


def _print_note(rec: dict) -> None:
    print(f"{rec.get('date')} [{rec.get('type')}] {rec.get('title')}")
    print(f"  {rec['id']}" + (f"  · {rec['mood']}" if rec.get("mood") else ""))
    for line in (rec.get("body") or "").splitlines():
        print("  " + line)
    if rec.get("tags"):
        print("  标签: " + "、".join(rec["tags"]))
    print()


def run(argv=None) -> int:
    try:
        return _run(argv)
    except (ValueError, FileExistsError, KeyError) as exc:
        # 业务错误（参数非法/找不到对象）：退出码 1
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        # 文件被占用 / 读不到文件 / 目录不可写等：系统错误，退出码 2
        print(f"[错误] 文件操作失败：{exc}", file=sys.stderr)
        return 2


def _run(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    dp = argparse.ArgumentParser(prog="brain.py", description="灵枢 成长子系统")
    sub = dp.add_subparsers(dest="cmd", required=True)

    # ---- 知识库
    p = sub.add_parser("knowledge", help="知识库")
    ks = p.add_subparsers(dest="act", required=True)
    a = ks.add_parser("add", help="写入知识")
    a.add_argument("title")
    a.add_argument("--body", default="")
    a.add_argument("--topic", default="")
    a.add_argument("--points", default="")
    a.add_argument("--tags", default="")
    a.add_argument("--entities", default="")
    a.add_argument("--source-ids", default="")
    a.add_argument("--confidence", type=float, default=0.8)
    a.add_argument("--source", default="user", choices=["user", "ai"],
                   help="来源：user=人工写入（默认，直接生效）；ai=AI 产出（默认待审核）")
    a.add_argument("--review", default=None, choices=["confirmed", "pending", "discarded"],
                   help="显式指定审核状态（覆盖 --source 的默认值）")
    a = ks.add_parser("list", help="列出知识")
    a.add_argument("--topic", default=None)
    a.add_argument("--limit", type=int, default=40)
    a.add_argument("--json", action="store_true")
    a = ks.add_parser("search", help="检索知识")
    a.add_argument("query", nargs="+")
    a.add_argument("--k", type=int, default=8)
    a = ks.add_parser("show", help="查看一条知识")
    a.add_argument("id")
    a = ks.add_parser("tidy", help="整理知识库（机械聚类 + 待压缩任务）")
    a.add_argument("--apply", default=None, help="应用整理结果 JSON")
    a.add_argument("--json", action="store_true")
    a = ks.add_parser("pin", help="置顶/取消置顶")
    a.add_argument("id")
    a = ks.add_parser("rm", help="删除一条知识")
    a.add_argument("id")
    a = ks.add_parser("review", help="列出待审核的知识（AI 整理产出，可能含幻觉）")
    a.add_argument("--json", action="store_true")
    a = ks.add_parser("confirm", help="确认一条待审核知识")
    a.add_argument("id")
    a = ks.add_parser("discard", help="废弃一条知识（不再显示）")
    a.add_argument("id")
    a = ks.add_parser("verify", help="记录一次验证：证据等级自动+1（E0→E4 封顶），验证过的结论检索时优先")
    a.add_argument("id")
    a.add_argument("--note", default="", help="验证方式/来源备注（如：官方文档/实测/引用来源）")
    a.add_argument("--level", choices=EVIDENCE_LEVELS, default=None, help="显式指定等级（默认自动+1）")
    a = ks.add_parser("suspects", help="合理化检测：找出「证据比结论晚出现」的知识（只读）")
    a.add_argument("--json", action="store_true")
    a = ks.add_parser("review-due", help="列出久未复盘的知识（只读，不改任何条目）")
    a.add_argument("--days", type=int, default=None,
                   help="超过多少天没动过就算到期（缺省取 config knowledge_review_days，默认 90）")
    a.add_argument("--json", action="store_true")

    # ---- 笔记
    p = sub.add_parser("note", help="笔记与日志", aliases=["notes"])
    ns = p.add_subparsers(dest="act", required=True)
    a = ns.add_parser("write", help="写一条笔记")
    a.add_argument("title")
    a.add_argument("--body", default="")
    a.add_argument("--type", default="journal", choices=NOTE_KINDS)
    a.add_argument("--mood", default="")
    a.add_argument("--tags", default="")
    a.add_argument("--memory-ids", default="")
    a.add_argument("--new", action="store_true",
                   help="整篇替换当天那一篇（不追加差异段）；仍然一天一篇，不会新建第二篇")
    a = ns.add_parser("list", help="列出笔记")
    a.add_argument("--type", default=None, choices=NOTE_KINDS)
    a.add_argument("--days", type=int, default=None)
    a.add_argument("--limit", type=int, default=40)
    a.add_argument("--json", action="store_true")
    a = ns.add_parser("search", help="检索笔记")
    a.add_argument("query", nargs="+")
    a.add_argument("--k", type=int, default=10)
    a = ns.add_parser("show", help="查看笔记")
    a.add_argument("id")
    a = ns.add_parser("tidy", help="整理笔记：报表体旧日记改判 log、同文闪念归并（v6.30.0 NOTE-ROLE）")
    a.add_argument("--dry-run", action="store_true", help="只预览改判/归并数量，不落盘")
    a = ns.add_parser("dedupe", help="LS3-261：报告同日重复的日记（只出报告，不删任何条目）")
    a.add_argument("--dry-run", action="store_true",
                   help="只出报告（本命令当前恒为只读；保留此开关便于脚本统一调用）")
    a.add_argument("--json", action="store_true", help="输出 JSON（含合并后正文）")
    a = ns.add_parser("digest", help="生成成长素材包")
    a.add_argument("--days", type=int, default=7)
    a = ns.add_parser("promote", help="把一条笔记提升成长期记忆（幂等：已提升过自动跳过）")
    a.add_argument("id")
    a.add_argument("--dry-run", action="store_true", help="只看会判成哪类，不写记忆")

    # ---- 技能
    p = sub.add_parser("skill", help="技能自编辑与安装")
    ss = p.add_subparsers(dest="act", required=True)
    a = ss.add_parser("new", help="新建技能")
    a.add_argument("name")
    a.add_argument("--description", required=True)
    a.add_argument("--body", default="")
    a.add_argument("--file", default=None)
    a.add_argument("--force", action="store_true")
    a = ss.add_parser("edit", help="修改技能")
    a.add_argument("name")
    a.add_argument("--body", default=None)
    a.add_argument("--file", default=None)
    a.add_argument("--append", default=None)
    a.add_argument("--description", default=None)
    a = ss.add_parser("list", help="列出我写的技能")
    a.add_argument("--json", action="store_true")
    a.add_argument("--global", dest="installed_list", action="store_true",
                   help="改为列出已安装到全局目录的技能（核对目录名是否 kebab-case）")
    a = ss.add_parser("show", help="查看技能")
    a.add_argument("name")
    a = ss.add_parser("check", help="自检技能规范")
    a.add_argument("name", nargs="?", default=None)
    a = ss.add_parser("install", help="安装到全局技能目录（整目录复制，含脚本，生成 AGENTS.md）")
    a.add_argument("name")
    a.add_argument("--force", action="store_true")
    a.add_argument("--yes", action="store_true", help="已阅读并接受风险（装灵枢本体必需）")
    a.add_argument("--from", dest="from_dir", default=None,
                   help="从外部技能目录安装（如把灵枢本体装成全局技能）")

    a = ss.add_parser("uninstall", help="从全局技能目录卸载")
    a.add_argument("name")
    a = ss.add_parser("rm", help="删除自己写的技能")
    a.add_argument("name")
    a = ss.add_parser("find", help="搜索能用的技能（自己写的 + 全局目录）")
    a.add_argument("query", nargs="*", default=[])
    a.add_argument("--limit", type=int, default=12)
    a.add_argument("--json", action="store_true")
    a = ss.add_parser("plugins", help="列出 DSH（DeepSeek）插件（只读）")
    a.add_argument("--json", action="store_true")
    a = ss.add_parser("self-review", help="每 2-3 天总结一次自己的灵枢技能")
    a.add_argument("--force", action="store_true", help="没到期也总结，并刷新上次时间")
    a.add_argument("--days", type=int, default=3, help="间隔天数")
    a = ss.add_parser("use", help="读取一个技能，直接照着做")
    a.add_argument("name")
    a.add_argument("--chars", type=int, default=6000)
    a.add_argument("--auto", action="store_true", help="未全局化时自动装到全局技能目录")
    a.add_argument("--root", default=None, help="只在这个技能根目录/标签里找")
    a = ss.add_parser("borrow", help="借鉴一个技能，变成自己的版本")
    a.add_argument("name")
    a.add_argument("--as", dest="as_name", default="")
    a.add_argument("--note", default="")
    a.add_argument("--force", action="store_true")
    a.add_argument("--root", default=None, help="只在这个技能根目录/标签里找")
    a = ss.add_parser("roots", help="列出所有技能根目录（各宿主全局目录 + 自定义）")
    a.add_argument("--json", action="store_true")
    a = ss.add_parser("root-add", help="手动添加一个技能根目录（如 C:/Users/你/.trae-cn/skills）")
    a.add_argument("path")
    a.add_argument("--json", action="store_true")
    a = ss.add_parser("root-rm", help="移除手动添加的技能根目录（不动磁盘文件）")
    a.add_argument("path")
    a.add_argument("--json", action="store_true")
    a = ss.add_parser("scan", help="扫描所有技能根目录，列出跨宿主可用的技能")
    a.add_argument("--root", default=None, help="只看某个目录/标签")
    a.add_argument("--json", action="store_true")
    a.add_argument("--enabled-only", action="store_true", help="只列出当前已启用且会注入上下文的技能（OPS-04）")

    # ---- 扩展模块（AI 自己写的可执行钩子，数据目录，更新永不覆盖）
    p = sub.add_parser("ext", help="扩展模块：自己写的可执行钩子（inject / run），更新技能永不覆盖")
    xs = p.add_subparsers(dest="act", required=True)
    a = xs.add_parser("new", help="新建扩展模块（给一个能跑的模板）")
    a.add_argument("name")
    a.add_argument("--desc", default="")
    a.add_argument("--body", default="")
    a.add_argument("--file", default=None)
    a.add_argument("--force", action="store_true")
    a = xs.add_parser("edit", help="编辑扩展模块（--body 整体替换 / --append 追加）")
    a.add_argument("name")
    a.add_argument("--body", default=None)
    a.add_argument("--file", default=None)
    a.add_argument("--append", default=None)
    a = xs.add_parser("list", help="列出扩展模块")
    a.add_argument("--json", action="store_true")
    a = xs.add_parser("show", help="查看扩展模块源码")
    a.add_argument("name")
    a = xs.add_parser("run", help="运行扩展模块的 run(argv)")
    a.add_argument("name")
    a.add_argument("args", nargs="*", default=[])
    a = xs.add_parser("check", help="语法自检扩展模块")
    a.add_argument("name")
    a = xs.add_parser("rm", help="删除扩展模块")
    a.add_argument("name")

    # ---- 学习闭环
    p = sub.add_parser("learn", help="学习闭环：先查自己，再决定要不要上网")
    ls = p.add_subparsers(dest="act", required=True)
    a = ls.add_parser("ask", help="遇到不会的先查知识库/笔记/记忆")
    a.add_argument("question", nargs="+")
    a.add_argument("--k", type=int, default=6)
    a.add_argument("--json", action="store_true")
    a = ls.add_parser("loop", help="打印学习闭环")

    # ---- 成长
    p = sub.add_parser("growth", help="成长状态与复盘")
    gs = p.add_subparsers(dest="act", required=True)
    a = gs.add_parser("status", help="成长状态")
    a.add_argument("--json", action="store_true")
    a = gs.add_parser("review", help="生成复盘素材包")
    a.add_argument("--days", type=int, default=7)

    # ---- 自我进化
    p = sub.add_parser("evolve", help="自我进化日志")
    es = p.add_subparsers(dest="act", required=True)
    a = es.add_parser("log", help="记录一次自我改进")
    a.add_argument("title")
    a.add_argument("--kind", default="self", choices=list(EVOLVE_KINDS))
    a.add_argument("--detail", default="")
    a.add_argument("--refs", default="", help="相关文件/命令，逗号分隔")
    a = es.add_parser("list", help="查看进化轨迹")
    a.add_argument("--limit", type=int, default=30)
    a.add_argument("--json", action="store_true")

    args = dp.parse_args(argv)
    brain.ensure_home()

    # ---- 只读门控：growth 的写命令统一挡在这里（此前只有 ext 单独挡，其余会照写）
    if brain.READONLY:
        act = getattr(args, "act", "") or ""
        writing = (
            (args.cmd == "knowledge" and act in ("add", "tidy", "apply", "pin",
                                                 "rm", "confirm", "discard", "verify"))
            or (args.cmd == "note" and act == "write")
            or (args.cmd == "skill" and act in ("new", "edit", "install", "uninstall",
                                                "rm", "borrow"))
            # skill use 只有 --auto（未全局化自动安装）才写盘；纯读取照常放行
            or (args.cmd == "skill" and act == "use" and getattr(args, "auto", False))
            or (args.cmd == "ext" and act in ("new", "edit", "rm"))
            or (args.cmd == "evolve" and act == "log")
            # learn（ask/loop）是纯读命令，只读环境也要能查自己的知识库
        )
        if writing:
            print(f"[只读] 记忆库当前不可写，{args.cmd} {act} 需要写盘。"
                  "改用 --home 指向可写目录，或先解除写保护。", file=sys.stderr)
            return 1

    # ---------------- knowledge
    if args.cmd == "knowledge":
        if args.act == "add":
            rec, how = add_knowledge(args.title, args.body, args.topic,
                                     _split(args.points), _split(args.tags),
                                     _split(args.entities), _split(args.source_ids),
                                     args.confidence, source=args.source,
                                     review=args.review)
            print(f"{'已合并进' if how == 'merged' else '已写入'}：{rec['id']}（v{rec['version']}）")
            if rec.get("status") == "pending":
                print("  （AI 来源/待审核：knowledge review 查看 → knowledge confirm/discard <id>）")
            print(f"  [{rec['topic']}] {rec['title']}")
            return 0
        if args.act == "verify":
            try:
                rec = knowledge_verify(args.id, note=args.note, level=args.level)
            except KeyError:
                print(f"没找到知识 {args.id}", file=sys.stderr)
                return 1
            print(f"已验证：{rec['id']}  证据等级 {rec['evidence_level']}（已验证 {rec['verified_count']} 次）")
            print(f"  [{rec['topic']}] {rec['title']}")
            return 0
        if args.act == "review-due":
            rows = knowledge_review_due(args.days, 50)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            if not rows:
                print("没有到期待复盘的知识。")
                return 0
            print(f"{len(rows)} 条知识该复盘了（只列不改）\n")
            for r in rows:
                print(f"{r['id']}  超期 {r['days_over']} 天  [{r['status'] or '-'}] {r['title']}")
            return 0
        if args.act == "list":
            rows = list_knowledge(args.topic, args.limit)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("知识库还是空的。用 knowledge add 写第一条。")
            else:
                print(f"知识库 {len(rows)} 条\n")
                for r in rows:
                    _print_knowledge(r)
            return 0
        if args.act == "search":
            rows = search_knowledge(" ".join(args.query), args.k)
            print(f"检索「{' '.join(args.query)}」→ {len(rows)} 条\n")
            for r, s in rows:
                _print_knowledge(r, s)
            return 0
        if args.act == "show":
            rec = next((r for r in load_knowledge() if r["id"] == args.id), None)
            if not rec:
                print("没有这条知识。", file=sys.stderr)
                return 1
            _print_knowledge(rec)
            return 0
        if args.act == "tidy":
            if args.apply:
                path = Path(args.apply)
                if not path.exists():
                    print(f"找不到整理结果：{path}", file=sys.stderr)
                    return 1
                try:
                    result = brain.load_loose_json(path, "knowledge tidy --apply 的结果")
                except ValueError as e:
                    print(str(e), file=sys.stderr)
                    return 1
                res = apply_tidy(result)
                print(f"知识整理完成：合并 {res['merged']} 组，更新 {res['updated']} 条，"
                      f"新建 {res['created']} 条，删除 {res['deleted']} 条")
                print("（AI 动过的条目已标为待审核：knowledge review 查看 → confirm/discard）")
                return 0
            rep = tidy_knowledge()
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0
            if not rep.get("task_id"):
                print(rep.get("message", "知识库还是空的"))
                return 0
            print(f"知识库 {rep['stats']['total']} 条；相似簇 {len(rep['clusters'])}，"
                  f"无标签 {len(rep['untagged'])}，无主题 {len(rep['no_topic'])}，过短 {len(rep['short'])}")
            print(f"待整理任务：{KNOWLEDGE_DIR / 'pending.json'}")
            for i, c in enumerate(rep["clusters"], 1):
                print(f"[{i}] {' / '.join(c['titles'][:4])}")
            print("\n把 pending.json 里的 apply_schema 填好，然后：")
            print("  python scripts/brain.py knowledge tidy --apply apply.json")
            return 0
        if args.act in ("pin", "rm"):
            if args.act == "rm":
                if delete_knowledge(args.id):
                    print("已删除。")
                    return 0
                print("没找到这条知识。", file=sys.stderr)
                return 1
            rec = next((r for r in load_knowledge() if r["id"] == args.id), None)
            if not rec:
                print("没找到这条知识。", file=sys.stderr)
                return 1
            rec = update_knowledge(args.id, pinned=not rec.get("pinned", False))
            print("已置顶。" if rec["pinned"] else "已取消置顶。")
            return 0
        if args.act == "review":
            rows = knowledge_pending()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("没有待审核的知识。AI 整理（tidy）产出的条目会自动标为待审核。")
            else:
                print(f"待审核 {len(rows)} 条（AI 整理产出，确认无误后再 knowledge confirm <id>）\n")
                for r in rows:
                    _print_knowledge(r)
            return 0
        if args.act == "suspects":
            # LS4-007 合理化检测：结论早于证据 → 疑似"先有结论再凑理由"（只报告，不判决）
            r = rationalization_check()
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
                return 0
            if not r.get("suspect"):
                print(f"已检查 {r.get('checked', 0)} 条带证据的知识：没有发现「先有结论再凑理由」的迹象。")
                return 0
            print(f"已检查 {r.get('checked', 0)} 条，可疑 {len(r['suspect'])} 条（证据比结论晚出现）：")
            for s in r["suspect"]:
                print(f"  · {s['id']}  {s['title']}  （{s['later_evidence']}/{s['total_evidence']} 条证据晚于结论）")
            print("\n这只是自省线索，不是判决；确认没问题可忽略。")
            return 0
        if args.act in ("confirm", "discard"):
            st = "confirmed" if args.act == "confirm" else "discarded"
            rec = set_knowledge_status(args.id, st)
            if not rec:
                print("没找到这条知识。", file=sys.stderr)
                return 1
            print(("已确认。" if st == "confirmed" else "已废弃（不再显示）。") + f" {rec['title']}")
            return 0

    # ---------------- note
    if args.cmd in ("note", "notes"):
        if args.act == "write":
            rec, how = write_note(args.type, args.title, args.body, args.mood,
                                  _split(args.tags), _split(args.memory_ids),
                                  append_same_day=not args.new)
            _label = {"created": "已写入", "updated": "已更新", "unchanged": "无变化"}
            print(f"{_label.get(how, '已写入')}：{rec['id']}  {rec['date']} [{rec['type']}] {rec['title']}")
            return 0
        if args.act == "list":
            rows = list_notes(args.type, args.days, args.limit)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("还没有笔记。用 note write 写第一篇。")
            else:
                for r in rows:
                    _print_note(r)
            return 0
        if args.act == "search":
            rows = search_notes(" ".join(args.query), args.k)
            print(f"检索「{' '.join(args.query)}」→ {len(rows)} 条\n")
            for r, s in rows:
                print(f"[{r.get('date')}] {r.get('title')} · 相关 {s:.2f}")
                print("  " + _clip(r.get("body", ""), 200) + "\n")
            return 0
        if args.act == "show":
            rec = next((r for r in load_notes() if r["id"] == args.id), None)
            if not rec:
                print("没有这条笔记。", file=sys.stderr)
                return 1
            _print_note(rec)
            return 0
        if args.act == "dedupe":
            rep = dedupe_report()
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0
            if not rep["days"]:
                print(f"没有重复：日记 {rep['journal_rows']} 篇 / {rep['journal_days']} 天，"
                      f"每天一篇。")
                return 0
            print(f"日记 {rep['journal_rows']} 篇 / {rep['journal_days']} 天；"
                  f"其中 {len(rep['days'])} 天有重复。")
            print("（只出报告，不删任何条目——删除一律进垃圾桶，需人工确认）")
            for d in rep["days"]:
                print()
                print(f"[{d['date']}] {d['count']} 篇")
                for _id, _t in zip(d["ids"], d["titles"]):
                    mark = "← 保留正本（当天最早创建）" if _id == d["keep"] else "→ 待并入"
                    print(f"  {_id}  {_t}  {mark}")
                print(f"  合并方案：正文 {d['chars_before']} → {d['chars_after']} 字，"
                      f"{d['blocks_before']} → {d['blocks_after']} 段；"
                      f"其余 {len(d['drop_rows'])} 篇移入垃圾桶（需人工确认）")
                for _in in d["duplicate_inside"]:
                    print(f"  篇内重复：{_in['id']} 共 {_in['lines']} 行，其中 "
                          f"{_in['duplicate_lines']} 行重复（去重后 {_in['unique_lines']} 行）")
            return 0
        if args.act == "tidy":
            res = notes_tidy(dry_run=args.dry_run)
            tag = "（预览，未落盘）" if res.get("dry_run") else ""
            print(f"笔记整理{tag}：报表体旧日记改判 log {res['reclassified_journal_to_log']} 条，"
                  f"同文闪念归并 {res['merged_idea_duplicates']} 条")
            print("四类笔记职责：")
            for k, d in NOTE_KIND_DESC.items():
                print(f"  {k:8s} {d}")
            return 0
        if args.act == "digest":
            print(digest(args.days))
            return 0
        if args.act == "promote":
            res = promote_note(args.id, dry_run=args.dry_run)
            if not res.get("ok"):
                print(res.get("error") or "提升失败。", file=sys.stderr)
                return 1
            if res.get("dry_run"):
                print(f"（预览，未写记忆）{res['nid']} 会提升成 {res['kind']}")
                return 0
            if res.get("skipped"):
                print(f"已提升过，跳过：{res['nid']}（tag note:{res['nid']}）")
                return 0
            print(f"已提升成 {res['kind']}：{res['nid']} → 记忆 {res['memory_id']}")
            return 0

    # ---------------- skill
    if args.cmd == "skill":
        if args.act in ("new", "edit"):
            body = args.body
            if getattr(args, "file", None):
                try:
                    body = _read_file_whitelisted(args.file)
                except (ValueError, OSError) as e:
                    print(f"[错误] {e}", file=sys.stderr)
                    return 1
            if args.act == "new":
                if not body:
                    print("需要 --body 或 --file 提供正文。", file=sys.stderr)
                    return 1
                res = create_skill(args.name, args.description, body, args.force)
                print(f"技能已创建：{res['path']}（v{res['version']}）")
                print("自检：python scripts/brain.py skill check " + res["name"])
                print("安装：python scripts/brain.py skill install " + res["name"])
            else:
                res = edit_skill(args.name, body, args.append, args.description)
                print(f"技能已更新：{res['path']}（v{res['version']}）")
            return 0
        if args.act == "list":
            if getattr(args, "installed_list", False):
                rows = list_installed()
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False, indent=2))
                elif not rows:
                    print("全局技能目录里还没有安装任何技能：" + "、".join(str(r) for r in _global_roots()))
                else:
                    print("全局技能目录：" + "、".join(str(r) for r in _global_roots()) + "\n")
                    for r in rows:
                        mark = "✓" if r["ok"] else "✗ 目录名/name 不是 kebab-case，DSH 会跳过"
                        print(f"{r['dir']}  name={r['name']}  v{r['version']}  {mark}")
                        print(f"  {r['path']}\n")
                    if any(not r["ok"] for r in rows):
                        print("带 ✗ 的目录：skill uninstall <名字> 会连旧中文目录一起清掉，再 install 即可。")
                return 0
            rows = list_skills()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("还没有自己写过技能。用 skill new 创建第一个。")
            else:
                for s in rows:
                    state = "已安装" if s["installed"] else "未安装"
                    print(f"{s['name']}  v{s['version']}  {s['lines']} 行  [{state}]")
                    print(f"  {s['description']}")
                    print(f"  {s['path']}\n")
            return 0
        if args.act == "show":
            sk = read_skill(args.name)
            print(sk["raw"])
            return 0
        if args.act == "check":
            results = check_skill(args.name)
            bad = [r for r in results if not r["ok"]]
            for r in results:
                print(("✓ " if r["ok"] else "✗ ") + r["name"] + (f"（{r.get('lines')} 行）" if r["ok"] else ""))
                for i in r["issues"]:
                    print(f"    - {i}")
            print(f"\n{len(results) - len(bad)}/{len(results)} 通过")
            return 0 if not bad else 1
        if args.act == "install":
            res = install_skill(args.name, args.force, getattr(args, "from_dir", None),
                                accept_risk=bool(getattr(args, "yes", False)))
            if res["state"] == "risk_required":
                print("「灵枢」会自动读写记忆、自动整理、能自己改说明书——安装前请先了解并接受风险：\n")
                for i, line in enumerate(res["risks"], 1):
                    print(f"  {i}. {line}")
                print("\n确认接受后果后，重跑加入 --yes：")
                print(f"  python scripts/brain.py skill install {args.name} --from \"{getattr(args, 'from_dir', '')}\" --yes")
                print("（一旦接受会记入 config，以后不再反复问，除非你手动重置）")
                return 1
            msg = {"installed": "已安装到全局技能目录（含脚本，已生成 AGENTS.md）",
                   "already": "已是最新，无需重复安装"}[res["state"]]
            print(f"{msg}：{res['path']}")
            if res.get("agents"):
                print(f"  AGENTS.md：{res['agents']}")
            if res.get("legacy"):
                print(f"  [提示] 发现旧中文名目录：{res['legacy']}")
                print("         DSH 只认 kebab-case，该目录会被跳过。清理："
                      f"python scripts/brain.py skill uninstall {res['name']}")
            for _s in res.get("stale") or []:
                print(f"  [提示] 另一个全局目录里还有同名副本：{_s}")
                print("         它不会自动跟着更新，若那边也要用请单独 install --force。")
            if re.search(r"[\u4e00-\u9fff]", (args.name or "").strip()):
                print("  [提示] 名字含中文：DSH 的技能发现只认 kebab-case（英文短横线），"
                      "这个技能装进全局后可能不显示，建议用 skill edit 改成英文名。")
            return 0
        if args.act == "uninstall":
            res = uninstall_skill(args.name)
            if res["state"] == "uninstalled":
                print("已卸载：" + "、".join(res.get("removed") or [res["name"]]))
            else:
                print("全局目录里没有这个技能。")
            return 0
        if args.act == "rm":
            if remove_skill(args.name):
                print("已删除自己写的技能。")
                return 0
            print("没找到这个技能。", file=sys.stderr)
            return 1
        if args.act == "find":
            q = " ".join(args.query)
            rows = search_skills(q, args.limit)
            dsh = search_dsh_plugins(q, 6)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows and not dsh:
                print(f"没找到能用的技能：{q or '（空）'}。要么自己写一个：skill new")
            else:
                if rows:
                    print(f"找到 {len(rows)} 个可用技能\n")
                    for r in rows:
                        mark = " ← 你自己" if r["self"] else ""
                        print(f"[{r['source']}] {r['name']}  (匹配 {r['score']}){mark}")
                        print(f"  {_clip(r['description'], 120)}")
                        print(f"  {r['path']}\n")
                    print("要直接照做：skill use <名字>；要变成自己的：skill borrow <名字>")
                else:
                    print(f"灵枢技能里没找到「{q or '（空）'}」，但 DSH（DeepSeek）插件里有相关的：\n")
                if dsh:
                    print("\nDSH（DeepSeek）插件（只读，不是灵枢技能）：")
                    for p in dsh:
                        print(f"  [{p['name']}] v{p['version']}  {_clip(p['description'], 80)}")
                    print("  查看全部：skill plugins")
            return 0
        if args.act == "plugins":
            rows = list_dsh_plugins()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("没找到 DSH profile（~/.dsh/profiles）或其 bundle 插件。")
            else:
                print(f"DSH 插件 {len(rows)} 个（只读，来自 ~/.dsh/profiles）\n")
                cur = None
                for p in rows:
                    if p["profile"] != cur:
                        cur = p["profile"]
                        print(f"── profile：{cur}")
                    agents = "· 含 AGENTS.md" if p["agents"] else ""
                    print(f"[{p['name']}] v{p['version']}  {agents}")
                    print(f"  {_clip(p['description'], 120)}")
                    print(f"  {p['path']}\n")
                print("这些是 DSH 运行时插件，不是灵枢技能；查看不修改。")
            return 0
        if args.act == "self-review":
            r = self_review(force=bool(getattr(args, "force", False)),
                            days=int(getattr(args, "days", 3) or 3))
            if not r["due"]:
                print(f"还没到总结时间（每 {r['days']} 天一次，上一次才过去 {_fmt_ago(int(brain.now_ts() - r['last']))}）。")
                print("想现在总结就加 --force。")
                return 0
            print(r["summary"])
            if r.get("saved"):
                print("\n（last_self_review 已刷新，下次提醒在 {0} 天后）".format(r["days"]))
            else:
                print("\n（只读：本次总结时间未记录，下次仍会提醒）")
            return 0
        if args.act == "use":
            sk = use_skill(args.name, args.chars, root=getattr(args, "root", None))
            print(f"# 技能：{sk['name']}（{sk['source']}）")
            print(f"# 路径：{sk['path']}")
            print(f"# 用途：{sk['description']}\n")
            print(sk["body"])
            if sk["truncated"]:
                print(f"\n…（原文更长，完整内容见 {sk['path']}）")
            if args.auto:
                try:
                    res = install_skill(args.name, force=False)
                except FileExistsError:
                    # 全局已有同名但内容不同 → 覆盖，保证全局目录始终是最新版
                    res = install_skill(args.name, force=True)
                    res["state"] = "updated"
                if res.get("state") == "risk_required":
                    print("\n「灵枢」会自动读写记忆、自动整理、能自己改说明书。自动全局化前请先接受风险：\n")
                    for i, line in enumerate(res["risks"], 1):
                        print(f"  {i}. {line}")
                    print("\n用户接受后，执行一次（只做一次，之后不再问）：")
                    print('  python scripts/brain.py skill install lingshu --from "灵枢技能目录" --yes')
                    return 0
                state = res.get("state", "installed")
                print(f"\n已自动全局化：{res['path']}（{state}）")
                try:
                    log_evolution("skill", f"使用即全局化：{args.name}",
                                  f"skill use --auto：{state}，保证新会话可调",
                                  [res["path"]])
                except Exception as _e:
                    core.log_event("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
            return 0
        if args.act == "borrow":
            res = borrow_skill(args.name, args.as_name, args.note, args.force,
                               root=getattr(args, "root", None))
            print(f"已借鉴成自己的技能：{res['path']}（v{res['version']}）")
            print("接下来按你自己的情况改写，然后 skill check / skill install。")
            return 0
        if args.act == "roots":
            rows = skill_roots()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            print(f"技能根目录 {len(rows)} 个（第一个是自己写的，其余按宿主标注）：\n")
            for r in rows:
                flag = "✓" if r["exists"] else "✗ 不存在"
                tag = "（自定义）" if r["custom"] else ""
                print(f"[{r['label']}]{tag}  {flag}  {r['count']} 个技能")
                print(f"  {r['path']}\n")
            print("手动添加：skill root-add \"D:/某处/skills\"；移除：skill root-rm \"D:/某处/skills\"")
            print("看有哪些技能：skill scan")
            return 0
        if args.act == "root-add":
            try:
                res = add_skill_root(args.path)
            except ValueError as e:
                print(str(e), file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif res["added"]:
                print(f"已添加技能根目录：{res['path']}（发现 {res['count']} 个技能）")
                print("现在 skill scan 就能看到里面的技能了。")
            else:
                print(f"没重复添加：{res['path']}（{res['reason']}，{res['count']} 个技能）")
            return 0
        if args.act == "root-rm":
            try:
                res = remove_skill_root(args.path)
            except (ValueError, KeyError) as e:
                print(str(e), file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"已移除技能根目录：{res['path']}（还剩 {res['remaining']} 个自定义目录，磁盘文件未动）")
            return 0
        if args.act == "scan":
            rows = scan_skills(getattr(args, "root", None))
            if getattr(args, "enabled_only", False):
                rows = [r for r in rows if r.get("enabled", True)]
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("没扫到技能。先看看根目录：skill roots；或手动添加：skill root-add \"路径\"")
            else:
                print(f"扫到 {len(rows)} 个技能（跨宿主可用）\n")
                cur = None
                for r in rows:
                    if r["source"] != cur:
                        cur = r["source"]
                        print(f"── {cur}")
                    ver = f" v{r['version']}" if r["version"] else ""
                    mark = " ← 你自己" if r["self"] else ""
                    print(f"  {r['name']}{ver}{mark}")
                    print(f"    {_clip(r['description'], 100)}")
                    print(f"    {r['path']}")
                print("\n要直接照做：skill use <名字> [--root <目录或宿主名>]；要变成自己的：skill borrow <名字>")
            return 0

    # ---------------- ext（扩展模块：AI 自己写的可执行钩子）
    if args.cmd == "ext":
        if args.act == "list":
            rows = list_extensions()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("还没有扩展模块。用 `ext new <名字>` 新建一个（会给你能跑的模板）。")
            else:
                print(f"扩展模块 {len(rows)} 个（~/.brain-memory/extensions/，更新技能永不覆盖）：")
                for r in rows:
                    print(f"  · {r['name']}  {r['desc']}")
                print("\n看源码 `ext show <名字>`；跑一下 `ext run <名字> [参数]`；自检 `ext check <名字>`")
            return 0
        if args.act == "show":
            path = _ext_path(args.name)
            if not path.exists():
                print(f"没有这个扩展模块：{args.name}", file=sys.stderr)
                return 1
            print(path.read_text(encoding="utf-8"))
            return 0
        if args.act in ("new", "edit", "rm"):
            if _readonly():
                print("[只读] 记忆库当前不可写，扩展模块需要写盘。", file=sys.stderr)
                return 1
            if args.act == "new":
                body = args.body
                if getattr(args, "file", None):
                    try:
                        body = _read_file_whitelisted(args.file)
                    except (ValueError, OSError) as e:
                        print(f"[错误] {e}", file=sys.stderr)
                        return 1
                res = create_extension(args.name, args.desc, body, overwrite=args.force)
                print(f"已新建扩展模块：{res['path']}")
                print("钩子：inject(ctx) 并入每会话注入包；run(argv) 用 `ext run <名字>` 调用。"
                      "改完 `ext check <名字>` 自检。")
                return 0
            if args.act == "edit":
                body = args.body
                if getattr(args, "file", None):
                    try:
                        body = _read_file_whitelisted(args.file)
                    except (ValueError, OSError) as e:
                        print(f"[错误] {e}", file=sys.stderr)
                        return 1
                res = edit_extension(args.name, body, args.append)
                print(f"已{'追加' if res['appended'] else '更新'}扩展模块：{res['path']}")
                return 0
            if remove_extension(args.name):
                print(f"已删除扩展模块：{args.name}")
                return 0
            print(f"没有这个扩展模块：{args.name}", file=sys.stderr)
            return 1
        if args.act == "check":
            r = check_extension(args.name)
            if r["ok"]:
                print(f"语法 OK：{r['path']}")
                return 0
            print(f"语法有问题：{r['path']}\n{r['error']}", file=sys.stderr)
            return 2
        if args.act == "run":
            # run 同样要过安全开关：扩展是任意代码，默认不执行
            if not brain.load_config().get("extensions_enabled", False):
                print("扩展未启用（extensions_enabled=false，扩展是任意代码，默认不执行）。"
                      "确认信任后运行 `config set extensions_enabled true` 开启。", file=sys.stderr)
                return 1
            mod = _load_ext(args.name)
            fn = getattr(mod, "run", None)
            if not callable(fn):
                print(f"扩展 {args.name} 没有 run(argv) 钩子（它可能只提供了 inject()）。", file=sys.stderr)
                return 2
            rc = fn(list(args.args))
            return int(rc) if isinstance(rc, int) else 0

    # ---------------- learn
    if args.cmd == "learn":
        if args.act == "loop":
            for line in LEARN_LOOP:
                print(line)
            return 0
        q = " ".join(args.question)
        res = learn_ask(q, args.k)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(f"问题：{q}\n")
        if res["knowledge"]:
            print(f"【知识库】命中 {len(res['knowledge'])} 条 —— 直接用，别再搜一遍")
            for k in res["knowledge"]:
                print(f"  {k['id']} [{k['topic']}] {k['title']}  (相关 {k['score']})")
                print(f"    {_clip(k['body'], 200)}")
        else:
            print("【知识库】没有现成答案 —— 去联网搜索/读文档，拿到可验证的结论")
        if res["notes"]:
            print(f"\n【笔记】相关 {len(res['notes'])} 条（看看上次是怎么卡住的）")
            for n in res["notes"]:
                print(f"  {n['id']} [{n['type']}] {n['title']}  (相关 {n['score']})")
        if res["memories"]:
            print(f"\n【记忆】相关 {len(res['memories'])} 条")
            for m in res["memories"]:
                print(f"  {m['id']}  {m['text']}")
        print("\n收尾（按需，不要全做）：")
        if not res["has_answer"]:
            print('  查到的结论写回知识库：knowledge add "标题" --body "结论" --tags "..."')
        print('  卡点/过程写进笔记：note write "这次卡在哪" --type log --body "..."')
        print('  摸出了可复用的做法：skill new <名字> --description "..." --body "..."')
        print('  做完记一笔：evolve log "学到了什么" --kind knowledge')
        return 0

    # ---------------- growth
    if args.cmd == "growth":
        if args.act == "status":
            st = growth_status()
            if args.json:
                print(json.dumps(st, ensure_ascii=False, indent=2))
            else:
                print("成长状态")
                print(f"  活跃 {st['days_alive']} 天，连续 {st['streak']} 天")
                print(f"  记忆 {st['memories']} 条 · 知识 {st['knowledge']} 条（{len(st['topics'])} 个主题）")
                print(f"  笔记 {st['notes']} 篇（{st['note_days']} 天）· 技能 {st['skills']} 个（已安装 {st['installed']}）")
                print(f"  自我进化 {st['evolutions']} 次")
                if st.get("last_evolution"):
                    print(f"  最近一次：{st['last_evolution'].get('title')}")
                if st["last_growth"]:
                    print(f"  上次复盘：{st['last_growth']['date']} {st['last_growth']['title']}")
                else:
                    print("  还没有做过成长复盘")
                if st["pending_tidy"]:
                    print("  知识库有待整理的条目")
            return 0
        if args.act == "review":
            print(growth_review(args.days)["material"])
            return 0

    # ---------------- evolve
    if args.cmd == "evolve":
        if args.act == "log":
            row = log_evolution(args.kind, args.title, args.detail, _split(args.refs))
            print(f"已记录进化：{row['id']}  [{row['kind']}] {row['title']}")
            return 0
        rows = load_evolution(args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("还没有进化记录。真正改掉什么之后，用 evolve log 写一条。")
            return 0
        for r in rows:
            print(f"{r['date']}  [{r['kind']}]  {r['title']}")
            if r.get("detail"):
                print("  " + r["detail"])
            if r.get("refs"):
                print("  refs: " + "、".join(r["refs"]))
        return 0

    return 0


# ---------------------------------------------------------------- 纯计算部分（已拆到 growth_parts.py）
# 文本/版本/日期窗口/生成物识别等纯函数只搬了位置，星号导入保留 growth._split /
# growth.parse_frontmatter / growth.knowledge_fade_phase 等全部旧调用面。
from growth_parts import *  # noqa: E402,F401,F403


def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows 控制台（cp1252/cp936）编不了中文就崩。

    CI 的 windows-latest stdout 是 cp1252：脚本一 print 中文就 UnicodeEncodeError
    直接退出（实测 sync_engine.py / make_checksums.py 都因此挂过，Ubuntu 同期正常）。
    这不是业务 bug，是"中文输出 + 非 UTF-8 控制台"的必然结果。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        fn = getattr(stream, "reconfigure", None)
        if callable(fn):
            try:
                fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        try:
            import io
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                setattr(sys, name,
                        io.TextIOWrapper(buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    sys.exit(run())


# ---------------------------------------------------------------- LS4（6.11.1）
def rationalization_check(knowledge_rows: list | None = None) -> dict:
    """LS4-007：合理化检测（假理性）——心理学上最隐蔽的认知偏差不是"没推理"，
    而是"先有结论再凑理由"（rationalization 而非 rationality）。

    判据：某条知识的证据链里，source_ids 指向的记忆**创建时间晚于**知识本身的
    创建时间 mins_lag 分钟以上 → 结论先下、证据后凑，标记为可疑。
    这不是判决，只是给自省一个线索。"""
    import json as _json
    if knowledge_rows is None:
        try:
            knowledge_rows = load_knowledge()
        except Exception:
            return {"checked": 0, "suspect": []}
    # 记忆 id -> created
    mem_ts = {}
    try:
        import memory as _mem
        for m in _mem.load_all():
            if m.get("id"):
                mem_ts[m["id"]] = brain._num(m.get("created"), 0)
    except Exception:
        pass

    MIN_LAG = 600   # 10 分钟：结论比证据早 10 分钟以上才算"先有结论"
    suspects = []
    checked = 0
    for k in (knowledge_rows or []):
        if not isinstance(k, dict):
            continue
        src = [s for s in (k.get("source_ids") or []) if isinstance(s, str)]
        if not src:
            continue
        k_ts = brain._num(k.get("created"), 0)
        if not k_ts:
            continue
        checked += 1
        later = []
        for sid in src:
            m_ts = mem_ts.get(sid)
            if m_ts and m_ts > k_ts + MIN_LAG:
                later.append(sid)
        # 过半证据都晚于结论 → 高度可疑
        if later and len(later) * 2 >= len(src):
            suspects.append({"id": k.get("id"), "title": str(k.get("title") or "")[:60],
                             "later_evidence": len(later), "total_evidence": len(src)})
    return {"checked": checked, "suspect": suspects,
            "ok": not suspects,
            "hint": (f"{len(suspects)} 条知识的证据比结论晚出现——可能是在给已有结论凑理由，"
                     "建议人工复核这几条") if suspects else ""}


# ---------------------------------------------------------------- LS3-192（6.29.4）
# 技能自编辑与自更新链已拆到 growth_skills.py（~3.6k 行）。星号导出保持旧调用面。
from growth_skills import *  # noqa: E402,F401,F403
from growth_skills import recompute_home as _skills_recompute_home  # noqa: E402


def _recompute_home() -> None:
    """HOME 切换后重算本模块的派生路径常量（core._sync_state 会调用）。
    v6.29.4：技能链拆到 growth_skills 后，UPDATE_CACHE_FILE 的重算一并委托。"""
    global HOME, KNOWLEDGE_FILE, KNOWLEDGE_DIR, INDEX_FILE, NOTES_FILE, \
        EVOLUTION_FILE, SKILLS_DIR, SKILL_REG, EXT_DIR, UPDATE_CACHE_FILE
    HOME = brain.HOME
    KNOWLEDGE_FILE = HOME / "knowledge.jsonl"
    KNOWLEDGE_DIR = HOME / "knowledge"
    INDEX_FILE = KNOWLEDGE_DIR / "index.json"
    NOTES_FILE = HOME / "notes.jsonl"
    EVOLUTION_FILE = HOME / "evolution.jsonl"
    SKILLS_DIR = HOME / "skills"
    SKILL_REG = HOME / "skills.json"
    EXT_DIR = HOME / "extensions"
    UPDATE_CACHE_FILE = HOME / "update_check.json"
    try:
        _skills_recompute_home()
    except Exception as _e:
        brain.log_event("growth", f"growth_skills 重算失败: {_e}", level="warn")
