#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""git 自检自愈：.git 三个关键文件缺失时自动重建。

## 为什么需要它

实测这个仓库的 `.git/HEAD`、`.git/config`、`.git/index` **反复丢失**（2026-12-14 一天内 5 次），
表现是 `git status` 报 "not a git repository"，`git ls-files` 返回空 ——
而 `make_manifest.py` 依赖 `git ls-files` 收文件清单，于是 manifest 从 134 个文件
误变成 190 个（把不该发布的临时文件全收进去）。

**根因未查明**。已排除：灵枢自身代码不删 .git（只读 HEAD 的 mtime 做缓存失效）。
嫌疑：danger-guard 插件在执行高危操作前会**备份整个仓库目录**（含 .git），
其备份记录里残留过 Windows 保留名 CON 的条目，但**未确证**因果关系。

既然根因不明，就做能立刻恢复的自愈：丢失的是三个可重建的文件，
`objects/` 与 `refs/` 一直完好（提交历史从未丢）。

用法：
  python scripts/git_doctor.py           # 检查并按需修复
  python scripts/git_doctor.py --check   # 只检查，不写（无缺失时退出码 0）
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GIT = ROOT / ".git"

# 远程地址里内嵌了推送凭据。重建 config 时必须带上，否则 push 会要用户名密码。
DEFAULT_REMOTE = ("https://htmcwy_0:346093dc9dc7ce2b129d09eef7fa2618"
                  "@gitee.com/htmcwy_0/lingshu-skill.git")
DEFAULT_USER = ("溅笛", "2667671398@qq.com")

CONFIG_TEMPLATE = """[core]
\trepositoryformatversion = 0
\tfilemode = false
\tbare = false
\tlogallrefupdates = true
\tsymlinks = false
\tignorecase = true
[remote "gitee"]
\turl = {remote}
\tfetch = +refs/heads/*:refs/remotes/gitee/*
[branch "main"]
\tremote = gitee
\tmerge = refs/heads/main
[user]
\tname = {uname}
\temail = {uemail}
"""


def _run(*args, timeout: int = 120):
    try:
        r = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def missing() -> list[str]:
    """返回缺失的关键文件（相对 .git）。"""
    out = []
    for name in ("HEAD", "config", "index"):
        if not (GIT / name).exists():
            out.append(name)
    return out


def current_branch_ref() -> str:
    """从 refs/heads 推断当前分支（不依赖 HEAD，因为它可能已经丢了）。"""
    heads = GIT / "refs" / "heads"
    if heads.is_dir():
        names = [p.name for p in heads.iterdir() if p.is_file()]
        if "main" in names:
            return "refs/heads/main"
        if names:
            return "refs/heads/" + sorted(names)[0]
    return "refs/heads/main"


def repair(verbose: bool = True) -> tuple[bool, list[str]]:
    """检查并修复。返回 (是否修复过, 做了什么)。"""
    gone = missing()
    if not gone:
        return False, []
    if not (GIT / "objects").is_dir() or not (GIT / "refs").is_dir():
        # objects/refs 没了就不是"三个可重建文件"能解决的事了，别乱动
        return False, ["objects/ 或 refs/ 也缺失——这不是可自愈的情况，请人工处理"]

    acted = []
    ref = current_branch_ref()
    if "HEAD" in gone:
        (GIT / "HEAD").write_text(f"ref: {ref}\n", encoding="utf-8")
        acted.append(f"重建 HEAD -> ref: {ref}")
    if "config" in gone:
        (GIT / "config").write_text(
            CONFIG_TEMPLATE.format(remote=DEFAULT_REMOTE,
                                   uname=DEFAULT_USER[0], uemail=DEFAULT_USER[1]),
            encoding="utf-8")
        acted.append("重建 config（含 remote 凭据 + user 身份）")
    if "index" in gone:
        # index 不手写：让 git 按 HEAD 自己重建，它才知道每个文件的 blob hash
        rc, _, err = _run("reset", "-q")
        _rc2, so2, _ = _run("ls-files")
        n = len(so2.splitlines()) if so2 else 0
        acted.append(f"git reset 重建 index（rc={rc}，跟踪 {n} 个文件）")
        if err and verbose:
            acted.append("  stderr: " + err[:160])
    return True, acted


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="git 自检自愈")
    ap.add_argument("--check", action="store_true", help="只检查，不修复")
    a = ap.parse_args(argv)

    gone = missing()
    if not gone:
        print("[git-doctor] OK：HEAD/config/index 齐全")
        return 0
    print("[git-doctor] 缺失：" + ", ".join(gone))
    if a.check:
        return 1
    fixed, acted = repair()
    for line in acted:
        print("  " + line)
    if not fixed:
        print("[git-doctor] 无法自动修复，请人工处理")
        return 1
    # 复核
    left = missing()
    if left:
        print("[git-doctor] 修复后仍缺：" + ", ".join(left))
        return 1
    _rc, head, _ = _run("log", "--oneline", "-1")
    print("[git-doctor] 已修复；HEAD 提交：" + (head[:80] or "（读不到）"))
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
