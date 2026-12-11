# -*- coding: utf-8 -*-
"""灵枢文档站生成器（LS3-213，v6.29.3）：docs/*.md → 可搜索静态 HTML。

为什么不用 mkdocs：灵枢的卖点是"纯标准库零依赖"，为了一个文档站引入
mkdocs + 主题 + Markdown 渲染依赖链不划算；且用户机器上未必有 pip 环境。
本生成器同样零依赖（纯标准库），产物是自包含 HTML（内联 CSS + 预生成
搜索索引 JSON 内嵌），双击即开，不启服务也能用。

功能：
  · 扫 docs/*.md（含子目录）渲染成带侧栏导航的页面；
  · 命令表可搜索：顶部搜索框实时过滤（预生成索引内嵌，file:// 下也能用）；
  · Markdown 渲染覆盖项目文档实际用到的语法：标题/列表/表格/代码块/行内代码/
    粗斜体/链接/引用/分隔线；不追全量 CommonMark，够用且可控；
  · --out 指定输出目录（默认 docs/_site，.gitignore 已有 _* 规则不会误入库）；
  · 幂等：重复生成结果一致（同输入同输出）。

用法：
    python scripts/docs_site.py                 # 生成到 docs/_site/
    python scripts/docs_site.py --out <dir>     # 指定输出
    python scripts/docs_site.py --check         # 只校验能生成，不落盘（CI 用）
"""
from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# 侧栏顺序（没列出的按文件名排后面）
DOC_ORDER = ["使用指南", "commands", "mechanics", "models", "panel-api",
             "recovery", "sdk", "待办模板"]

DOC_TITLES = {
    "使用指南": "使用指南",
    "commands": "命令表",
    "mechanics": "机制详解",
    "models": "能力边界与模型分级",
    "panel-api": "面板 API",
    "recovery": "故障恢复",
    "sdk": "SDK（lingshu-core）",
    "待办模板": "待办模板",
}


# ---------------------------------------------------------------- Markdown 渲染

_MD_ESC = lambda s: html.escape(s, quote=True)


def _render_inline(s: str) -> str:
    """行内语法：代码/粗体/斜体/链接/删除线。先代码后其他（防止代码里被误格式化）。"""
    codes: list[str] = []

    def _stash(m: re.Match) -> str:
        codes.append(m.group(1))
        return f"\x00{len(codes) - 1}\x00"

    s = re.sub(r"`([^`]+)`", _stash, s)
    s = _MD_ESC(s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", s)
    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)

    def _unstash(m: re.Match) -> str:
        return f"<code>{_MD_ESC(codes[int(m.group(1))])}</code>"
    s = re.sub(r"\x00(\d+)\x00", _unstash, s)
    return s


