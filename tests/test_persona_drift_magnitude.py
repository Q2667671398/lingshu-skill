# -*- coding: utf-8 -*-
"""人格漂移的幅度感知（§2 do-later，本地不入库）。

原毛病：只数"改了几处"，调节 +1 与 +30 扣一样分。
契约：幅度越大扣越多（有上限），magnitude=0 时与旧口径完全一致。
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import persona  # noqa: E402

DIFF = [{"section": "traits", "key": "好奇", "from": 50, "to": 51,
         "magnitude": 0.01}]


def test_zero_magnitude_matches_old_behaviour():
    # 旧口径：1 处稳定特征 diff 扣 10
    assert persona._persona_stability_score(DIFF, 0, 0.0) == 90


def test_bigger_delta_loses_more():
    small = persona._persona_stability_score(DIFF, 0, 0.01)   # +1
    big = persona._persona_stability_score(DIFF, 0, 0.30)     # +30
    assert big < small <= 90, (small, big)


def test_penalty_is_capped():
    # 幅度再大也只额外扣 20，不会一次归零
    assert persona._persona_stability_score(DIFF, 0, 50.0) == 70


def test_drives_still_not_counted_structurally():
    d = [{"section": "drives", "key": "好奇", "from": 50, "to": 60, "magnitude": 0.1}]
    # drives 不计结构性 diff；只有幅度扣分 min(20, int(0.1*10))=1
    assert persona._persona_stability_score(d, 0, 0.1) == 99


def test_ai_changes_still_cost():
    assert persona._persona_stability_score([], 2, 0.0) == 90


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