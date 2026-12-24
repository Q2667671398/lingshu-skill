#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成技能发布清单 manifest.json（文件相对路径 + SHA256 + size + version）。

用法：
  python scripts/make_manifest.py            # 在仓库根生成 manifest.json
  python scripts/make_manifest.py --check    # 只校验现有 manifest 与工作区是否一致

扫描范围：SKILL.md、SKILL-lite.md、SKILL-tiny.md、scripts/、assets/、docs/、
cordis-plugin/、CHANGELOG.md、README.md、package.json、cordis.patch.yml、
index.js、start-panel.bat。
排除：__pycache__、.git、*.pyc、.lingshu-* 标记、_ 开头的临时目录、
scripts/test_*.py（自测脚本）、scripts/astrbot_plugin_lingshu/（宿主侧插件，
独立发布，不随灵枢安装）。

清单即发布契约：apply_update 只部署清单里的文件，所以漏扫目录 = 文件永远
装不到用户机器；check() 会做目录覆盖面自检，防止再漏。

manifest 内置 version 与 SKILL.md 一致性校验，不一致 exit 非 0；
pre-commit 钩子与 check_version.py 可复用本文件的 read functions。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r"^version:\s*([0-9][0-9.]*)\s*$", re.MULTILINE)
SCAN_FILES = ["SKILL.md", "SKILL-lite.md", "SKILL-tiny.md", "CHANGELOG.md",
              "README.md", "package.json", "cordis.patch.yml", "index.js",
              "start-panel.bat"]
SCAN_DIRS = ["scripts", "assets", "docs", "cordis-plugin"]
EXCLUDE_PARTS = {"__pycache__", ".git"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".tmp", ".lock", ".corrupt", ".log")
EXCLUDE_NAMES = {".lingshu-source", ".lingshu-sha", "AGENTS.md", "manifest.json"}
# 不随技能发布的子树：AstrBot 宿主插件（需独立装进 AstrBot 的 data/plugins）
EXCLUDE_PREFIXES = ("scripts/astrbot_plugin_lingshu/",)


def _excluded(rel: str, name: str) -> bool:
    """rel 是否属于发布排除项（测试脚本、宿主插件、缓存/临时文件等）。"""
    if (EXCLUDE_PARTS & set(rel.split("/"))
            or rel.endswith(EXCLUDE_SUFFIX)
            or name in EXCLUDE_NAMES
            or name.startswith("_")
            or rel.startswith(EXCLUDE_PREFIXES)):
        return True
    # 自测脚本（test_*.py）是开发资产，不装进用户机器
    return name.startswith("test_") and name.endswith(".py")


# 二进制扩展名白名单（图片、图标、音频等）：绝不执行换行符归一化
BINARY_EXTS = {".png", ".ico", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".woff", ".woff2", ".ttf"}


def sha256_file(p: Path) -> tuple[str, int]:
    """计算文件的 SHA256 与大小。
    LS-121（v5.62）：仅对文本文件执行换行符归一化（CRLF→LF + 剥 BOM）；
    二进制文件（如 png, ico）按原始字节计算哈希与大小，绝不能当作文本替换字节破坏文件哈希！
    """
    if p.suffix.lower() in BINARY_EXTS:
        h = hashlib.sha256()
        size = 0
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
                size += len(chunk)
        return h.hexdigest(), size

    h = hashlib.sha256()
    size = 0
    first = True
    tail = b""
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            if first:
                first = False
                if chunk.startswith(b"\xef\xbb\xbf"):
                    chunk = chunk[3:]
            chunk = tail + chunk
            tail = chunk[-1:] if chunk.endswith(b"\r") else b""
            if tail:
                chunk = chunk[:-1]
            chunk = chunk.replace(b"\r\n", b"\n")
            h.update(chunk)
            size += len(chunk)
    if tail:
        h.update(tail.replace(b"\r\n", b"\n"))
        size += len(tail)
    return h.hexdigest(), size


def read_skill_version(root: Path = ROOT) -> str:
    m = VERSION_RE.search((root / "SKILL.md").read_text(encoding="utf-8-sig"))
    if not m:
        raise SystemExit("[manifest] SKILL.md 里读不出 version 字段")
    return m.group(1).strip()


def _tracked_files(root: Path) -> set[str] | None:
    """git 仓库里返回被跟踪文件的相对路径集合；非仓库/失败返回 None。

    为什么要这个：docs/ 下可能有作者本地保留的草稿（.gitignore 里写着"永不推送"），
    扫描时若只看磁盘，就会把它们算进发布清单——本地 --check 通过，CI 干净检出后
    必然报"清单里的文件不存在"。清单是发布契约，只该包含会被发布的东西。
    """
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], timeout=30,
                           capture_output=True)
    except OSError:
        return None
    if r.returncode != 0:
        return None
    return {p for p in r.stdout.decode("utf-8", "surrogateescape").split("\0") if p}


def _untracked_candidates(root: Path = ROOT) -> list[str]:
    """扫描范围内、**还没 git add**、也没被 .gitignore 忽略的文件。

    清单只收被跟踪文件（见 _tracked_files），所以"新建文件忘了 git add"会让清单
    静默少收一条：本地 --check 绿、CI 干净检出后报"清单与工作区不一致"。v3.45 就
    是这么红的；v3.48 新增 docs 文件时又差点重演（差一步就把 64 项的清单带上去）。
    这里把这类文件显式找出来：生成时警告，--check 时直接判红。
    """
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--others",
                            "--exclude-standard"], capture_output=True, timeout=30)
    except OSError:
        return []
    if r.returncode != 0:
        return []
    out = []
    for name in sorted(p for p in r.stdout.decode("utf-8", "surrogateescape").split("\0") if p):
        if name not in SCAN_FILES and not any(name.startswith(d + "/") for d in SCAN_DIRS):
            continue
        if _excluded(name, Path(name).name):
            continue
        out.append(name)
    return out


