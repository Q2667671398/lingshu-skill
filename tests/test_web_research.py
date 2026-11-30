# -*- coding: utf-8 -*-
"""联网调研工具（本地不入库）。

契约（全部离线，靠打桩 _get）：
  · search 能从 Bing HTML 里抽出标题+链接，并解 /ck/a 包装；
  · fetch 去掉 script/style/标签，压缩空白；
  · 网络失败返回结构化错误（ok=False + error），不抛。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import web_research as wr  # noqa: E402

BING = """<html><body>
<h2><a href="https://example.com/a">标题 A</a></h2>
<h2><a href="https://example.com/b">标题 B</a></h2>
<h2><a href="javascript:void(0)">跳过</a></h2>
</body></html>"""

PAGE = """<html><head><style>.x{color:red}</style><script>var a=1</script></head>
<body><h1>标题</h1><p>第一段  内容</p><div>第二段</div></body></html>"""


def test_search_parses_titles_and_links():
    wr._get = lambda url, timeout=12.0: (200, BING)  # type: ignore[assignment]
    d = wr.search("x", n=5)
    assert d["ok"] is True, d
    assert [r["title"] for r in d["results"]] == ["标题 A", "标题 B"], d
    assert d["results"][0]["url"] == "https://example.com/a", d


def test_search_reports_network_error():
    wr._get = lambda url, timeout=12.0: (0, "URLError: timed out")  # type: ignore[assignment]
    d = wr.search("x")
    assert d["ok"] is False and "timed out" in d["error"], d


def test_fetch_strips_markup():
    wr._get = lambda url, timeout=15.0: (200, PAGE)  # type: ignore[assignment]
    d = wr.fetch("https://example.com")
    assert d["ok"] is True, d
    assert "var a=1" not in d["text"] and "color:red" not in d["text"], d["text"]
    assert "第一段 内容" in d["text"] and "第二段" in d["text"], d["text"]


def test_fetch_truncates():
    big = "<html><body>" + ("字" * 500) + "</body></html>"
    wr._get = lambda url, timeout=15.0: (200, big)  # type: ignore[assignment]
    d = wr.fetch("https://example.com", max_chars=50)
    assert len(d["text"]) <= 50, len(d["text"])


def test_fetch_failure_is_structured():
    wr._get = lambda url, timeout=15.0: (0, "NameError: x")  # type: ignore[assignment]
    d = wr.fetch("https://nope.invalid")
    assert d["ok"] is False and d["text"] == "" and d["error"], d


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _f = getattr(_s, "reconfigure", None)
        if callable(_f):
            try:
                _f(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    bad = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            bad += 1
            print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - bad}/{len(fns)} passed")
    sys.exit(1 if bad else 0)