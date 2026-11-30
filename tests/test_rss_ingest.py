# -*- coding: utf-8 -*-
"""RSS/Atom 摄入（§4 P2-1 窄口径版，本地不入库）。

契约：
  · 能解析 RSS 2.0 与 Atom；
  · 按 link（无则 title+published）哈希去重 → 重复摄入不重复写；
  · 坏 XML / 缺字段 / 空源只跳过不抛；
  · dry-run 不写盘、不写 seen。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import rss_ingest  # noqa: E402

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>A</title><link>https://e.com/a</link><description>desc a</description></item>
<item><title>B</title><link>https://e.com/b</link><description>desc b</description></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>C</title><link href="https://e.com/c"/><summary>sum c</summary>
<published>2026-11-29T10:00:00Z</published></entry>
</feed>"""


def test_parse_rss():
    items = rss_ingest.parse_feed(RSS)
    assert len(items) == 2, items
    assert items[0]["title"] == "A" and items[0]["link"] == "https://e.com/a", items
    assert "desc a" in items[0]["summary"], items


def test_parse_atom():
    items = rss_ingest.parse_feed(ATOM)
    assert len(items) == 1, items
    assert items[0]["title"] == "C", items
    assert items[0]["link"] == "https://e.com/c", items
    assert "sum c" in items[0]["summary"], items


def test_bad_xml_is_safe():
    assert rss_ingest.parse_feed(b"<not-xml") == []
    assert rss_ingest.parse_feed(b"") == []


def test_key_dedupes_and_falls_back():
    a = {"link": "https://e.com/a", "title": "A", "published": ""}
    assert rss_ingest._key(a) == rss_ingest._key(dict(a))
    b = {"link": "", "title": "B", "published": "2026-11-29"}
    c = {"link": "", "title": "B", "published": "2026-11-30"}
    assert rss_ingest._key(b) != rss_ingest._key(c)


def test_dry_run_reports_without_writing(tmp_path=None):
    import tempfile
    p = pathlib.Path(tempfile.mkdtemp(prefix="ls-rss-")) / "f.xml"
    p.write_bytes(RSS)
    st = rss_ingest.ingest(files=[str(p)], limit=5, dry_run=True)
    assert st["sources"] == 1 and st["parsed"] == 2 and st["ingested"] == 0, st


def test_missing_file_is_reported_not_raised():
    st = rss_ingest.ingest(files=["Z:\\no\\such\\feed.xml"], limit=5, dry_run=True)
    assert st["sources"] == 0 and st["errors"], st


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