def scan_files(root: Path = ROOT) -> dict:
    """返回 {相对路径(posix): {"sha256":…, "size":…}}，键已排序。"""
    files: dict[str, dict] = {}
    tracked = _tracked_files(root)   # git 仓库：只收被跟踪文件（见 _tracked_files 注释）
    for name in SCAN_FILES:
        p = root / name
        if p.is_file() and (tracked is None or name in tracked):
            sha, size = sha256_file(p)
            files[name] = {"sha256": sha, "size": size}
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for f in sorted(base.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root).as_posix()
            if tracked is not None and rel not in tracked:
                continue
            if _excluded(rel, f.name):
                continue
            sha, size = sha256_file(f)
            files[rel] = {"sha256": sha, "size": size}
    return dict(sorted(files.items()))


def build_manifest(root: Path = ROOT) -> dict:
    version = read_skill_version(root)
    return {"version": version, "files": scan_files(root)}


def check(root: Path = ROOT) -> int:
    mf = root / "manifest.json"
    if not mf.is_file():
        print("[manifest] manifest.json 不存在，先运行 python scripts/make_manifest.py 生成", file=sys.stderr)
        return 1
    cur = build_manifest(root)
    old = json.loads(mf.read_text(encoding="utf-8"))
    old_v = str(old.get("version", ""))
    if old_v != cur["version"]:
        print(f"[manifest] 拒绝：manifest.json version（{old_v}）与 SKILL.md version"
              f"（{cur['version']}）不一致。重新运行 python scripts/make_manifest.py。",
              file=sys.stderr)
        return 1
    if old.get("files") != cur["files"]:
        # BUG-07 修复（v6.41.63）：旧代码只算键集合对称差——纯哈希漂移时
        # drift=[]，消息里「如 []」毫无信息量。键差异与哈希漂移分开报。
        old_files = old.get("files") or {}
        new_files = cur["files"]
        key_drift = sorted(set(old_files) ^ set(new_files))
        hash_drift = sorted(k for k in (set(old_files) & set(new_files))
                            if old_files[k] != new_files[k])
        parts = []
        if key_drift:
            parts.append(f"键集合差异（如 {key_drift[:5]}）")
        if hash_drift:
            parts.append(f"哈希漂移（如 {hash_drift[:5]}）")
        print(f"[manifest] manifest.json 与工作区不一致：{'；'.join(parts)}。"
              "重新运行 python scripts/make_manifest.py。", file=sys.stderr)
        return 1
    # 新建文件忘了 git add：清单会静默少收（本地绿、CI 红）。这里直接判红，别等 CI。
    loose = _untracked_candidates(root)
    if loose:
        print(f"[manifest] 拒绝：{len(loose)} 个发布范围内的文件还没 git add，"
              f"清单必然漏收（如 {loose[:3]}）。先 git add 再重跑本检查。", file=sys.stderr)
        return 1
    # 覆盖面自检（#73：逐文件比对）：发布目录里每个"应发布"的磁盘文件都必须在
    # 清单里；反向清单里也不该有磁盘上不存在的 key。整目录漏扫（如 cordis-plugin
    # 没进 SCAN_DIRS）会让该目录全部文件报"漏"，部分漏（10 进 1）也能检出。
    # 只比较"被 git 跟踪"的文件：.gitignore 里的本地草稿不算发布内容（否则本地
    # 检查通过、CI 干净检出必失败，见 #15）。
    tracked = _tracked_files(root)
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        disk = set()
        for f in base.rglob("*"):
            if not f.is_file():
                continue
            rel = f.relative_to(root).as_posix()
            if tracked is not None and rel not in tracked:
                continue
            if _excluded(rel, f.name):
                continue
            disk.add(rel)
        keys = {k for k in cur["files"] if k.startswith(d + "/")}
        missing = sorted(disk - keys)
        extra = sorted(keys - disk)
        if missing or extra:
            if missing:
                print(f"[manifest] 拒绝：{d}/ 下 {len(missing)} 个磁盘文件不在清单（如 {missing[:3]}），"
                      "检查 SCAN_DIRS 与排除规则", file=sys.stderr)
            if extra:
                print(f"[manifest] 拒绝：{d}/ 清单里有 {len(extra)} 个磁盘上不存在的文件（如 {extra[:3]}）",
                      file=sys.stderr)
            return 1
    print(f"[manifest] OK：v{cur['version']}，{len(cur['files'])} 个文件哈希全部一致")
    return 0


def build(root: Path = ROOT) -> int:
    data = build_manifest(root)
    out = root / "manifest.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(f"[manifest] 已生成 {out}：v{data['version']}，{len(data['files'])} 个文件")
    loose = _untracked_candidates(root)
    if loose:
        print(f"[manifest] 警告：{len(loose)} 个发布范围内的文件还没 git add，"
              f"本次清单没收它们（{loose[:3]}{' …' if len(loose) > 3 else ''}）。"
              "git add 之后重新生成一次。", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="灵枢：生成/校验 manifest.json 发布清单")
    ap.add_argument("--check", action="store_true", help="校验现有 manifest 与工作区一致")
    args = ap.parse_args(argv)
    return check() if args.check else build()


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
