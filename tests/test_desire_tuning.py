# -*- coding: utf-8 -*-
"""六欲幅度/冷却/衰减参数回归（v3.68，本地专用不入库）。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import core
import emotion


def _isolate() -> Path:
    td = Path(tempfile.mkdtemp(prefix="ls-desire-"))
    core.HOME = td
    core._recompute_paths()
    core._sync_state()
    td.mkdir(parents=True, exist_ok=True)
    # 不调 ensure_home()：它内部会用 persona 注入的 compile_persona 钩子，
    # 单测里没装载 brain 所以没这个钩子。测试只需 desires.json，手动建即可。
    # emotion 通过 `from core import *` 拿到 HOME 的副本，必须单独指过去
    emotion.HOME = td
    # desire_nudge 内部会调 emotion.ensure_home()，同样会碰 compile_persona 钩子，
    # 这里打桩成 core.ensure_home 的"只建目录、不编译人格"版本。
    emotion.ensure_home = lambda: td.mkdir(parents=True, exist_ok=True)
    return td


def test_decay_halved():
    assert emotion.DESIRE_DECAY_PER_DAY == 3, "衰减应减半到 3/天"
    td = _isolate()
    now = int(time.time())
    (td / "desires.json").write_text(
        json.dumps({"updated": now - 86400,
                    "levels": {k: 60 for k in emotion.DESIRES}}),
        encoding="utf-8")
    s = emotion.desire_state(now)
    assert abs(s["求知欲"] - 57.0) < 0.2, f"1 天后应 60-3=57，实际 {s['求知欲']}"


def test_cooldown_is_30min():
    assert emotion.DESIRE_AUTO_COOLDOWN == 1800, "冷却应缩到 30 分钟"
    td = _isolate()
    now = int(time.time())
    (td / "desires.json").write_text(
        json.dumps({"updated": now, "levels": {k: 50 for k in emotion.DESIRES}}),
        encoding="utf-8")
    r1 = emotion.desire_nudge({"求知欲": 4.0})
    r2 = emotion.desire_nudge({"求知欲": 4.0})
    assert "求知欲" in r1["applied"], r1
    assert "求知欲" in r2["skipped"], f"30min 内第二次应被冷却跳过，实际 {r2}"


def test_amplitudes_doubled():
    # 七情表幅度翻倍（喜：成就 6 / 连接 4）
    assert emotion.DESIRE_EMO_MAP["喜"]["成就欲"] == 6.0
    assert emotion.DESIRE_EMO_MAP["喜"]["连接欲"] == 4.0
    # 记事幅度翻倍
    src = (ROOT / "scripts" / "memory.py").read_text(encoding="utf-8")
    assert 'changes = {"表达欲": 2.0}' in src
    assert 'changes["求知欲"] = 4.0' in src
    # 回忆幅度翻倍
    assert 'desire_nudge({"求知欲": 3.0})' in src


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
