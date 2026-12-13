#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""面板构建：把 panel_src/ 拼成 assets/panel.html（无依赖、字节级可复现）。

为什么不直接手改 271KB 单文件：4900 行里 4 段 script / 3 段 style，改一处要全文搜，
review 也没法看。拆成源码后：
    panel_src/index.html        外壳（样式/脚本位置留 <!--@@BLOCK:n@@--> 占位）
    panel_src/styles/*.css      样式块（按出现顺序）
    panel_src/js/*.js           脚本块（按出现顺序）
    panel_src/blocks.json       每个占位的标签属性 + 文件名（保证重建字节一致）

用法：
    python scripts/panel_build.py --split   # 一次性：把现有 assets/panel.html 拆成源码
    python scripts/panel_build.py           # 从源码重建
    python scripts/panel_build.py --check   # 只比对：源码重建结果 == 现成文件
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "panel_src"
OUT = ROOT / "assets" / "panel.html"

BLOCK_RE = re.compile(rb"(<(style|script)\b[^>]*>)(.*?)(</\2>)", re.S)

# v6.35.0：构建时间戳占位。时间戳每次构建都变，但它不影响"源码与产物是否同步"
# 这个判断——比对时两边都抹成占位，--check 才有意义。
_STAMP_PLACEHOLDER = b"__BUILD_STAMP__"


def _norm_stamp(b: bytes) -> bytes:
    """把 window.__LS_BUILD__ 的值抹成固定占位，供 --check 比对。"""
    return re.sub(rb'window\.__LS_BUILD__ = "[^"]*"',
                  b'window.__LS_BUILD__ = "__BUILD_STAMP__"', b)
NAMES = {
    "style": ["base.css", "views.css", "enhance.css"],
    # v6.33.4（面板建议 C1）：core.js 拆成"基础设施 / 视图渲染"两文件。
    # **顺序有意义**：core-base.js 必须先于 core.js——视图渲染函数直接引用
    # 基础设施里的 S/$/esc/api/toast，经典脚本靠加载顺序成立，没有 import。
    "script": ["app.js", "core-base.js", "core.js", "panels.js", "enhance.js"],
}


def split(out: Path = OUT, src: Path = SRC) -> int:
    raw = out.read_bytes()
    blocks = list(BLOCK_RE.finditer(raw))
    if not blocks:
        print("[panel] 没找到 <style>/<script> 块", file=sys.stderr)
        return 1
    src.mkdir(parents=True, exist_ok=True)
    (src / "styles").mkdir(exist_ok=True)
    (src / "js").mkdir(exist_ok=True)
    meta = []
    pos = 0
    shell = []
    counters = {"style": 0, "script": 0}
    for m in blocks:
        shell.append(raw[pos:m.start()])
        kind = m.group(2).decode()
        idx = counters[kind]
        counters[kind] += 1
        names = NAMES[kind]
        name = names[idx] if idx < len(names) else f"{kind}{idx}.{'css' if kind == 'style' else 'js'}"
        sub = "styles" if kind == "style" else "js"
        (src / sub / name).write_bytes(m.group(3))
        token = f"<!--@@BLOCK:{len(meta)}@@-->".encode()
        shell.append(token)
        meta.append({"kind": kind, "open": m.group(1).decode(), "file": f"{sub}/{name}"})
        pos = m.end()
    shell.append(raw[pos:])
    (src / "index.html").write_bytes(b"".join(shell))
    (src / "blocks.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[panel] 拆出 {len(meta)} 块 → panel_src/（{counters['style']} 样式 / {counters['script']} 脚本）")
    return 0


def _norm_bytes(data: bytes) -> bytes:
    """比较用规范形态：去 BOM + CRLF→LF。

    和 manifest / sync_engine / make_checksums 保持同一口径。否则在 Windows 上
    只要 git 按 core.autocrlf 把源码写成 CRLF、产物是 LF，`--check` 就会假红
    （实测踩过：git checkout 之后一次次报"不同步"，其实内容一模一样）。
    """
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.replace(b"\r\n", b"\n")


def build(src: Path = SRC, out: Path | None = OUT) -> bytes:
    """拼装产物；out=None 时只返回字节、不落盘（--check 用，检查不该改文件）。"""
    shell = (src / "index.html").read_bytes()
    meta = json.loads((src / "blocks.json").read_text(encoding="utf-8"))
    consumed = 0
    for i, blk in enumerate(meta):
        token = f"<!--@@BLOCK:{i}@@-->".encode()
        if token not in shell:
            raise ValueError(f"LS-123 缺失占位符：index.html 中未找到 {token.decode()} 无法嵌入块 {blk['file']}")
        body = (src / blk["file"]).read_bytes()
        close = b"</style>" if blk["kind"] == "style" else b"</script>"
        shell = shell.replace(token, blk["open"].encode() + body + close, 1)
        consumed += 1
    
    # LS-123（v5.62）：面板构建校验所有占位符和块均被消费！
    # 检查产物中是否仍残留未被替换的 <!--@@BLOCK:*@@--> 占位符
    leftover = re.findall(rb"<!--@@BLOCK:\d+@@-->", shell)
    if leftover:
        raise ValueError(f"LS-123 构建产物中残留未消费的占位符：{[x.decode() for x in leftover]}")
    if consumed != len(meta):
        raise ValueError(f"LS-123 块消费不全：定义了 {len(meta)} 个块，实际消费 {consumed} 个")

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        # LS2-122（v5.92）：轻量压缩——去除块间冗余空白/行首缩进（安全级：
        # 不做变量混淆以保留可调试性，收益约 5~8% 体积）。仅当环境变量
        # LINGSHU_PANEL_MINIFY=1 时启用（默认关，保持 --check 字节一致）。
        import os as _os
        if _os.environ.get("LINGSHU_PANEL_MINIFY") == "1":
            import re as _re
            shell = _re.sub(rb"^\s+", b"", shell, flags=_re.M)
            shell = _re.sub(rb"\n{2,}", b"\n", shell)
            print(f"[panel] minify 已启用：{len(shell)} 字节")
        # v6.34.7：把构建时间戳写进产物。
        # 为什么需要：手机端"页面是空的"最常见的原因是**旧缓存**——而旧页面和新页面
        # 长得一样，无从分辨。有了这行，侧栏底部会显示"构建 12-13 18:05"，
        # 用户一眼就能确认手机跑的是哪一版，省掉一整轮来回猜。
        import time as _time
        _stamp = _time.strftime("%m-%d %H:%M")
        shell = shell.replace(
            b"</head>",
            ('<script>window.__LS_BUILD__ = "%s";</script>\n</head>' % _stamp).encode(), 1)
        out.write_bytes(shell)
    else:
        # v6.35.0：`--check`（out=None）也插入时间戳，但用**固定占位**。
        # 比对前两边都会把时间戳抹成同一个占位（_norm_stamp），
        # 否则"有真实时间戳的现成文件 vs 占位的重建结果"永远不相等。
        STAMP_TAG = (b'<script>window.__LS_BUILD__ = "'
                     + _STAMP_PLACEHOLDER + b'";</script>' + b"\n" + b"</head>")
        shell = shell.replace(b"</head>", STAMP_TAG, 1)
    return shell


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if "--split" in argv:
        return split()
    if "--check" in argv:
        old = OUT.read_bytes() if OUT.exists() else b""
        new = build(out=None)          # 只读：检查不能顺手把产物重写掉
        if _norm_stamp(_norm_bytes(old)) != _norm_stamp(_norm_bytes(new)):
            print("[panel] 不同步：assets/panel.html != panel_src 重建结果"
                  "（改了源码就跑 python scripts/panel_build.py）", file=sys.stderr)
            return 1
        print(f"[panel] OK：{len(new)} 字节，源码与产物一致")
        return 0
    data = build()
    print(f"[panel] 已生成 assets/panel.html：{len(data)} 字节")
    return 0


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
