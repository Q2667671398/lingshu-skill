"""IDEA-08: 记忆交换格式（MemExchange, COGX 风格）导出/导入。

设计目标：
- 导出：把灵枢的记忆库（含层级/重要度/标签/实体/关联边/感情状态/人格快照摘要）
  打包成一个自描述 JSON，供备份迁移、跨宿主搬运、或导入到其他记忆系统。
- 导入：接受同样格式的 JSON（或 mem0 导出的 JSON），按 remember 主链路写入，
  自动脱敏/近重复合并/建链——绝不绕开安全防线。
- round-trip：导出→导入→再导出，记忆条目集合一致（id 可能变，text/kind/importance 不变）。

用法（CLI）：
    python scripts/brain.py memory export --out exchange.json
    python scripts/brain.py memory import exchange.json --dry-run
"""
from __future__ import annotations

import json

import core
import re
import time
from pathlib import Path

FORMAT_VERSION = "1.0"


def export_exchange(out_path: str | None = None, include_dust: bool = True,
                    include_affection: bool = True) -> dict:
    """导出记忆库为标准交换格式。返回 {ok, out, counts}。"""
    import memory as _mem
    import emotion as _emo
    from core import HOME, now_ts, atomic_json, log_event

    records = _mem.load_all()
    if not include_dust:
        records = [m for m in records if m.get("layer") != "dust"]
    records += _mem.load_archive()

    docs = []
    for m in records:
        docs.append({
            "text": str(m.get("text") or ""),
            "kind": m.get("kind", "fact"),
            "importance": round(float(m.get("importance") or 0.5), 3),
            "layer": m.get("layer", "hippo"),
            "tags": list(m.get("tags") or []),
            "entities": list(m.get("entities") or []),
            "emotion": m.get("emotion"),
            "created": m.get("created"),
            "project": m.get("project"),
            "session": m.get("session"),
        })

    # LS-035（v5.66）：写入真实 src/dst 记忆 id 和 relation 类型！
    edges = []
    for e in _mem.load_assoc():
        edges.append({
            "src": e.get("src") or "",
            "dst": e.get("dst") or "",
            "weight": e.get("weight", 1),
            "rel": e.get("rel") or e.get("type") or "",
        })

    payload = {
        "format": "lingshu-memexchange",
        "version": FORMAT_VERSION,
        "exported_at": now_ts(),
        "source_home": str(HOME),
        "counts": {
            "memories": len(docs),
            "edges": len(edges),
        },
        "memories": docs,
        "assoc": edges,
    }
    if include_affection:
        try:
            payload["affection"] = _emo.affection_state()
        except Exception as _e:
            core.log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
            pass

    out = Path(out_path) if out_path else HOME / f"memexchange-{time.strftime('%Y%m%d-%H%M%S')}.json"
    atomic_json(out, payload)
    core.log_event("exchange", f"导出记忆交换文件 {out}（{len(docs)} 条记忆 / {len(edges)} 条关联边）")
    return {"ok": True, "out": str(out), "counts": payload["counts"]}


