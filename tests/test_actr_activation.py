# -*- coding: utf-8 -*-
"""ACT-R 基础激活（§2 do-later：频次入决策，本地不入库）。

契约：
  · 从没访问过 → 0；
  · 同样"最近1天想起来"，想过 5 次的 > 想过 1 次的；
  · 同样想过 5 次，但最近一次在 20 天前 → 加成接近无（recency 衰减由 B 本身承担）；
  · 坏字段/None 不崩。
"""
from __future__ import annotations

import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import mem_score as ms  # noqa: E402

NOW = int(time.time())
DAY = 86400


def test_zero_when_never_accessed():
    assert ms.actr_base_level({}, NOW) == 0.0
    assert ms.actr_base_level({"access_count": 0}, NOW) == 0.0
    assert ms.actr_base_level({"access_count": "abc"}, NOW) == 0.0


def test_frequency_raises_activation():
    hot = {"access_count": 5, "last_access": NOW - DAY, "created": NOW - 30 * DAY}
    cold = {"access_count": 1, "last_access": NOW - DAY, "created": NOW - 30 * DAY}
    assert ms.actr_base_level(hot, NOW) > ms.actr_base_level(cold, NOW), (
        ms.actr_base_level(hot, NOW), ms.actr_base_level(cold, NOW))


def test_stale_access_decays():
    fresh = {"access_count": 5, "last_access": NOW - DAY, "created": NOW - 30 * DAY}
    stale = {"access_count": 5, "last_access": NOW - 20 * DAY, "created": NOW - 30 * DAY}
    assert ms.actr_base_level(fresh, NOW) > ms.actr_base_level(stale, NOW)


def test_bounded_0_1():
    for m in ({"access_count": 100, "last_access": NOW, "created": NOW - DAY},
              {"access_count": 1, "last_access": NOW - 365 * DAY, "created": NOW - 365 * DAY}):
        v = ms.actr_base_level(m, NOW)
        assert 0.0 <= v <= 1.0, (m, v)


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