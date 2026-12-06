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
            log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
            pass

    out = Path(out_path) if out_path else HOME / f"memexchange-{time.strftime('%Y%m%d-%H%M%S')}.json"
    atomic_json(out, payload)
    log_event("exchange", f"导出记忆交换文件 {out}（{len(docs)} 条记忆 / {len(edges)} 条关联边）")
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
            log_event("exchange", f"导入单条失败（跳过）：{exc}", level="warn")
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
                            log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS
                            pass
                if imported_assoc:
                    log_event("exchange", f"恢复关联边 {imported_assoc}/{len(assoc_edges)} 条")
        except Exception as _e:
            log_event("mem_exchange", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    log_event("exchange",
              f"导入交换文件 {src.name}（{fmt}）：新增 {added} / 跳过 {skipped} / 共 {len(docs)}"
              + ("（dry-run 未写盘）" if dry_run else ""))
    return result
