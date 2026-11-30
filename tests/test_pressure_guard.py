# -*- coding: utf-8 -*-
"""上下文近满保护（v3.57）回归：压力文件 + 注入降档 + check-context 硬档。

背景：注入体是固定成本（实测满档 1922 字符 ≈ 1214 tokens），不管上下文还剩多少
都照旧注入。上下文快满时这笔开销最不该花——既挤窗口又让每轮更贵。v3.57 加了三层：

  保护 A  插件把真实水位写进 `HOME/_pressure.json`，注入侧据此**降档**
          （≥70% lazy：预算 ×0.7 + 指针化；≥85% minimal：×0.45 + 省略可选块）
  保护 B  `check-context` 新增 95% 硬线 / 98% 自救两档（90% 仍是"建议"语气）
  保护 C  估算拿不到正文时按固定开销给下限，不再静默 return null

锁住的约定：
  1. 没有 `_pressure.json` 时行为与旧版**完全一致**（默认零变化）；
  2. 降档**单调**：压力越大注入越小，且清掉压力能完整恢复；
  3. 过期/损坏的压力文件一律当作"无压力"，绝不抛异常；
  4. 阈值可被 `config.pressure` 覆盖，且会被强制单调化（lazy≤minimal≤hard≤force）。

零依赖：纯标准库，`python tests/test_pressure_guard.py` 直接跑。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 必须在自己写库之前定好隔离 HOME（core 的路径常量是 import 时算的）
if not os.environ.get("BRAIN_MEMORY_HOME"):
    os.environ["BRAIN_MEMORY_HOME"] = tempfile.mkdtemp(prefix="ls-pressure-")

import brain  # noqa: E402,F401
import core  # noqa: E402

_TMPDIRS: list[Path] = []


def _fresh_home() -> None:
    """每个用例一个干净 HOME，避免记忆段互相干扰。

    只改 `core.HOME` 不够：persona/memory 等子模块在 import 时各抄了一份派生路径，
    必须走 `core._sync_state()`（`--home` 的官方入口）把新 HOME 回灌给所有模块。
    """
    d = Path(tempfile.mkdtemp(prefix="ls-psi-"))
    _TMPDIRS.append(d)
    core.HOME = d
    core._sync_state()


# ---------------------------------------------------------------- 压力文件读写


def test_no_file_means_no_pressure():
    _fresh_home()
    assert core.read_pressure() is None, "没有 _pressure.json 时必须返回 None（零行为变化）"


def test_write_then_read_roundtrip():
    _fresh_home()
    core.write_pressure(72, "test")
    p = core.read_pressure()
    assert p is not None and p["pct"] == 72.0, p
    assert p["stale"] is False
    assert p["tier"] == "lazy", f"72% 应判 lazy，实际 {p['tier']}"


def test_tier_boundaries():
    _fresh_home()
    cases = [(10, "full"), (69, "full"), (70, "lazy"), (84, "lazy"), (85, "minimal"), (99, "minimal")]
    for pct, want in cases:
        core.write_pressure(pct, "test")
        got = core.read_pressure()["tier"]
        assert got == want, f"{pct}% 应判 {want}，实际 {got}"


def test_stale_file_is_ignored():
    _fresh_home()
    # 直接写一个 20 分钟前的压力文件（超过 TTL 600s）
    (core.HOME / "_pressure.json").write_text(
        json.dumps({"pct": 88, "at": time.time() - 1200, "source": "test"}), encoding="utf-8")
    p = core.read_pressure()
    assert p is not None and p["stale"] is True, p
    assert p["tier"] == "full", "过期压力不能继续压着档位"


def test_corrupt_file_is_ignored():
    _fresh_home()
    for bad in ("{not json", "[]", '{"pct": "abc"}', '{"pct": -5}', '{"pct": 999}'):
        (core.HOME / "_pressure.json").write_text(bad, encoding="utf-8")
        assert core.read_pressure() is None, f"坏内容 {bad!r} 应视作无压力（不抛异常）"


def test_thresholds_monotonic():
    th = core.pressure_thresholds({"pressure": {"lazy_at": 90, "minimal_at": 50, "hard_at": 10, "force_at": 5}})
    assert th["minimal_at"] >= th["lazy_at"], th
    assert th["hard_at"] >= th["minimal_at"], th
    assert th["force_at"] >= th["hard_at"], th


def test_thresholds_reject_bad_types():
    th = core.pressure_thresholds({"pressure": {"lazy_at": "70", "minimal_at": True, "hard_at": None}})
    assert th["lazy_at"] == core.PRESSURE_DEFAULTS["lazy_at"], th
    assert th["minimal_at"] == core.PRESSURE_DEFAULTS["minimal_at"], th
    assert th["hard_at"] == core.PRESSURE_DEFAULTS["hard_at"], th


# ---------------------------------------------------------------- 注入降档


def _seed(n: int = 8) -> None:
    for i in range(n):
        brain.remember(f"测试记忆{i}：" + "这是一段用于验证注入降档效果的长文本，" * 10,
                       kind="episode", importance=0.8)


def test_injection_shrinks_monotonically_and_recovers():
    _fresh_home()
    _seed()
    core.clear_pressure()
    full = len(core.build_injection("测试记忆"))
    core.write_pressure(72, "test")
    lazy = len(core.build_injection("测试记忆"))
    core.write_pressure(88, "test")
    minimal = len(core.build_injection("测试记忆"))
    core.clear_pressure()
    back = len(core.build_injection("测试记忆"))
    assert back == full, f"清掉压力必须回到原样：{back} != {full}"
    assert lazy < full, f"lazy 应比满档小：{lazy} !< {full}"
    assert minimal < lazy, f"minimal 应比 lazy 更小：{minimal} !< {lazy}"


def _seed_persona() -> None:
    """造一个"初识已完成 + 有喜欢/讨厌"的人格——人格自检块只在有这些时才出现。"""
    p = core.load_persona()
    p["name"] = "测试灵枢"
    p["onboarding"] = {"completed": True}
    p["traits"] = {"好奇": 80, "理智": 70}
    p["likes"] = ["把话说清楚"]
    p["dislikes"] = ["敷衍"]
    core.atomic_json(core.HOME / "persona.json", p)


def test_minimal_drops_optional_blocks():
    """minimal 档必须整段省略可选块（只靠砍预算只省 3%，靠省略才是 19%）。"""
    _fresh_home()
    _seed_persona()
    _seed()
    core.clear_pressure()
    full = core.build_injection("测试记忆")
    core.write_pressure(90, "test")
    minimal = core.build_injection("测试记忆")
    core.clear_pressure()
    assert "人格自检" in full, f"满档应有人格自检块（实际注入前 200 字：{full[:200]!r}）"
    assert "人格自检" not in minimal, "minimal 档应省略人格自检"
    assert "## 我是谁" in minimal, "人格本体必须保留（否则会变成另一个人）"
    assert len(minimal) < len(full)


def test_pressure_tier_in_cache_key():
    """压力档位必须进缓存键，否则高压时命中低压缓存的全文。"""
    cfg = {"budget_tokens": 1400}
    a = core._inject_cache_key("q", 1400, cfg, "full") if hasattr(core, "_inject_cache_key") else None
    if a is None:
        # _inject_cache_key 在 memory.py 里，换条路验证
        import memory
        a = memory._inject_cache_key("q", 1400, cfg, "full")
        b = memory._inject_cache_key("q", 1400, cfg, "minimal")
    else:
        import memory
        b = memory._inject_cache_key("q", 1400, cfg, "minimal")
    assert a != b, "full 与 minimal 的缓存键必须不同"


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
    failed = 0
    try:
        for fn in fns:
            try:
                fn()
                print(f"PASS {fn.__name__}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {fn.__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    finally:
        for d in _TMPDIRS:
            shutil.rmtree(d, ignore_errors=True)
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