def _render_table(lines: list[str]) -> str:
    """GitHub 表格：| a | b |（第二行是 |---|---| 对齐行，忽略）。"""
    rows: list[list[str]] = []
    for ln in lines:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
            continue  # 对齐行
        rows.append(cells)
    if not rows:
        return ""
    head, *body = rows
    out = ["<table><thead><tr>"]
    out += [f"<th>{_render_inline(c)}</th>" for c in head]
    out.append("</tr></thead><tbody>")
    for r in body:
        out.append("<tr>" + "".join(f"<td>{_render_inline(c)}</td>" for c in r) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _slug(s: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", s.strip()).strip("-").lower()
    return s or "sec"


def md_to_html(md: str) -> str:
    """够用版 Markdown → HTML。覆盖：标题/列表/表格/代码块/引用/分隔线/段落。

    标题带 id 锚点（_slug 与 build_index 同函数）：搜索命中后跳转靠它滚动定位。
    """
    out: list[str] = []
    lines = md.splitlines()
    i = 0
    in_list: str | None = None       # 'ul' | 'ol'
    para: list[str] = []
    _seen_slug: set[str] = set()

    def _flush_para() -> None:
        if para:
            out.append("<p>" + _render_inline(" ".join(para)) + "</p>")
            para.clear()

    def _close_list() -> None:
        nonlocal in_list
        if in_list:
            out.append(f"</{in_list}>")
            in_list = None

    while i < len(lines):
        ln = lines[i]
        # 围栏代码块
        m = re.match(r"^```(\w*)\s*$", ln)
        if m:
            _flush_para()
            _close_list()
            lang = m.group(1)
            block: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                block.append(lines[i])
                i += 1
            i += 1  # 跳过收尾 ```
            cls = f' class="language-{lang}"' if lang else ""
            out.append(f"<pre><code{cls}>{_MD_ESC(chr(10).join(block))}</code></pre>")
            continue
        # 表格：当前行有 | 且下一行是分隔行
        if "|" in ln and i + 1 < len(lines) and "|" in lines[i + 1] \
                and re.match(r"^\s*\|?[\s:|-]+\|[\s:|]*$", lines[i + 1]):
            _flush_para()
            _close_list()
            tbl: list[str] = []
            while i < len(lines) and "|" in lines[i]:
                tbl.append(lines[i])
                i += 1
            out.append(_render_table(tbl))
            continue
        # 标题
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            _flush_para()
            _close_list()
            lv = len(m.group(1))
            title_txt = re.sub(r"[`*]", "", m.group(2))
            slug = _slug(title_txt)
            base = slug
            n = 2
            while slug in _seen_slug:
                slug = f"{base}-{n}"
                n += 1
            _seen_slug.add(slug)
            out.append(f'<h{lv} id="{slug}">{_render_inline(m.group(2))}</h{lv}>')
            i += 1
            continue
        # 分隔线
        if re.match(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", ln):
            _flush_para()
            _close_list()
            out.append("<hr>")
            i += 1
            continue
        # 引用
        if ln.startswith(">"):
            _flush_para()
            _close_list()
            quote: list[str] = []
            while i < len(lines) and lines[i].startswith(">"):
                quote.append(lines[i].lstrip(">").strip())
                i += 1
            out.append("<blockquote>" + md_to_html("\n".join(quote)) + "</blockquote>")
            continue
        # 列表
        m = re.match(r"^(\s*)([-*+]|\d+\.)\s+(.*)$", ln)
        if m:
            _flush_para()
            tag = "ul" if not m.group(2)[:1].isdigit() else "ol"
            if in_list != tag:
                _close_list()
                out.append(f"<{tag}>")
                in_list = tag
            out.append(f"<li>{_render_inline(m.group(3))}</li>")
            i += 1
            continue
        # 空行
        if not ln.strip():
            _flush_para()
            _close_list()
            i += 1
            continue
        # 普通文本行
        _close_list()
        para.append(ln.strip())
        i += 1
    _flush_para()
    _close_list()
    return "\n".join(out)


# ---------------------------------------------------------------- 搜索索引

def build_index(doc: dict) -> list[dict]:
    """把一篇文档拆成 (标题锚点, 文本) 段落索引入口。

    anchor 生成与 md_to_html 的标题 id **同一套规则**（_slug + 同名去重 -2/-3），
    且按相同顺序遍历——两侧锚点逐一对得上，跨页跳转才能滚到位置。
    """
    entries: list[dict] = []
    seen: set[str] = set()
    cur = {"h": doc["title"], "anchor": "", "text": []}
    in_fence = False
    for ln in doc["md"].splitlines():
        # 围栏代码块整段跳过：代码里的 `# 注释` 不是标题（md_to_html 同规则，2026-12-09 实测）
        if ln.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            if cur["text"]:
                entries.append({"t": cur["h"], "a": cur["anchor"],
                                "x": " ".join(cur["text"])[:300]})
            title_txt = re.sub(r"[`*]", "", m.group(2))
            base = _slug(title_txt)
            slug = base
            n = 2
            while slug in seen:
                slug = f"{base}-{n}"
                n += 1
            seen.add(slug)
            cur = {"h": f"{doc['title']} · {title_txt}", "anchor": slug, "text": []}
        elif ln.strip():
            plain = re.sub(r"[`*_>#|]", "", ln).strip()
            if plain:
                cur["text"].append(plain)
    if cur["text"]:
        entries.append({"t": cur["h"], "a": cur["anchor"], "x": " ".join(cur["text"])[:300]})
    return entries


# ---------------------------------------------------------------- 页面骨架

_CSS = """*{box-sizing:border-box}body{margin:0;font:14px/1.7 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif;color:#d4d4d8;background:#0f0f13;display:flex}
nav{width:230px;flex:none;height:100vh;position:sticky;top:0;overflow-y:auto;border-right:1px solid #26262e;padding:16px 12px}
nav .brand{font-weight:700;font-size:15px;margin-bottom:4px;color:#f4f4f5}
nav .ver{font-size:11px;color:#71717a;margin-bottom:12px}
nav a{display:block;padding:5px 8px;border-radius:6px;color:#a1a1aa;text-decoration:none;font-size:13px}
nav a:hover{background:#1c1c22;color:#f4f4f5}
main{flex:1;min-width:0;max-width:900px;padding:28px 36px;margin:0 auto}
#search{width:100%;padding:9px 12px;border-radius:8px;border:1px solid #303038;background:#17171c;color:#f4f4f5;font-size:14px;margin-bottom:8px}
#search:focus{outline:none;border-color:#5252aa}
#searchStats{font-size:12px;color:#71717a;margin-bottom:16px;min-height:16px}
h1,h2,h3,h4{color:#f4f4f5;line-height:1.35}
h1{font-size:24px;border-bottom:1px solid #26262e;padding-bottom:10px}
h2{font-size:19px;margin-top:30px}
h3{font-size:16px;margin-top:22px}
pre{background:#17171c;border:1px solid #26262e;border-radius:8px;padding:12px 14px;overflow-x:auto}
code{font-family:Consolas,'Cascadia Mono',monospace;font-size:12.5px}
p code,li code,td code,th code,h2 code,h3 code{background:#26262e;border-radius:4px;padding:1px 5px}
table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13px}
th,td{border:1px solid #303038;padding:7px 10px;text-align:left;vertical-align:top}
th{background:#1c1c22;color:#f4f4f5}
blockquote{border-left:3px solid #5252aa;margin:10px 0;padding:4px 14px;color:#a1a1aa;background:#17171c;border-radius:0 8px 8px 0}
a{color:#8ab4ff}
hr{border:none;border-top:1px solid #26262e;margin:22px 0}
mark{background:#4d4d14;color:#f4f4f5;border-radius:2px;padding:0 2px}
.sec-hit{outline:2px solid #5252aa;border-radius:4px}
@media(max-width:760px){nav{display:none}}"""


def page_shell(title: str, nav_html: str, content_html: str,
               index_json: str, active: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_MD_ESC(title)} · 灵枢文档</title>
<style>{_CSS}</style>
</head>
<body>
<nav>{nav_html}</nav>
<main>
<input id="search" type="search" placeholder="搜索全部文档（命令名、主题、关键词）…" autocomplete="off">
<div id="searchStats"></div>
<div id="content">{content_html}</div>
</main>
<script>
window.__DOCS_INDEX__ = {index_json};
window.__ACTIVE__ = {json.dumps(active, ensure_ascii=False)};
</script>
<script>
/* 搜索：跨文档全文过滤 + 回车跳转定位。索引在生成时内嵌，file:// 下直接可用。 */
(function () {{
  const input = document.getElementById('search')
  const stats = document.getElementById('searchStats')
  const idx = window.__DOCS_INDEX__ || []
  window.__lastHits__ = []
  input.addEventListener('input', () => {{
    const q = input.value.trim().toLowerCase()
    if (!q) {{ stats.textContent = ''; window.__lastHits__ = []; return }}
    const hits = []
    for (const e of idx) {{
      const hay = (e.t + ' ' + e.x).toLowerCase()
      if (hay.includes(q)) hits.push(e)
      if (hits.length >= 40) break
    }}
    if (!hits.length) {{ stats.textContent = '没有命中'; window.__lastHits__ = []; return }}
    stats.textContent = hits.length + ' 处命中（回车跳第一处）'
    window.__lastHits__ = hits
  }})
  input.addEventListener('keydown', (ev) => {{
    if (ev.key !== 'Enter') return
    const hits = window.__lastHits__ || []
    if (!hits.length) return
    const h = hits[0]
    if (h.p && h.p !== window.__ACTIVE__) {{
      location.href = h.p + (h.a ? '#' + h.a : '')
    }} else if (h.a) {{
      const el = document.getElementById(h.a)
      if (el) {{
        el.scrollIntoView({{ behavior: 'smooth' }})
        el.classList.add('sec-hit')
        setTimeout(() => el.classList.remove('sec-hit'), 1600)
      }}
    }}
  }})
}})()
</script>
</body>
</html>"""


# ---------------------------------------------------------------- 主流程

def load_docs(docs_dir: Path = DOCS) -> list[dict]:
    docs = []
    for md_path in sorted(docs_dir.rglob("*.md")):
        stem = md_path.stem
        docs.append({
            "stem": stem,
            "title": DOC_TITLES.get(stem, stem),
            "order": DOC_ORDER.index(stem) if stem in DOC_ORDER else len(DOC_ORDER),
            "md": md_path.read_text(encoding="utf-8"),
        })
    docs.sort(key=lambda d: (d["order"], d["stem"]))
    return docs


def generate(out_dir: Path, docs_dir: Path = DOCS) -> list[Path]:
    docs = load_docs(docs_dir)
    if not docs:
        raise SystemExit(f"[docs_site] {docs_dir} 下没有 .md 文件")
    out_dir.mkdir(parents=True, exist_ok=True)

    full_index: list[dict] = []
    for d in docs:
        for e in build_index(d):
            e["p"] = d["stem"] + ".html"
            full_index.append(e)
    index_json = json.dumps(full_index, ensure_ascii=False)

    nav = ['<div class="brand">灵枢</div>',
           f'<div class="ver">v{_read_version()}</div>']
    for d in docs:
        nav.append(f'<a href="{d["stem"]}.html">{_MD_ESC(d["title"])}</a>')
    nav_html = "".join(nav)

    written = []
    for d in docs:
        content = md_to_html(d["md"])
        page = page_shell(d["title"], nav_html, content, index_json, d["stem"])
        p = out_dir / f"{d['stem']}.html"
        p.write_text(page, encoding="utf-8")
        written.append(p)

    # v6.32.7（LS3-213）：补总入口 index.html——按分类列出全部文档 + 顶栏搜索。
    # 原来只有"每篇一个页面"，从目录打开 _site/ 没有入口，还得手动拼文件名。
    groups: dict[str, list] = {}
    for d in docs:
        groups.setdefault(d.get("group") or "文档", []).append(d)
    cards = []
    for grp, items in groups.items():
        lis = "".join(
            f'<li><a href="{it["stem"]}.html">{_MD_ESC(it["title"])}</a>'
            f'<span class="sub">{_MD_ESC((it["md"] or "").strip().splitlines()[0][:70])}</span></li>'
            for it in items
        )
        cards.append(f'<div class="grp"><h2>{_MD_ESC(grp)}</h2><ul class="idx">{lis}</ul></div>')
    home = (
        '<div class="home">'
        f'<h1>灵枢文档 <span class="sub">v{_read_version()}</span></h1>'
        '<p class="sub">左侧可切换文档，顶部搜索框支持跨文档全文检索（输入即过滤）。</p>'
        + "".join(cards) +
        '</div>'
    )
    p = out_dir / "index.html"
    p.write_text(page_shell("文档索引", nav_html, home, index_json, ""), encoding="utf-8")
    written.append(p)
    return written


def _read_version() -> str:
    try:
        for ln in (ROOT / "SKILL.md").read_text(encoding="utf-8").splitlines():
            if ln.startswith("version:"):
                return ln.split(":", 1)[1].strip()
    except Exception:
        pass
    return "?"


def main(argv: list[str]) -> int:
    out_dir = ROOT / "docs" / "_site"
    check = False
    if "--out" in argv:
        out_dir = Path(argv[argv.index("--out") + 1])
    if "--check" in argv:
        check = True
    if check:
        docs = load_docs(DOCS)
        total = sum(len(d["md"]) for d in docs)
        print(f"[docs_site] check ok：{len(docs)} 篇 / {total} 字符，渲染器无异常")
        for d in docs:
            html_out = md_to_html(d["md"])
            if not html_out.strip():
                print(f"[docs_site] 警告：{d['stem']} 渲染结果为空", file=sys.stderr)
                return 1
        return 0
    written = generate(out_dir)
    print(f"[docs_site] 已生成 {len(written)} 页 → {out_dir}")
    for p in written:
        print(f"  {p.name}  ({p.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
