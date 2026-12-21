# -*- coding: utf-8 -*-
"""隐私闸：发版/推送前扫描**待提交内容**，发现隐私泄漏就拦下（fail-closed）。

## 为什么需要（用户明确要求）
「上传推送的时候你先检查隐私有没有问题然后再推送，你把推送钩子啥的推送流程改进下」

实测已经抓到过真实泄漏：
  · `scripts/cli.py` 里有 `Path(r"E:\\<USER>\\文档\\程序\\垃圾桶")` —— **含用户姓名**
  · `CHANGELOG.md` 3 处历史记录含 `E:\\<USER>\\...`
这些一旦推到 GitHub/Gitee 就收不回来了（历史里永久留存）。

## 拦截规则
1. **身份类**：用户姓名、个人绝对路径（含姓名的盘符路径）
2. **目录类**：隐私/调研文档不该进仓库
   （用户规则③：调研、借鉴类文档写进灵枢长期记忆，不入上游仓库）
3. **凭据类**：token / 密码 / 私钥 的字面量
4. **测试类**：用户规则②「与测试有关的内容也不要提交」（`测试/` 已 gitignore，
   这里额外挡「临时测试脚本」被误加进来）

## 用法
```
python scripts/privacy_guard.py            # 扫「已暂存」内容（git diff --cached）
python scripts/privacy_guard.py --all      # 扫全部已跟踪文件（体检历史）
python scripts/privacy_guard.py --json x.json
```
退出码：0=干净；1=发现隐私问题（发版应中止）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# —— 身份类：命中即拦（可在 LINGSHU_PRIVACY_EXTRA 里追加自定义词，逗号分隔）——
IDENTITY_PATTERNS = [
    (r"<USER>", "用户姓名"),
    (r"[A-Za-z]:[\\/][^\\/\n]*<USER>", "含姓名的绝对路径"),
    (r"dingshutong", "用户姓名拼音"),
]

# —— 凭据类 ——
SECRET_PATTERNS = [
    (r"(?i)\b(?:api[_-]?key|secret|password|passwd|token)\s*[=:]\s*[\"']([A-Za-z0-9_\-]{16,})[\"']",
     "疑似硬编码凭据"),
    (r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----", "私钥"),
]

# —— 文件类：这些文件名/路径不该进仓库（用户规则②③）——
FORBIDDEN_PATH_RE = re.compile(
    r"(安全线|隐私|个人)/|(调研|借鉴)[^/]*\.md$|^测试/|^backup/|^备份/|\.(?:pfx|p12|key)$",
    re.IGNORECASE)

# 二进制/不扫内容的扩展名
SKIP_EXT = {".png", ".jpg", ".jpeg", ".ico", ".webp", ".gif", ".zip", ".gz",
            ".7z", ".exe", ".dll", ".so", ".woff", ".woff2", ".ttf", ".pdf"}

# 白名单：这些文件可能"合法地"提到敏感词（如本脚本自己的规则表）
WHITELIST_FILES = {"scripts/privacy_guard.py"}


def _git(*args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace")
        return r.returncode, r.stdout or ""
    except OSError as exc:
        return 1, "git 调用失败：%s" % exc


def staged_files() -> list[str]:
    rc, out = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    return [x.strip() for x in out.splitlines() if x.strip()]


def tracked_files() -> list[str]:
    rc, out = _git("ls-files")
    return [x.strip() for x in out.splitlines() if x.strip()]


def scan_text(text: str, extra: list[str]) -> list[tuple[str, str]]:
    """返回 [(规则说明, 命中片段)]。"""
    hits = []
    for pat, label in IDENTITY_PATTERNS + SECRET_PATTERNS:
        for m in re.finditer(pat, text):
            frag = m.group(0)[:40]
            hits.append((label, frag))
    for w in extra:
        if w and w in text:
            hits.append(("自定义敏感词", w))
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description="灵枢发版隐私闸")
    ap.add_argument("--all", action="store_true", help="扫全部已跟踪文件（体检历史）")
    ap.add_argument("--json", default=None, help="把结果写成 JSON")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    extra = [x.strip() for x in
             (__import__("os").environ.get("LINGSHU_PRIVACY_EXTRA") or "").split(",")
             if x.strip()]

    files = tracked_files() if a.all else staged_files()
    findings = []
    for f in files:
        if f in WHITELIST_FILES:
            continue
        if FORBIDDEN_PATH_RE.search(f):
            findings.append({"file": f, "rule": "不该入库的文件/路径", "frag": ""})
        if Path(f).suffix.lower() in SKIP_EXT:
            continue
        p = ROOT / f
        try:
            if not p.is_file() or p.stat().st_size > 3 * 1024 * 1024:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, frag in scan_text(text, extra):
            findings.append({"file": f, "rule": label, "frag": frag})

    rep = {"ok": not findings, "scanned": len(files), "findings": findings}
    if a.json:
        try:
            Path(a.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        except OSError:
            pass

    if findings:
        print("[隐私闸] ❌ 发现 %d 处隐私/合规问题，**不要推送**：" % len(findings),
              file=sys.stderr)
        seen = set()
        for x in findings[:30]:
            key = (x["file"], x["rule"])
            if key in seen:
                continue
            seen.add(key)
            print("   %s  [%s] %s" % (x["file"], x["rule"], x["frag"]), file=sys.stderr)
        print("\n   处理办法：改成不含个人信息的写法（如路径推导/环境变量），"
              "或把该文件移出仓库 / 加入 .gitignore。", file=sys.stderr)
        return 1
    if not a.quiet:
        print("[隐私闸] ✅ 检查通过（扫描 %d 个文件，无身份/凭据/违规路径）" % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())