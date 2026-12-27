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
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GIT = ROOT / ".git"

# 待办 #9（凭据泄露）：**绝不把远程地址/令牌写进源码**——本文件会随 npm 包发到每个
# 用户机器上。原来这里硬编码了带令牌的 gitee 地址（已脱敏为 REDACTED_GITEE_TOKEN），
# 但仍属结构性隐患：任何人都能顺着它知道账号并诱导填回令牌。
# 现在改为运行时从现有 `.git/config`（活的那份）读取；读不到就问环境变量；
# 都没有就不写 remote（config 只需 core/user 段，git 会沿用已有 remote）。
DEFAULT_REMOTE_ENV = ("LINGSHU_GIT_REMOTE", "GIT_REMOTE_URL")


def _existing_remote() -> str:
    """从现有 .git/config 里读出 remote url（原样，可能含凭据，只在内存里用、不落源码）。"""
    cfg = GIT / "config"
    try:
        if cfg.is_file():
            txt = cfg.read_text(encoding="utf-8", errors="replace")
            import re as _re
            m = _re.search(r'url\s*=\s*(\S+)', txt)
            if m:
                return m.group(1)
    except OSError:
        pass
    for name in DEFAULT_REMOTE_ENV:
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    return ""


def _existing_user() -> tuple[str, str]:
    """从 .git/config 读 user.name/email；读不到就用占位（不写死真人姓名）。"""
    cfg = GIT / "config"
    name, email = "", ""
    try:
        if cfg.is_file():
            txt = cfg.read_text(encoding="utf-8", errors="replace")
            import re as _re
            mn = _re.search(r'name\s*=\s*(.+)', txt)
            me = _re.search(r'email\s*=\s*(\S+)', txt)
            name = mn.group(1).strip() if mn else ""
            email = me.group(1).strip() if me else ""
    except OSError:
        pass
    return (name or (os.environ.get("GIT_USER_NAME") or "lingshu"),
            email or (os.environ.get("GIT_USER_EMAIL") or "lingshu@localhost"))

CONFIG_TEMPLATE_HEAD = """[core]
\trepositoryformatversion = 0
\tfilemode = false
\tbare = false
\tlogallrefupdates = true
\tsymlinks = false
\tignorecase = true
"""
CONFIG_TEMPLATE_REMOTE = """[remote "gitee"]
\turl = {remote}
\tfetch = +refs/heads/*:refs/remotes/gitee/*
[branch "main"]
\tremote = gitee
\tmerge = refs/heads/main
"""
CONFIG_TEMPLATE_USER = """[user]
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
        # 待办 #9：remote 只在「现有 .git/config 或环境变量里有」时才写，
        # 绝不把账号/令牌从源码里补回去（本文件会进 npm 包）。
        _remote = _existing_remote()
        _uname, _uemail = _existing_user()
        _cfg = CONFIG_TEMPLATE_HEAD
        if _remote:
            _cfg += CONFIG_TEMPLATE_REMOTE.format(remote=_remote)
        _cfg += CONFIG_TEMPLATE_USER.format(uname=_uname, uemail=_uemail)
        (GIT / "config").write_text(_cfg, encoding="utf-8")
        acted.append("重建 config（%s + user 身份）" % ("含 remote" if _remote else "无 remote，需自行补"))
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
