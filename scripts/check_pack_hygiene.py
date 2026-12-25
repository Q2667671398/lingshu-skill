#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布前守卫：断言 npm 包里不含内部文档 / 隐私文件。

背景（v6.41.69）：package.json 的 `files` 白名单里 "docs/" 是全目录收录，
内部文档靠一串 `!docs/xxx.md` 逐条排除。新增内部文档时若忘了加排除，
它会静默随包上传（6.41.68 实测泄漏 docs/工作档位T1-T6说明.md）。
根 .npmignore 对 files 白名单内的目录不生效，写在那里没用。

现在 docs 已改为显式白名单，本守卫兜住"以后又改回整目录"或其它目录漏排除。
触发时机：prepublishOnly（npm pack / 本地 dry-run 不会触发，避免递归）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 绝不允许进包的内部文档 / 隐私路径
FORBIDDEN = [
    re.compile(r"(^|/)docs/(交接笔记|待办|改进建议|调研|借鉴|核查|施工图|笔记|工作档位)"),
    re.compile(r"(^|/)docs/_site/"),
    re.compile(r"(^|/)_scratch/"),
    re.compile(r"(^|/)tests/"),
    re.compile(r"(^|/)\.brain-memory/"),
    re.compile(r"(^|/)(downloads|verbatim)/"),
    re.compile(r"\.env$|panel-token\.txt$|^config\.json$"),
    re.compile(r"(^|/)_tmp"),
]

# 公开 docs 必须全部在包里（防止改白名单时误删用户文档）
REQUIRED_DOCS = {
    "docs/commands.md",
    "docs/mechanics.md",
    "docs/models.md",
    "docs/recovery.md",
    "docs/sdk.md",
    "docs/sidebar.md",
    "docs/使用指南.md",
}


def pack_files() -> list[str]:
    out = subprocess.run(
        ["npm", "pack", "--dry-run", "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=(sys.platform == "win32"),
    )
    text = out.stdout.replace("\ufeff", "")
    m = re.search(r"\[\s*\{", text)
    if not m:
        raise SystemExit(f"[guard] 无法解析 npm pack 输出：\n{text[:400]}\n{out.stderr[:400]}")
    data = json.loads(text[m.start():])
    return [f["path"] for f in data[0]["files"]]


def main() -> int:
    # Windows 控制台默认 GBK，中文/emoji 会抛 UnicodeEncodeError
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    files = pack_files()
    bad = [p for p in files if any(rx.search(p) for rx in FORBIDDEN)]
    docs = {p for p in files if p.startswith("docs/")}
    missing = sorted(REQUIRED_DOCS - docs)

    print(f"[guard] 包内文件 {len(files)} 个，docs {len(docs)} 个")
    if bad:
        print("\n[guard] ❌ 以下内部/隐私文件会随包上传：")
        for p in bad:
            print(f"   - {p}")
        print("   修法：在 package.json 的 files 里显式排除，或把目录改成逐文件白名单。")
    if missing:
        print("\n[guard] ❌ 以下公开文档不在包里：")
        for p in missing:
            print(f"   - {p}")
    if bad or missing:
        return 1
    print("[guard] ✅ 包内容干净")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
