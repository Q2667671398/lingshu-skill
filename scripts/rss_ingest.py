#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSS/Atom 摄入（§4 P2-1，窄口径版）。

范围（按待办建议收窄）：**本地 RSS/Atom 文件** 或 **显式 URL 列表**，默认不自动跑。
不内置定时抓取、不做订阅管理界面——想自动化就把 `rss ingest --url-list` 挂到你自己的计划任务里。

设计约束：
  · 零依赖：`xml.etree` + `urllib`，够用；
  · 幂等：按条目的 link（没有则 title+published）做 sha1 存 `rss_seen.json`，重复摄入不重复记；
  · 可逆/可审计：每条记成 `kind=episode` 的记忆，带 `rss` 标签与来源链接；
  · 宽容：坏 XML、坏日期、断网都只跳过该条/该源，不抛。

用法：
    python scripts/brain.py rss ingest --file feed.xml
    python scripts/brain.py rss ingest --url-list urls.txt --limit 20
    python scripts/brain.py rss ingest --file feed.xml --dry-run
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import core

SEEN = "rss_seen.json"
MAX_KEEP_SEEN = 5000        # 只记最近这么多条 link 哈希，防无限增长
DEFAULT_LIMIT = 20


def _seen_path() -> Path:
    return Path(core.HOME) / SEEN


def load_seen() -> list:
    try:
        p = _seen_path()
        if not p.is_file():
            return []
        d = json.loads(p.read_text(encoding="utf-8", errors="replace") or "[]")
        return d if isinstance(d, list) else []
    except Exception:
        return []


def save_seen(items: list) -> bool:
    """LS-045（v5.66）：save_seen 失败返回 False，让调用方知道 seen 持久化失败！"""
    try:
        if getattr(core, "READONLY", False):
            return True   # 只读跳过不算失败
        with core._locked(core.HOME / SEEN):
            core.atomic_json(_seen_path(), items[-MAX_KEEP_SEEN:])
        return True
    except Exception as exc:
        import core as _core
        _core.log_event("rss", f"seen 持久化失败：{exc}（下轮可能重复摄入）", level="error")
        return False


def _text(el) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def parse_feed(raw: bytes) -> list:
    """解析 RSS 2.0 / Atom。返回 [{title, link, summary, published}]。"""
    out = []
    try:
        root = ET.fromstring(raw)
    except Exception:
        return out
    # Atom: {http://www.w3.org/2005/Atom}entry
    ns_atom = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(f".//{ns_atom}entry")
    if entries:
        for e in entries:
            link = ""
            for ln in e.findall(f"{ns_atom}link"):
                if ln.get("rel") in (None, "alternate") and ln.get("href"):
                    link = ln.get("href")
                    break
            # ⚠ 不能写 `e.find(summary) or e.find(content)`：ElementTree 里**空元素布尔值为 False**，
            # 一个没有子节点的 <summary> 会让 or 落到 content 上（实测 Atom 摘要因此变空）。
            _sum = e.find(f"{ns_atom}summary")
            if _sum is None:
                _sum = e.find(f"{ns_atom}content")
            _pub = e.find(f"{ns_atom}published")
            if _pub is None:
                _pub = e.find(f"{ns_atom}updated")
            out.append({
                "title": _text(e.find(f"{ns_atom}title")),
                "link": link,
                "summary": _text(_sum),
                "published": _text(_pub),
            })
        return out
    # RSS 2.0: channel/item
    for it in root.findall(".//item"):
        out.append({
            "title": _text(it.find("title")),
            "link": _text(it.find("link")),
            "summary": _text(it.find("description")),
            "published": _text(it.find("pubDate")),
        })
    return out


def _key(it: dict) -> str:
    basis = (it.get("link") or "").strip() or (it.get("title", "") + "|" + it.get("published", ""))
    return hashlib.sha1(basis.encode("utf-8", "replace")).hexdigest()[:16]


def _fetch(url: str, timeout: float = 15.0) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "lingshu-rss/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None


def ingest(files=None, urls=None, limit: int = DEFAULT_LIMIT, dry_run: bool = False) -> dict:
    """从本地文件 / 显式 URL 摄入条目。返回 {sources, parsed, new, ingested, errors}。"""
    import memory   # 延迟导入：只有真要写记忆时才需要

    files = list(files or [])
    urls = list(urls or [])
    seen = load_seen()
    seen_set = set(seen)
    stats = {"sources": 0, "parsed": 0, "new": 0, "ingested": 0, "errors": []}

    raws: list = []
    for f in files:
        try:
            raws.append(Path(f).read_bytes())
            stats["sources"] += 1
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"{f}: {e}")
    for u in urls:
        b = _fetch(u)
        if b is None:
            stats["errors"].append(f"{u}: 拉取失败")
            continue
        raws.append(b)
        stats["sources"] += 1

    # LS-044/053（v5.66）：同批 link 去重 + 按成功摄入数计算 limit
    batch_seen = set()   # 本批已处理的 key（跨文件去重）
    for raw in raws:
        items = parse_feed(raw)
        stats["parsed"] += len(items)
        for it in items:
            if stats["ingested"] >= max(1, int(limit)):
                break  # LS-053: 按成功摄入数计算 limit（首条失败不阻止后续健康条目）
            k = _key(it)
            if k in seen_set or k in batch_seen:
                continue  # LS-044: 同批同 link 只写一条
            stats["new"] += 1
            if dry_run:
                # LS2-116（v5.91）：--dry-run 打印即将摄入的详细条目列表
                print(f"  [将摄入] {(it.get('title') or '(无标题)')[:60]}"
                      f" | {(it.get('published') or '无时间')[:25]}"
                      f" | {(it.get('link') or '')[:50]}")
                continue
            title = (it.get("title") or "(无标题)")[:80]
            summary = (it.get("summary") or "")[:400]
            _pub = (it.get("published") or "").strip()
            # LS2-107（v5.91）：记忆文本带原始发布时间戳（增强时序检索）
            text = (f"[RSS] {title}"
                    + (f"（发布于 {_pub}）" if _pub else "")
                    + (f" —— {summary}" if summary else ""))
            try:
                memory.remember(text, kind="episode", importance=0.4,
                                tags=["rss"], source=(it.get("link") or "rss")[:200])
                stats["ingested"] += 1
                seen.append(k)
                batch_seen.add(k)
            except Exception as e:  # noqa: BLE001
                stats["errors"].append(f"{title}: {e}")
    if not dry_run and seen:
        save_ok = save_seen(seen)
        if not save_ok:
            stats["errors"].append("seen 持久化失败（下轮可能重复摄入）")
    return stats


def render(stats: dict) -> list[str]:
    lines = [f"来源 {stats['sources']} 个 · 解析 {stats['parsed']} 条 · "
             f"新条目 {stats['new']} · 已写入记忆 {stats['ingested']}"]
    for e in (stats.get("errors") or [])[:5]:
        lines.append(f"   ⚠ {e}")
    return lines
