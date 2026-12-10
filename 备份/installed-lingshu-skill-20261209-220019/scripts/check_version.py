#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""发布前版本绑定检查：改了代码就必须升 SKILL.md 的 version。

用法：
  python scripts/check_version.py            # 比较工作区（含暂存）与 HEAD
  python scripts/check_version.py --staged   # 只比较暂存区（pre-commit 钩子用）
  python scripts/check_version.py --install  # 把 pre-commit 钩子装进 .git/hooks

规则：代码文件（scripts/、assets/、cordis-plugin/、根目录启动脚本与 json）
有变更，但 SKILL.md 的 version 与基准版本相同 → 退出码 1，拒绝提交。
文档（docs/、README、CHANGELOG、SKILL-lite/tiny）不算代码，不触发。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r"^version:\s*([0-9][0-9.]*)\s*$", re.MULTILINE)
CODE_PREFIXES = ("scripts/", "assets/", "cordis-plugin/")
# index.js（Cordis 根包入口，行为变更 = 能力变更）、cordis.patch.yml 一并算代码（#17）
CODE_ROOT_FILES = {"start-panel.bat", "package.json", "index.js", "cordis.patch.yml"}
DOC_NAMES = {"README.md", "CHANGELOG.md", "AGENTS.md"}
# SKILL.md 是能力文件：正文即模型行为，变更必须升版本（#18）。
# SKILL-lite/tiny 是裁剪文档，不触发。
CAPABILITY_NAMES = {"SKILL.md"}


def _git(args: list[str]) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, timeout=30,
                             text=True, encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    return out.stdout if out.returncode == 0 else None


def _read_version(text: str) -> str | None:
    m = VERSION_RE.search(text or "")
    return m.group(1).strip() if m else None


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _is_code(path: str) -> bool:
    p = _norm(path)
    name = Path(p).name
    # v3.61：派生清单不算代码。`CHECKSUMS.json` 只是「上面那批文件的哈希表」，
    # 它变必然是因为别的文件变了；把它算作代码会导致「改文档 → 重生成校验和 →
    # 被要求再升一次版本」的无谓 bump（见台账已知问题 #4）。哈希一致性本身由
    # `make_checksums.py --check` 与 CI 单独把关，不依赖这里。
    if name == "CHECKSUMS.json" or p == "manifest.json":
        return False
    if name in CAPABILITY_NAMES:
        return True   # SKILL.md 正文变更必须走版本检查（#18）
    if name in DOC_NAMES or p.startswith("docs/") or name in {"SKILL-lite.md", "SKILL-tiny.md"}:
        return False
    if p in CODE_ROOT_FILES:
        return True
    return p.startswith(CODE_PREFIXES)


def _changed_files(staged: bool, base: str) -> list[str]:
    if staged:
        raw = _git(["diff", "--cached", "--name-only", "--diff-filter=ACMRT"])
        return [x for x in (raw or "").splitlines() if x.strip()]
    # 工作区模式用 git status：git diff 看不到未跟踪的新文件（新增模块/脚本是最常见的
    # "改了代码"场景），漏掉它们就等于放行。状态码含 ??（未跟踪）、A/M/D/R 等。
    raw = _git(["status", "--porcelain"])
    files = []
    for line in (raw or "").splitlines():
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:               # 重命名：取新路径
            path = path.split(" -> ", 1)[1]
        files.append(path.strip().strip('"'))
    return files


