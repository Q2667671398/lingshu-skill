# -*- coding: utf-8 -*-
"""面板联动静态检查（本地不入库）。

把"面板是否能正常点"固化成可回归的断言——这套检查取代了原来的手工点点点：
  ① 16 个页签 ↔ 16 个 view 容器必须一一对应（缺一个就是"点了空白页"）
  ② JS 里 $(id) / getElementById(id) 引用的元素必须存在（否则取到 null，一点就报错）
  ③ JS 里 api("/api/x") 调的接口必须真的注册过（否则 404，页面一块空白）
  ④ 全局状态 S.xxx 读取必须有赋值（拼写错 → 永远 undefined）
  ⑤ 产出的 panel.html 必须与源码一致（改源码忘了重建）
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "panel_src"
PY = sys.executable


def _load():
    html = (SRC / "index.html").read_text(encoding="utf-8")
    files = sorted((SRC / "js").glob("*.js"))
    js = "\n".join(f.read_text(encoding="utf-8") for f in files)
    server = (ROOT / "scripts" / "panel_server.py").read_text(encoding="utf-8")
    return html, js, server


def test_tabs_match_views():
    html, _, _ = _load()
    tabs = re.findall(r'data-tab="([\w-]+)"', html)
    views = set(re.findall(r'id="view-([\w-]+)"', html))
    assert tabs, "没找到任何页签"
    missing = [t for t in tabs if t not in views]
    assert not missing, f"这些页签没有对应的 view 容器（点了会空白）：{missing}"
    extra = sorted(v for v in views if v not in tabs)
    assert not extra, f"这些 view 容器没有对应页签（永远进不去）：{extra}"


def test_all_referenced_ids_exist():
    html, js, _ = _load()
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    # JS 运行时创建的 id（含 .id = "x" 与模板串里的 id="x"）
    dyn = set(re.findall(r'\.id\s*=\s*["\'`]([A-Za-z0-9_\-]+)', js))
    dyn |= set(re.findall(r"""id=\\?["']([A-Za-z0-9_\-]+)""", js))

    refs = set(re.findall(r'\$\("([A-Za-z0-9_\-]+)"\)', js))
    refs |= set(re.findall(r'getElementById\("([A-Za-z0-9_\-]+)"\)', js))
    missing = sorted(r for r in refs if r not in html_ids and r not in dyn)
    assert not missing, f"JS 引用了不存在的元素 id（会取到 null）：{missing}"


def test_api_calls_are_registered():
    _, js, server = _load()
    routes = set(re.findall(r'path == "(/api/[A-Za-z0-9_\-/]+)"', server))
    routes |= set(re.findall(r'"(/api/[A-Za-z0-9_\-/]+)"\s*:', server))
    names = {r[len("/api/"):] for r in routes}

    called = set(re.findall(r'api\("/api/([A-Za-z0-9_\-/]+)"', js))
    called |= set(re.findall(r'fetch\("/api/([A-Za-z0-9_\-/]+)"', js))
    missing = sorted(c for c in called
                     if c not in names and not any(n.startswith(c) for n in names))
    assert not missing, f"JS 调了未注册的接口（会 404）：{missing}"


def test_state_fields_are_assigned():
    _, js, _ = _load()
    reads = set(re.findall(r'\bS\.([A-Za-z_$][\w$]*)', js))
    writes = set(re.findall(r'\bS\.([A-Za-z_$][\w$]*)\s*=', js))
    never = sorted(reads - writes)
    assert not never, f"这些 S.* 读了但从未赋值（疑似拼写错）：{never}"


def test_no_syntax_error():
    for f in sorted((SRC / "js").glob("*.js")):
        r = subprocess.run(["node", "--check", str(f)], capture_output=True, timeout=120)
        assert r.returncode == 0, f"{f.name} 语法错误：{(r.stderr or b'')[:300]}"


def test_panel_artifact_in_sync():
    r = subprocess.run([PY, str(ROOT / "scripts" / "panel_build.py"), "--check"],
                       capture_output=True, timeout=180)
    out = (r.stdout or b"").decode("utf-8", "replace")
    assert r.returncode == 0, f"assets/panel.html 与源码不一致（忘了重建？）：{out[-300:]}"


def test_tabs_refresh_their_data():
    """概览/心情/梦 三页的数据来自 overview，切过去必须主动刷一次。"""
    _, js, _ = _load()
    assert "refreshOverviewOnce" in js, "缺少主动刷新函数"
    seg = re.search(r'if \(\["overview", "emotion", "dream"\]\.includes\(tab\)\)', js)
    assert seg, "switchTab 没有为 overview/emotion/dream 加刷新分支"


def _ensure_utf8_stdout() -> None:
    """stdout/stderr 切 UTF-8——Windows CI 是 cp1252，print 中文会直接崩。"""
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        try:
            import io
            _buf = getattr(_s, "buffer", None)
            if _buf is not None:
                setattr(sys, _name,
                        io.TextIOWrapper(_buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:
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
