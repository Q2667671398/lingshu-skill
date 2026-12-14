#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付前把「本地测试」从暂存区摘回去（§7 #39）。

背景：仓库里只跟踪 45 个测试文件，其余几十个是本地专用（真机探针/一次性回归）。
交付纪律一直是手工 `git add -A` 之后再用 `git ls-tree -r HEAD --name-only tests/`
求差集 `git reset`——靠手工记，容易漏（漏了就把本地测试推上去了）。

本脚本把这一步固化：
    python scripts/prepublish_tests.py            # 只看会动哪些（默认干跑）
    python scripts/prepublish_tests.py --apply    # 真正把未跟踪的测试移出暂存区

判定口径：**以 HEAD 里的 tests/ 清单为准**（`git ls-tree`），不猜、不看 .gitignore。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{r.stderr.strip()[:300]}")
    return r.stdout


def tracked_tests() -> set:
    out = _git("ls-tree", "-r", "HEAD", "--name-only", "tests/")
    return {ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()}


def staged_tests() -> set:
    """当前**暂存区**里的 tests/ 文件（相对仓库根，正斜杠）。"""
    out = _git("diff", "--cached", "--name-only", "--diff-filter=AM")
    return {ln.strip().replace("\\", "/") for ln in out.splitlines()
            if ln.strip().startswith("tests/")}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    apply_ = "--apply" in argv

    try:
        head = tracked_tests()
        staged = staged_tests()
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    extra = sorted(staged - head)
    missing = sorted(head - {p for p in staged} )  # 仅提示：HEAD 里有但本次没动，正常
    print(f"[prepublish] HEAD 跟踪 tests/：{len(head)} 个；本次暂存：{len(staged)} 个")
    if not extra:
        print("[prepublish] 暂存区没有「未跟踪的测试」——可以直接提交。")
        return 0

    print(f"[prepublish] 需要移出暂存的未跟踪测试 {len(extra)} 个：")
    for p in extra:
        print("   -", p)
    if not apply_:
        print("\n（干跑。加 --apply 才会真的执行 `git reset`）")
        return 0

    ok = 0
    for p in extra:
        r = subprocess.run(["git", "reset", "-q", "HEAD", "--", p], cwd=ROOT, timeout=30,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0:
            ok += 1
        else:
            print(f"   [失败] {p}: {r.stderr.strip()[:120]}", file=sys.stderr)
    print(f"[prepublish] 已移出暂存 {ok}/{len(extra)} 个（文件仍在磁盘上，只是不提交）。")
    return 0 if ok == len(extra) else 1


if __name__ == "__main__":
    for _n in ("stdout", "stderr"):
        _s = getattr(sys, _n, None)
        _f = getattr(_s, "reconfigure", None)
        if callable(_f):
            try:
                _f(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass
    sys.exit(main())