def _check_version_alignment(git_base_ver: str | None, cur_ver: str | None = None) -> int:
    """LS-128（v5.64）：版本字符串一致性检查（Git/非 Git 环境通用）。

    五处版本必须对齐：SKILL.md / CHANGELOG 首节 / SKILL-lite / SKILL-tiny / manifest / package.json / README。
    cur_ver 缺省时从盘上 SKILL.md 读。
    """
    if cur_ver is None:
        p = ROOT / "SKILL.md"
        if not p.exists():
            print("[version] 工作区没有 SKILL.md，跳过")
            return 0
        cur_ver = _read_version(p.read_text(encoding="utf-8-sig"))
        if cur_ver is None:
            print("[version] 读不出 SKILL.md 的 version，跳过")
            return 0

    # CHANGELOG 首条目标题必须就是当前版本
    cl_path = ROOT / "CHANGELOG.md"
    if cl_path.exists():
        try:
            cl_head = cl_path.read_text(encoding="utf-8-sig")
        except OSError:
            cl_head = ""
        m_first = None
        for line in cl_head.splitlines():
            if re.match(r"^##\s+", line):
                m_first = line
                break
        if m_first is not None:
            m_v = re.search(r"v?(\d+\.\d+(?:\.\d+)?)", m_first)
            first_ver = m_v.group(1) if m_v else None
            if first_ver and first_ver != cur_ver:
                print(f"[version] 拒绝：CHANGELOG.md 首条目是 v{first_ver}"
                      f"（{m_first.strip()}），与 SKILL.md version（{cur_ver}）不一致。"
                      f"先在 CHANGELOG 顶部补 v{cur_ver} 小节。", file=sys.stderr)
                return 1

    # SKILL-lite / SKILL-tiny 版本必须与 SKILL.md 一致
    for _rel in ("SKILL-lite.md", "SKILL-tiny.md"):
        _p = ROOT / _rel
        if not _p.is_file():
            continue
        _m = re.search(r"^version:\s*([\d.]+)", _p.read_text(encoding="utf-8-sig"), re.M)
        if not _m:
            continue
        if _m.group(1) != cur_ver:
            print(f"[version] 拒绝：{_rel} version（{_m.group(1)}）与 SKILL.md "
                  f"version（{cur_ver}）不一致。", file=sys.stderr)
            return 1

    # manifest.json version 必须与 SKILL.md 完全一致
    mf_path = ROOT / "manifest.json"
    if mf_path.exists():
        try:
            mf_v = str(json.loads(mf_path.read_text(encoding="utf-8")).get("version", ""))
        except (OSError, ValueError):
            mf_v = None
        if mf_v is not None and mf_v != cur_ver:
            print(f"[version] 拒绝：manifest.json version（{mf_v}）与 SKILL.md version"
                  f"（{cur_ver}）不一致。运行 python scripts/make_manifest.py 重新生成。",
                  file=sys.stderr)
            return 1

    # package.json 版本须为 SKILL.md 的 X.Y.0 映射
    pkg_path = ROOT / "package.json"
    if pkg_path.exists():
        try:
            pkg_v = str(json.loads(pkg_path.read_text(encoding="utf-8")).get("version", ""))
        except (OSError, ValueError):
            pkg_v = None
        expected = f"{cur_ver}.0" if re.fullmatch(r"\d+\.\d+", cur_ver) else None
        if pkg_v is not None and expected and pkg_v != expected:
            print(f"[version] 拒绝：package.json version（{pkg_v}）应为 SKILL.md v{cur_ver}"
                  f" 的映射 {expected}。", file=sys.stderr)
            return 1

    # README「当前版本 vX.Y」须与 SKILL.md 一致
    readme_path = ROOT / "README.md"
    if readme_path.exists():
        try:
            rm_text = readme_path.read_text(encoding="utf-8-sig")
        except OSError:
            rm_text = ""
        m_rm = re.search(r"当前版本\s*\*\*?v?(\d+\.\d+(?:\.\d+)?)", rm_text)
        if m_rm and m_rm.group(1) != cur_ver:
            print(f"[version] 拒绝：README「当前版本」是 v{m_rm.group(1)}，与 SKILL.md"
                  f"（{cur_ver}）不一致。", file=sys.stderr)
            return 1

    # JSON 交付物禁止 UTF-8 BOM
    for jname in ("package.json", "manifest.json"):
        jp = ROOT / jname
        if jp.exists():
            try:
                head = jp.read_bytes()[:3]
            except OSError:
                continue
            if head == b"\xef\xbb\xbf":
                print(f"[version] 拒绝：{jname} 带 UTF-8 BOM，dsh 安装校验会失败。",
                      file=sys.stderr)
                return 1

    # Git 环境下额外检查：代码有变更时必须升版本
    if git_base_ver is not None and git_base_ver != cur_ver:
        cl_path = ROOT / "CHANGELOG.md"
        if not cl_path.exists():
            print("[version] 拒绝：版本升了但 CHANGELOG.md 不存在。", file=sys.stderr)
            return 1
        cl = cl_path.read_text(encoding="utf-8-sig")
        pat = re.compile(r"^##\s+v?" + re.escape(cur_ver) + r"(?:\b|\.)", re.MULTILINE)
        if not pat.search(cl):
            print(f"[version] 拒绝：CHANGELOG.md 里没有 v{cur_ver} 的小节", file=sys.stderr)
            return 1
    return 0


