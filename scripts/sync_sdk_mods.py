#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SDK _mods 同步：仓库 `scripts/*.py` → `lingshu_core/_mods/*.py`。

背景（待办 #11）：`lingshu_core` 是零侵入包装包——构建时把 scripts/*.py 原样
复制进 `_mods/`，导入时把该目录插到 `sys.path` 最前，于是扁平 `import core`
`import memory` 之类照常工作。问题是：
  · 仓库里**没有生成器**（docs/sdk.md 写的 `build_core.py` 根本不存在）；
  · 也**没有一致性检查** → 实测 73 个副本里 45 个内容过时、缺 39 个模块；
  · 源码树里 `__init__.py` 会回落到 `scripts/`，所以**本地怎么测都是好的**，
    只有 `pip install` 后才会暴露「旧核心」。

用法：
  python scripts/sync_sdk_mods.py           # 把 scripts/*.py 全量同步进 _mods/
  python scripts/sync_sdk_mods.py --check   # 只校验一致性，不一致退出码 1（CI 用）

同步范围与 `.gitignore` 无关：`_mods/` 是构建产物。本脚本只负责「内容一致」，
不碰 git 跟踪状态。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "scripts"
DST = ROOT / "lingshu_core" / "_mods"

# 与 sync_engine.py 同款排除：测试、临时脚本、备份残片不进 SDK。
SKIP_NAMES = {
    "sync_engine.py", "sync_sdk_mods.py", "make_manifest.py", "make_checksums.py",
    "check_version.py", "make_plugin_zip.py", "run_tests.py", "release.py",
    "prepublish_tests.py", "npm_prepack.py",
}
SKIP_PREFIX = ("test_", "_tmp", "_")
SKIP_SUFFIX = (".bak", ".bak-ucf-fix", ".orig", ".rej")


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8-sig")


def sources() -> list[Path]:
    out = []
    for p in sorted(SRC.glob("*.py")):
        if p.name in SKIP_NAMES:
            continue
        if p.name.startswith(SKIP_PREFIX):
            continue
        if any(p.name.endswith(x) for x in SKIP_SUFFIX):
            continue
        out.append(p)
    return out


def _diff() -> tuple[list[str], list[str], list[str]]:
    """返回 (缺失, 内容不一致, 多余)。"""
    src = sources()
    src_names = {p.name for p in src}
    dst_names = {p.name for p in DST.glob("*.py")} if DST.is_dir() else set()
    missing, stale = [], []
    for p in src:
        d = DST / p.name
        if not d.is_file():
            missing.append(p.name)
        elif _norm(_read(p)) != _norm(_read(d)):
            stale.append(p.name)
    extra = sorted(dst_names - src_names)
    return sorted(missing), sorted(stale), extra


def cmd_check() -> int:
    missing, stale, extra = _diff()
    if not missing and not stale and not extra:
        n = len(sources())
        print("[sdk-mods] OK：%d 个模块与 scripts/ 一致" % n)
        return 0
    print("[sdk-mods] 不一致：缺失 %d / 内容过时 %d / 多余 %d" %
          (len(missing), len(stale), len(extra)))
    if missing:
        print("  缺失：%s" % ", ".join(missing[:15]))
    if stale:
        print("  过时：%s" % ", ".join(stale[:15]))
    if extra:
        print("  多余：%s" % ", ".join(extra[:15]))
    print("  跑 `python scripts/sync_sdk_mods.py` 修平。")
    return 1


def cmd_sync() -> int:
    DST.mkdir(parents=True, exist_ok=True)
    added = updated = removed = 0
    for p in sources():
        d = DST / p.name
        if not d.is_file():
            added += 1
        elif _norm(_read(p)) != _norm(_read(d)):
            updated += 1
        else:
            continue
        shutil.copy2(p, d)
    # 多余副本（scripts 里已删/改名的）一并移除，避免打旧模块进 wheel
    src_names = {p.name for p in sources()}
    for d in sorted(DST.glob("*.py")):
        if d.name not in src_names:
            d.unlink()
            removed += 1
    print("[sdk-mods] 已同步：新增 %d / 更新 %d / 移除 %d，共 %d 个模块" %
          (added, updated, removed, len(list(DST.glob("*.py")))))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="同步 lingshu_core/_mods 与 scripts/")
    ap.add_argument("--check", action="store_true", help="只校验，不写")
    args = ap.parse_args(argv)
    return cmd_check() if args.check else cmd_sync()


if __name__ == "__main__":
    sys.exit(main())