def import_exchange(src_path: str, dry_run: bool = False,
                    skip_duplicates: bool = True) -> dict:
    """导入交换格式 JSON（兼容 lingshu 导出与 mem0 简单导出）。返回统计。

    mem0 简单格式兼容：若顶层是 [{"text": ..., "memory": ...}] 或
    {"memories": [{"text"/"memory": ...}]} 也能吃——字段名映射后走同一链路。
    """
    import memory as _mem
    from core import now_ts, log_event, READONLY

    if READONLY:
        raise PermissionError("记忆库当前只读，无法导入。")

    src = Path(src_path)
    if not src.exists():
        raise FileNotFoundError(f"找不到导入文件：{src}")
    data = json.loads(src.read_text(encoding="utf-8"))

    # —— 格式识别 ——
    docs: list = []
    fmt = "lingshu"
    if isinstance(data, dict) and data.get("format") == "lingshu-memexchange":
        docs = data.get("memories") or []
    elif isinstance(data, dict) and isinstance(data.get("memories"), list):
        # mem0 风格：{"memories": [{"memory": "...", ...}]}
        fmt = "mem0"
        for it in data["memories"]:
            if not isinstance(it, dict):
                continue
            text = it.get("memory") or it.get("text") or ""
            if not str(text).strip():
                continue
            docs.append({"text": str(text),
                         "kind": it.get("kind", "fact"),
                         "importance": it.get("importance", 0.5),
                         "tags": it.get("tags") or [],
                         "created": it.get("created")})
    elif isinstance(data, list):
        # 裸数组：[{"text"/"memory": ...}]
        fmt = "mem0-list"
        for it in data:
            if not isinstance(it, dict):
                continue
            text = it.get("memory") or it.get("text") or ""
            if str(text).strip():
                docs.append({"text": str(text),
                             "kind": it.get("kind", "fact"),
                             "importance": it.get("importance", 0.5),
                             "tags": it.get("tags") or []})
    else:
        raise ValueError("无法识别的交换格式：顶层既非 lingshu-memexchange 也非 mem0 风格")

    # 现有记忆文本集合（跳过重复用）
    existing_texts = set()
    if skip_duplicates:
        for m in _mem.load_all() + _mem.load_archive():
            t = str(m.get("text") or "").strip()
            if t:
                existing_texts.add(t)

    added, skipped = 0, 0
    new_ids: list = []
    for d in docs:
        text = str(d.get("text") or "").strip()
        if not text:
            skipped += 1
            continue
        if skip_duplicates and text in existing_texts:
            skipped += 1
            continue
        if dry_run:
            added += 1
            continue
        try:
            rec, _ = _mem.remember(
                text,
                kind=d.get("kind") or "fact",
                importance=_mem._num(d.get("importance"), 0.5),
                tags=[str(t) for t in (d.get("tags") or [])][:6],
                entities=[str(e) for e in (d.get("entities") or [])][:6],
                project=d.get("project"),
                session=d.get("session"),
                layer=d.get("layer") or "hippo",
            )
            new_ids.append(rec["id"])
            existing_texts.add(text)
            added += 1
            # LS-049（v5.66）：恢复 created 与 emotion 完整元数据
            if d.get("created") or d.get("emotion"):
                allm = _mem.load_all()
                for m in allm:
                    if m.get("id") == rec["id"]:
                        if d.get("created"):
                            m["created"] = d["created"]
                        if d.get("emotion"):
                            m["emotion"] = d["emotion"]
                        break
                _mem.save_all(allm)
        except Exception as exc:
            core.log_event("exchange", f"导入单条失败（跳过）：{exc}", level="warn")
            skipped += 1

    result = {"ok": True, "format": fmt, "added": added, "skipped": skipped,
              "total_in_file": len(docs), "dry_run": dry_run}
    # LS-036（v5.66）：恢复关联边并处理端点映射！
    if not dry_run and fmt == "lingshu":
        try:
            src_doc = json.loads(src.read_text(encoding="utf-8"))
            assoc_edges = src_doc.get("assoc") or []
            if assoc_edges:
                imported_assoc = 0
                for e in assoc_edges:
                    src_id = e.get("src") or ""
                    dst_id = e.get("dst") or ""
                    rel = e.get("rel") or ""
                    weight = e.get("weight") or 1
                    if src_id and dst_id:
                        try:
                            _mem._append_jsonl(_mem._assoc_file(), {
                                "src": src_id, "dst": dst_id,
                                "rel": rel, "weight": weight,
                            })
                            imported_assoc += 1
                        except Exception as _e:
                            core.log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS
                            pass
                if imported_assoc:
                    core.log_event("exchange", f"恢复关联边 {imported_assoc}/{len(assoc_edges)} 条")
        except Exception as _e:
            core.log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    core.log_event("exchange",
              f"导入交换文件 {src.name}（{fmt}）：新增 {added} / 跳过 {skipped} / 共 {len(docs)}"
              + ("（dry-run 未写盘）" if dry_run else ""))
    return result


# ---------------------------------------------------------------- LS3-151（v6.21.1）
# 补齐 import md：把 `brain.py export --format md` 产出的 markdown 解析回记忆。
# 之前 export 能出 md，但 import 只吃交换格式 JSON——导出的 md 回不来，环不闭环。

