# -*- coding: utf-8 -*-
"""影子记忆 #49 与成长时间线 #46（本地不入库）。

契约：
  · 影子向量只取 traits/drives，做余弦比较；无共同维度时不误报"断裂"；
  · 相似度低才报风险，高不报；
  · 时间线按时间倒序、按 days 过滤、limit 生效，空数据不炸。
"""
from __future__ import annotations

import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  合并命名空间
import shadow_memory as sh  # noqa: E402
import timeline as tl  # noqa: E402


def test_vector_flattens_sections():
    v = sh._vector({"traits": {"好奇": 80, "温和": 60}, "drives": {"求知": 70},
                    "identity": {"名字": "灵枢"}})
    assert v["traits.好奇"] == 80.0 and v["drives.求知"] == 70.0, v
    assert all(not k.startswith("identity") for k in v), v


def test_cosine_similar_and_different():
    a = {"traits.x": 80.0, "traits.y": 60.0}
    b = {"traits.x": 78.0, "traits.y": 62.0}
    c = {"traits.x": 5.0, "traits.y": 95.0}
    assert sh._similarity(a, b) > 0.95, sh._similarity(a, b)
    assert sh._similarity(a, c) < 0.5, sh._similarity(a, c)


def test_cosine_no_common_dims_is_not_alarm():
    assert sh._similarity({"traits.x": 1.0}, {"drives.y": 1.0}) == 1.0


def test_audit_flags_low_similarity():
    cur = {"traits.x": 80.0, "traits.y": 60.0}
    brain.load_persona = lambda: {"traits": {"x": 80, "y": 60}}  # type: ignore
    brain.load_all = lambda: [  # type: ignore
        {"id": "m1", "created": 1, "text": "老结论", "shadow": {"traits": {"x": 5, "y": 95}}},
        {"id": "m2", "created": 2, "text": "新结论", "shadow": {"traits": {"x": 80, "y": 60}}},
        {"id": "m3", "created": 3, "text": "没影子"},
    ]
    r = sh.audit(threshold=0.55)
    assert r["scanned"] == 2, r
    assert [x["id"] for x in r["risks"]] == ["m1"], r


def test_timeline_orders_filters_and_limits():
    now = int(time.time())
    tl._dream_events = lambda: [{"ts": now - 10, "kind": "梦", "title": "新梦", "ref": ""},
                                {"ts": now - 40 * 86400, "kind": "梦", "title": "旧梦", "ref": ""}]
    tl._snapshot_events = lambda: [{"ts": now - 20, "kind": "人格快照", "title": "调了好奇", "ref": ""}]
    tl._lesson_events = lambda: []
    tl._gap_events = lambda: [{"ts": now - 5, "kind": "缺口", "title": "卡在某处", "ref": ""}]
    rows = tl.build(days=7, limit=2)
    assert len(rows) == 2, rows
    assert rows[0]["title"] == "卡在某处" and rows[1]["title"] == "新梦", rows
    assert all(r["title"] != "旧梦" for r in rows), rows


def test_timeline_render_empty():
    out = "\n".join(tl.render([], 30))
    assert "没有可回溯" in out, out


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