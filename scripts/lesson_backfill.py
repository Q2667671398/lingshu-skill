#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回填教训的 symptoms/category/tags（v6.35.5 之前的存量数据没有这些字段）。

## 为什么需要

`lesson_extract`（v6.35.5）让**新**教训自动带症状签名，但存量教训是空的——
实测这个库 12 条教训**全部** `category=(无)`。
于是：
- `lessons search --symptom` 搜不到任何东西（字段是空的）
- 按 category 聚合的"趋势盲区"分析没有数据可用

## 安全性

- 默认 **dry-run**，只报告会改什么，不写盘
- `--apply` 才真写；写前把原文件复制一份到 `垃圾桶/`（按用户规矩，不删除）
- 只**新增**字段，不改已有字段值（`setdefault` 语义），人工填过的不覆盖

用法：
    python scripts/lesson_backfill.py             # 看看会改什么
    python scripts/lesson_backfill.py --apply     # 真写（自动备份）
"""
from __future__ import annotations

import io
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="回填教训的 symptoms/category/tags")
    ap.add_argument("--apply", action="store_true", help="真写盘（默认只报告）")
    a = ap.parse_args(argv)

    import lesson_extract
    import mem_lesson

    rows = mem_lesson.load_lessons()
    plan = []
    for les in rows:
        # 只在**完全没有**这些字段时回填，人工填过的一律不覆盖
        if les.get("symptoms") or les.get("category"):
            continue
        text = str(les.get("text") or "")
        if not text:
            continue
        auto = lesson_extract.enrich(text)
        if not (auto["symptoms"] or auto["category"] or auto["tags"]):
            continue
        plan.append((les, auto))

    print("教训共 %d 条，待回填 %d 条" % (len(rows), len(plan)))
    for les, auto in plan[:12]:
        print("  %s  cat=%s  sym=%s"
              % (les.get("id"), auto["category"] or "-",
                 ",".join(auto["symptoms"][:2]) or "-"))

    if not plan:
        print("没有需要回填的（可能已经回填过，或都不含可抽取的信号）")
        return 0
    if not a.apply:
        print("\n（dry-run）要真写请加 --apply")
        return 0

    # 备份到垃圾桶（不删原文件）
    f = mem_lesson.lessons_file()
    if Path(f).exists():
        trash = ROOT / "垃圾桶"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dst = trash / ("%s__lessons.backfill-backup.jsonl" % stamp)
        shutil.copy2(f, dst)
        print("已备份：%s" % dst.name)

    for les, auto in plan:
        les.setdefault("symptoms", auto["symptoms"])
        les.setdefault("category", auto["category"])
        les.setdefault("tags", auto["tags"])
    mem_lesson.save_lessons(rows)
    print("已回填 %d 条" % len(plan))
    return 0


if __name__ == "__main__":
    for _n in ("stdout", "stderr"):
        _s = getattr(sys, _n, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8")
            except Exception:
                pass
    sys.exit(main())