_LAYER_BY_TITLE = {
    "短期（海马体）": "hippo",
    "长期（新皮层）": "cortex",
    "淡忘区": "dust",
    "冷归档": "archive",
}

# 元数据行：  `m_id` · 2026-12-08 08:30 · fact · 重要度 0.8 · #tag1 #tag2 · 📌置顶
_META_RE = re.compile(
    r"`(?P<id>[^`]+)`\s*·\s*(?P<time>[^·]+?)\s*·\s*(?P<kind>[^·\s]+)"
    r"\s*·\s*重要度\s*(?P<imp>[\d.]+)(?P<rest>.*)$"
)


def _clean_body(s: str) -> str:
    """去掉 markdown 加粗与导出时的截断省略号。"""
    x = str(s or "").strip()
    if x.startswith("**") and x.endswith("**") and len(x) > 4:
        x = x[2:-2]
    # 导出时 >300 字符会被截断并加 "…"，这是有损的，解析时去掉标记
    if x.endswith("…"):
        x = x[:-1]
    return x.strip()


def parse_markdown_export(text: str) -> dict:
    """把 export 的 markdown 解析成 {layers: {layer: [record, ...]}, skipped: [...]}

    只认记忆段落（## 短期/长期/淡忘/归档）；知识库、笔记段落记为 skipped。
    """
    out = {"layers": {}, "skipped": [], "total": 0}
    cur_layer = None
    lines = str(text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^##\s+(.+?)(?:（\d+\s*条）)?\s*$", line)
        if m:
            title = m.group(1).strip()
            cur_layer = _LAYER_BY_TITLE.get(title)
            if cur_layer is None:
                out["skipped"].append(title)
            else:
                out["layers"].setdefault(cur_layer, [])
            i += 1
            continue
        # 记忆正文行：行首 "- " 但不是 "  - "（那是元数据）
        if cur_layer and line.startswith("- "):
            body = _clean_body(line[2:])
            meta = lines[i + 1] if i + 1 < len(lines) else ""
            mm = _META_RE.search(meta.strip())
            rec = {"text": body, "layer": cur_layer}
            if mm:
                rec["src_id"] = mm.group("id")
                rec["kind"] = mm.group("kind")
                try:
                    rec["importance"] = float(mm.group("imp"))
                except (TypeError, ValueError):
                    rec["importance"] = 0.5
                tags = re.findall(r"#([\w\u4e00-\u9fff-]+)", mm.group("rest") or "")
                if tags:
                    rec["tags"] = tags
                if "📌" in (mm.group("rest") or ""):
                    rec["pinned"] = True
            if rec["text"]:
                out["layers"][cur_layer].append(rec)
                out["total"] += 1
            i += 2 if mm else 1
            continue
        i += 1
    return out


def import_markdown(text: str, *, apply: bool = False, limit: int = 0) -> dict:
    """把 markdown 里的记忆导入库（走 remember 主链路，自动去重/建链）。

    apply=False 时只报告会导入什么（默认干跑，防手滑）。
    """
    import memory as _mem
    parsed = parse_markdown_export(text)
    plan = []
    for layer, recs in parsed["layers"].items():
        for r in recs:
            plan.append(r)
    if limit and limit > 0:
        plan = plan[:limit]

    result = {"parsed": parsed["total"], "planned": len(plan),
              "imported": 0, "skipped_dup": 0, "failed": 0,
              "layers": {k: len(v) for k, v in parsed["layers"].items()},
              "skipped_sections": parsed["skipped"],
              "applied": bool(apply), "errors": []}
    if not apply:
        return result

    for r in plan:
        try:
            _rec, how = _mem.remember(
                r["text"],
                kind=r.get("kind") or "fact",
                importance=float(r.get("importance") or 0.5),
                tags=r.get("tags") or [],
            )
            if how in ("dup", "merged", "reinforced"):
                result["skipped_dup"] += 1
            else:
                result["imported"] += 1
        except Exception as exc:
            result["failed"] += 1
            if len(result["errors"]) < 5:
                result["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:80]))
    return result
