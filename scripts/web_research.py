#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联网调研工具（零依赖，stdlib）。

为什么需要它：`web_search` 工具走模型 provider 的搜索端点，2026-11-30 实测 **HTTP 402 余额不足**；
但**普通 HTTP 是通的**（实测 api.github.com 200、www.bing.com 200）。所以给灵枢自带一条
"能联网就联网"的调研路径：

    brain.py web search "关键词"        # Bing HTML 结果（标题 + 链接）
    brain.py web fetch <url>           # 抓正文纯文本（去标签/脚本，限长）

调研阶梯（按顺序用，失败才降级）：
    1. `web` 工具 / `report-page` 技能（如果可用）
    2. 本工具：search + fetch（Bing HTML + urllib）
    3. `skill` 里的 webapp-testing（Playwright，能跑真浏览器）
    4. 本地取证：安装包（asar）/ 源码 / 文档

设计约束：零依赖；超时短（默认 12s）；UA 伪装；任何异常都返回结构化错误而不是抛栈。
"""
from __future__ import annotations

import html as _html
import json
import re
import urllib.parse
import urllib.request

import core

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
MAX_HTML = 4 << 20     # 4MB 上限，防超大页面拖死


def _get(url: str, timeout: float = 12.0) -> tuple:
    """返回 (status, text, truncated)。失败返回 (0, 错误信息, False)。

    LS-048（v5.66）：显式标记网页响应截断！
    r.read(MAX_HTML) 读取到上限时可能**恰好在 HTML/JSON 中间断开**，
    把不完整的正文当成功返回。现在通过多读一字节检测是否截断。
    LS2-115（v5.87）：SSRF 防护——拒绝抓取回环/私有/内网地址。
    """
    # LS2-115: SSRF 校验先行
    try:
        _pu = urllib.parse.urlparse(url)
        _host = (_pu.hostname or "").strip().lower()
        _blocked = ("localhost", "127.0.0.1", "0.0.0.0", "::1")
        if not _host or _host in _blocked or _host.endswith((".local", ".internal", ".lan")):
            raise ValueError(f"SSRF 防护：拒绝抓取内网/回环地址 {_host or '(空)'}")
        import ipaddress as _ipa
        try:
            _ip = _ipa.ip_address(_host)
            if _ip.is_private or _ip.is_loopback or _ip.is_link_local or _ip.is_reserved:
                raise ValueError(f"SSRF 防护：拒绝抓取私有/保留 IP {_ip}")
        except ValueError as _ve:
            if "SSRF" in str(_ve):
                raise
            # 域名（非 IP）：放行，DNS rebinding 靠 timeout 兜底
    except ValueError as _ssrf_err:
        return 0, f"SSRFBlocked: {_ssrf_err}", False
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_HTML)
            # LS-048: 多读一字节检测截断——如果还有数据说明被截断了
            truncated = bool(r.read(1))
            charset = r.headers.get_content_charset() or "utf-8"
            try:
                text = raw.decode(charset, "replace")
            except LookupError:
                text = raw.decode("utf-8", "replace")
            return r.status, text, truncated
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}", False


def search(query: str, n: int = 8, timeout: float = 12.0) -> dict:
    """Bing HTML 搜索，返回 {ok, query, results:[{title,url}], truncated}。"""
    q = urllib.parse.quote_plus(query)
    status, body, truncated = _get(f"https://www.bing.com/search?q={q}&setlang=zh-CN", timeout)
    if status != 200:
        return {"ok": False, "query": query, "error": body, "results": []}
    out, seen = [], set()
    for m in re.finditer(r"<h2[^>]*>\s*<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>\s*</h2>", body, re.S):
        url = _html.unescape(m.group(1))
        title = _html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        if not title or url.startswith("javascript") or url in seen:
            continue
        # Bing 会把真实链接包在 /ck/a?u=a1... 里，能解就解
        if "bing.com/ck/a" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            u = (qs.get("u") or [""])[0]
            if u.startswith("a1"):
                u = u[2:]
                try:
                    import base64
                    pad = "=" * (-len(u) % 4)
                    url = base64.urlsafe_b64decode(u + pad).decode("utf-8", "replace")
                except Exception as _e:
                    core.log_event("web_research", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
                    pass
        seen.add(url)
        out.append({"title": title, "url": url})
        if len(out) >= max(1, int(n)):
            break
    return {"ok": bool(out), "query": query, "results": out, "truncated": truncated}


def fetch(url: str, max_chars: int = 20000, timeout: float = 15.0) -> dict:
    """抓页面并抽正文纯文本。返回 truncated=True 表示响应被截断。
    LS2-106（v5.91）：抽取正文前保护 <pre>/<code> 块——占位替换再还原，
    防止 HTML 清洗把代码缩进压扁（代码语义靠换行与缩进保持）。"""
    status, body, truncated = _get(url, timeout)
    if status != 200:
        return {"ok": False, "url": url, "error": body, "text": ""}
    # LS2-106: 先摘出代码块占位
    _code_slots: list[str] = []

    def _stash(m):
        _code_slots.append(m.group(0))
        # v6.41.71：原来写的是 `_len_hint if False else len(_code_slots)-1`，
        # `_len_hint` 根本没定义（死分支，静态检查会报未定义名）。直接化简。
        return f"\x00CODE{len(_code_slots) - 1}\x00"

    body = re.sub(r"<pre[\s\S]*?</pre>|<code[\s\S]*?</code>", _stash, body, flags=re.I)
    t = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<!--[\s\S]*?-->", " ", body, flags=re.I)
    t = re.sub(r"<br\s*/?>|</p>|</div>|</h[1-6]>|</li>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = _html.unescape(t)
    t = re.sub(r"[ \t\u00a0]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n\n", t).strip()
    # 还原代码块（去标签保留内容与换行）
    for i, slot in enumerate(_code_slots):
        _code = re.sub(r"<[^>]+>", "", slot)
        _code = _html.unescape(_code).strip()
        t = t.replace(f"\x00CODE{i}\x00", f"\n\n```\n{_code}\n```\n")
    return {"ok": True, "url": url, "chars": len(t), "text": t[:max_chars], "truncated": truncated}


def render_search(d: dict) -> list:
    if not d.get("ok"):
        return [f"搜索失败：{d.get('error')}", "（可依次降级：web fetch 直连 → playwright 技能 → 本地取证）"]
    lines = [f"搜索「{d['query']}」→ {len(d['results'])} 条："]
    for i, r in enumerate(d["results"], 1):
        lines.append(f"  {i}. {r['title']}")
        lines.append(f"     {r['url']}")
    return lines


def answer(query: str, n: int = 3, max_chars: int = 600,
           timeout: float = 12.0) -> dict:
    """2026-12-31（用户要求「内置联网查询」）：搜 → 抓正文 → 抽摘要，给带来源的答案素材。

    纯 stdlib、零依赖、不走任何云 API。返回 {"ok", "query", "sources":[
    {"title","url","excerpt"}], "note"}；不编造——每条 excerpt 都是抓到的原文片段，
    调用方据此写「检索到的事实」再自己下结论并标来源。
    """
    s = search(query, n=max(n * 2, 6), timeout=timeout)
    if not s.get("ok"):
        return {"ok": False, "query": query, "error": s.get("error"),
                "sources": [], "note": "公开检索未找到可靠来源（不编造）"}
    out = []
    for r in (s.get("results") or []):
        if len(out) >= n:
            break
        url = r.get("url") or ""
        title = r.get("title") or url
        if not url.startswith("http"):
            continue
        f = fetch(url, max_chars=max(2000, max_chars * 4), timeout=timeout)
        if not f.get("ok"):
            continue
        text = " ".join(str(f.get("text") or "").split())
        if len(text) < 40:
            continue
        # 从正文里挑和查询词沾边的句段，没有就取开头
        terms = [w for w in str(query).split() if len(w) >= 2]
        sents = [x.strip() for x in text.replace("。", "。\n").split("\n") if x.strip()]
        hit = [x for x in sents if any(t in x for t in terms)]
        excerpt = " ".join(hit[:2]) if hit else text[:max_chars]
        out.append({"title": title[:120], "url": url,
                    "excerpt": excerpt[:max_chars]})
    return {"ok": bool(out), "query": query, "sources": out,
            "note": ("以下为检索到的原文片段（每条带来源），结论请另行给出并标注来源；"
                     "若检索结果彼此冲突，注明冲突并取最新/权威") if out
                    else "公开检索未找到可靠来源（不编造）"}


def run(args) -> int:
    action = getattr(args, "web_action", None) or "search"
    if action == "answer":
        d = answer(args.query, n=int(getattr(args, "limit", 3) or 3))
        if getattr(args, "json", False):
            print(json.dumps(d, ensure_ascii=False, indent=2))
        else:
            if not d.get("ok"):
                print(f"未找到可靠来源：{d.get('error') or d.get('note')}")
            else:
                print(f"检索「{d['query']}」→ {len(d['sources'])} 个来源：\n")
                for i, s in enumerate(d["sources"], 1):
                    print(f"[{i}] {s['title']}\n    {s['url']}\n    {s['excerpt'][:300]}\n")
                print(d.get("note", ""))
        return 0 if d.get("ok") else 1
    if action == "fetch":
        d = fetch(args.url, max_chars=int(getattr(args, "max_chars", 20000) or 20000))
        if getattr(args, "json", False):
            print(json.dumps(d, ensure_ascii=False, indent=2))
        elif d["ok"]:
            print(d["text"])
        else:
            print(f"抓取失败：{d.get('error')}", file=__import__("sys").stderr)
        return 0 if d["ok"] else 1
    d = search(args.query, n=int(getattr(args, "limit", 8) or 8))
    if getattr(args, "json", False):
        print(json.dumps(d, ensure_ascii=False, indent=2))
    else:
        for line in render_search(d):
            print(line)
    return 0 if d.get("ok") else 1
