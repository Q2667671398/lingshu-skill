# -*- coding: utf-8 -*-
"""LS3-215（v6.29.0）：长上下文退化防线测试（源码契约 + Python API 抽查）。

JS 侧逻辑无法在 Python 测试里直接执行，按项目惯例做"源码契约"测试；
纯逻辑行为已用 node 实测（7 项全过），此处防"代码被改坏/删掉后无人知晓"。
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "cordis-plugin" / "lingshu-cron" / "plugin.js"
CORE = ROOT / "scripts" / "core.py"
MEMORY = ROOT / "scripts" / "memory.py"

sys.path.insert(0, str(ROOT / "scripts"))


def test_plugin_source_contract():
    js = PLUGIN.read_text(encoding="utf-8")
    for key in ("waterEarly", "replyBudgetChars", "loopGuard"):
        assert re.search(rf"{key}\s*:", js), f"plugin.js 缺配置项 {key}"
    assert "function loopSignature" in js, "缺 loopSignature 函数"
    assert "[2, 4, 6, 8]" in js, "n-gram 档位应与 Python 侧 max_repetition_ratio 一致 (2,4,6,8)"
    assert "times >= 20" in js, "缺显式循环判据（同单元连续 ≥20 次）"
    assert "lineRep >= 0.5" in js, "缺整行复读判据"
    assert "isLegitGram" in js, "缺合法重复排除（版本号误报防线）"
    assert "灵枢·自愈" in js, "缺退化自愈注入文案"
    assert "loopCount" in js and "< 3" in js, "自愈提醒应每会话封顶 3 次"
    assert "灵枢·省上下文" in js, "缺早期省上下文注入文案"
    assert "earlyAt" in js, "早期提醒应有 once 闸（每会话一次）"
    assert "_loop-guard.jsonl" in js, "缺自愈事件记账"


def test_core_config_defaults():
    import core
    assert core.DEFAULT_CONFIG.get("early_threshold") == 0.45
    assert core.DEFAULT_CONFIG.get("reply_budget_chars") == 600
    assert core.DEFAULT_CONFIG.get("loop_guard") is True


def test_memory_injection_source_contract():
    src = MEMORY.read_text(encoding="utf-8")
    assert "early_threshold" in src, "memory.py 注入侧缺 early_threshold 读取"
    assert "[省上下文]" in src, "memory.py 注入侧缺省上下文段"
    assert "reply_budget_chars" in src, "memory.py 缺回复预算读取"


def test_python_loop_apis_intact():
    """LS7 原有退化检测 API 仍在（JS 侧与其同口径，不能被这次改动破坏）。"""
    import memory
    assert callable(memory.max_repetition_ratio)
    assert callable(memory._is_degenerate_loop)
    assert callable(memory.loop_signature)
    assert callable(memory.scan_degenerate)
    assert memory._is_degenerate_loop("<当代码>" * 200) is True
    assert memory._is_degenerate_loop("正常的中文回复，讨论了根因与修复方案，" * 3) is False


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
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
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
