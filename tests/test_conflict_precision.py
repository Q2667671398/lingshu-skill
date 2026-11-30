# -*- coding: utf-8 -*-
"""冲突检测的实质重叠门槛（本地不入库）。

双向契约：
  · 只是共享实体名（说的是两件事）→ **不报**；
  · 同一件事 + 一条带改口信号 → **仍然要报**（不能过度收紧成瞎子）。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain  # noqa: F401  先合并命名空间
import memory  # noqa: E402


def _run(rows):
    memory.load_all = lambda: rows
    return memory.detect_conflicts()


def test_shared_entity_only_is_not_conflict():
    rows = [
        {"id": "a1", "created": 1, "channel": "", "user": "", "entities": ["laneai"],
         "text": "APP 左侧金额不显示已修好：根因是 accounts.js 被覆盖，留了排查手册"},
        {"id": "a2", "created": 2, "channel": "", "user": "", "entities": ["laneai"],
         "text": "中转站 provider 现状：laneai 按量扣费 18 个模型，laneai1 按次 2 个模型"},
    ]
    assert _run(rows) == [], _run(rows)


def test_real_change_is_still_flagged():
    rows = [
        {"id": "b1", "created": 1, "channel": "", "user": "", "entities": ["开发环境"],
         "text": "我一直用 Windows 做开发，代码编辑器是 VS Code，终端用 PowerShell"},
        {"id": "b2", "created": 2, "channel": "", "user": "", "entities": ["开发环境"],
         "text": "我已经改用 Linux 做开发了，代码编辑器还是 VS Code，终端也换了"},
    ]
    found = _run(rows)
    assert found, "真改口必须仍被检出"
    assert found[0]["a"]["id"] in ("b1", "b2"), found


def test_thresholds_are_sane():
    assert memory.CONFLICT_MIN_OVERLAP >= 2
    assert 0.05 <= memory.CONFLICT_MIN_JACCARD <= 0.6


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