def check(staged: bool = False, base: str = "HEAD") -> int:
    # LS-128（v5.64）：非 Git 环境也执行版本一致性检查！
    _inside_git = _git(["rev-parse", "--is-inside-work-tree"]) is not None
    if not _inside_git:
        print("[version] 非 Git 环境：执行版本字符串一致性检查（跳过变更检测部分）")
        return _check_version_alignment(git_base_ver=None)
    head_text = _git(["show", "HEAD:SKILL.md"])
    if head_text is None:
        print("[version] 还没有 HEAD 版本（首次提交），跳过")
        return 0
    if staged:
        cur_text = _git(["show", ":SKILL.md"])
        if cur_text is None:
            print("[version] 暂存区里没有 SKILL.md，跳过")
            return 0
    else:
        path = ROOT / "SKILL.md"
        if not path.exists():
            print("[version] 工作区没有 SKILL.md，跳过")
            return 0
        cur_text = path.read_text(encoding="utf-8-sig")

    old_ver = _read_version(head_text)
    new_ver = _read_version(cur_text)
    if old_ver is None or new_ver is None:
        print("[version] 读不出 SKILL.md 的 version，跳过")
        return 0

    # 基础版本对齐检查
    rc = _check_version_alignment(git_base_ver=old_ver, cur_ver=new_ver)
    if rc != 0:
        return rc

    # Git 专属：代码变更检测（要求升版本）
    code = [p for p in _changed_files(staged, base) if _is_code(p)]
    if not code:
        return 0
    if old_ver == new_ver:
        print(f"[version] 拒绝：代码文件有 {len(code)} 处变更，但 SKILL.md 的 version "
              f"仍是 v{old_ver}。先升版本再提交。", file=sys.stderr)
        for p in code[:10]:
            print(f"  - {p}", file=sys.stderr)
        return 1
    cl_path = ROOT / "CHANGELOG.md"
    if not cl_path.exists():
        print("[version] 拒绝：版本升了但 CHANGELOG.md 不存在。", file=sys.stderr)
        return 1
    cl = cl_path.read_text(encoding="utf-8-sig")
    pat = re.compile(r"^##\s+v?" + re.escape(new_ver) + r"(?:\b|\.)", re.MULTILINE)
    if not pat.search(cl):
        print(f"[version] 拒绝：CHANGELOG.md 里没有 v{new_ver} 的小节", file=sys.stderr)
        return 1
    print(f"[version] OK：代码变更 {len(code)} 处，版本 v{old_ver} → v{new_ver}，"
          f"CHANGELOG 已含 v{new_ver} 小节")
    return 0
def install_hook() -> int:
    hook_dir = ROOT / "scripts" / "hooks"
    if not hook_dir.is_dir():
        print(f"[version] 找不到钩子目录：{hook_dir}", file=sys.stderr)
        return 2
    git_dir = _git(["rev-parse", "--git-dir"])
    if git_dir is None:
        print("[version] 不是 git 仓库，无法安装钩子", file=sys.stderr)
        return 2
    target_dir = (ROOT / git_dir.strip()).resolve() / "hooks"
    target_dir.mkdir(parents=True, exist_ok=True)
    installed = []
    for hook_src in sorted(hook_dir.glob("*")):
        if not hook_src.is_file():
            continue
        target = target_dir / hook_src.name
        if target.exists():
            backup = target.with_name(f"{hook_src.name}.bak-{time.strftime('%Y%m%d%H%M%S')}")
            shutil.copy2(target, backup)
            print(f"[version] 已备份原钩子：{backup}")
        shutil.copy2(hook_src, target)
        try:
            target.chmod(target.stat().st_mode | 0o111)
        except OSError:
            pass
        installed.append(hook_src.name)
    print(f"[version] 已安装钩子：{', '.join(installed)} → {target_dir}")
    print("  · pre-commit：代码有变更而 SKILL.md 版本没升，提交会被拒绝。")
    print("  · pre-push  ：推 main 前必须有与版本对应的 tag（缺则自动创建并拒绝本次推送）。")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="灵枢：改代码必须升版本")
    ap.add_argument("--staged", action="store_true", help="只检查暂存区（pre-commit 用）")
    # v3.78：删除原来虚假的 --base 参数——它接收后从未被使用（基准版本恒从 HEAD
    # 读），用户以为指定了基准实际无效。传 --base 现在会被 argparse 明确拒绝。
    ap.add_argument("--install", action="store_true", help="安装 pre-commit 钩子")
    args = ap.parse_args(argv)
    if args.install:
        return install_hook()
    return check(args.staged)


def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows 控制台（cp1252/cp936）编不了中文就崩。

    为什么必须有：CI 的 windows-latest stdout 是 cp1252，脚本一 print 中文就
    UnicodeEncodeError 直接退出（实测 sync_engine.py 因此挂掉，Ubuntu 同期正常）。
    这不是业务 bug，是"中文输出 + 非 UTF-8 控制台"的必然结果。

    reconfigure 不可用（3.6 及更早 / 被替换过的流）时静默跳过，绝不因此再崩。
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
        # 退路：包一层 UTF-8 writer（errors=replace，坏字符变 ?，不打断程序）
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
    sys.exit(main())
