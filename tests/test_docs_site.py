# -*- coding: utf-8 -*-
"""LS3-213（v6.29.3）：零依赖文档站生成器回归。

契约：
  · docs/*.md 全部能渲染成非空 HTML（渲染器不崩、不吞内容）；
  · 标题 id 锚点与搜索索引 anchor 逐一对上（跨页跳转的前提）；
  · 索引内嵌（file:// 下搜索可用）、无原生 Markdown 残留；
  · 生成幂等（同输入两次生成字节一致）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import docs_site  # noqa: E402


def test_all_docs_render_nonempty():
    docs = docs_site.load_docs(ROOT / "docs")
    assert len(docs) >= 5, f"docs 下应至少 5 篇，实际 {len(docs)}"
    for d in docs:
        html_out = docs_site.md_to_html(d["md"])
        assert html_out.strip(), f"{d['stem']} 渲染为空"
        assert "<h1" in html_out or "<h2" in html_out, f"{d['stem']} 没有任何标题"


def test_heading_anchors_match_index():
    docs = docs_site.load_docs(ROOT / "docs")
    for d in docs:
        html_out = docs_site.md_to_html(d["md"])
        ids = set(re.findall(r'<h[1-6] id="([^"]+)"', html_out))
        for e in docs_site.build_index(d):
            if e["a"]:
                assert e["a"] in ids, f"{d['stem']}: 索引锚点 {e['a']} 在 HTML 里找不到（跳转会落空）"


def test_no_raw_markdown_leak():
    docs = docs_site.load_docs(ROOT / "docs")
    for d in docs:
        html_out = docs_site.md_to_html(d["md"])
        assert "|---|" not in html_out, f"{d['stem']} 有表格分隔行残留"
        # 代码块内的 < 应被转义（不该出现裸 <div 之类）
        for m in re.finditer(r"<pre><code[^>]*>(.*?)</code></pre>", html_out, re.S):
            assert "<div" not in m.group(1).lower(), f"{d['stem']} 代码块里有未转义标签"


def test_generate_idempotent():
    docs = docs_site.load_docs(ROOT / "docs")
    for d in docs[:3]:
        a = docs_site.md_to_html(d["md"])
        b = docs_site.md_to_html(d["md"])
        assert a == b, f"{d['stem']} 渲染不幂等"
    i1 = json.dumps(docs_site.build_index(docs[0]), ensure_ascii=False)
    i2 = json.dumps(docs_site.build_index(docs[0]), ensure_ascii=False)
    assert i1 == i2


def test_cli_check_passes():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "docs_site.py"), "--check"],
                       capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    assert r.returncode == 0, (r.stdout[-400:] if r.stdout else "") + (r.stderr[-400:] if r.stderr else "")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
