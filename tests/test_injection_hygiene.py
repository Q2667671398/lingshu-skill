# -*- coding: utf-8 -*-
"""P2d 注入治理（v3.59）回归：不再重复注入、不再改写历史前缀。

用户报障原话：「每次对话上下文注入完，在对话还会注入，上下文没有压缩但是灵枢
还会注入上下文」。查下来是四个独立成因（详见 docs/审核改进待办.md）：

  21. 软自检每 10 轮无条件注入一条（水位 14% 也发），文案还叫模型再跑 check-context
  22. pruneInjected 从历史里删消息 → 改写提示词缓存前缀 → 后续全部无法复用
  23. startup 与 cron 共用 source.name='lingshu' → cron 的 prune 会删掉 startup 的记忆块
  24. resume 无条件再注入一整份 1214 tokens（历史里已有一份）

本测试锁住"改完之后仍然成立"的四条结构性约定。用源码断言 + 真实 node 导入两种手段：
纯源码断言能挡住"又改回每轮注入"，真实导入能挡住语法/导出级别的问题。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRON = ROOT / "cordis-plugin" / "lingshu-cron" / "plugin.js"
STARTUP = ROOT / "cordis-plugin" / "lingshu-startup" / "plugin.js"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _node() -> str | None:
    import shutil
    for name in ("node", "node.exe"):
        exe = shutil.which(name)
        if exe:
            return exe
    for cand in (r"D:\ServBay\bin\node.exe", r"C:\Program Files\nodejs\node.exe"):
        if Path(cand).is_file():
            return cand
    return None


# ---------------------------------------------------------------- 21 软自检不再按轮数无条件注入


def test_soft_check_is_not_periodic_anymore():
    src = _read(CRON)
    # 旧写法：n % every === 0 就注入
    assert "n % every === 0 && st.softAt !== n" not in src, \
        "软自检又回到「每 N 轮无条件注入」了（这正是用户报的重复注入）"
    # 新写法：按"确实在变满"判断
    assert "worthNoticing" in src, "缺少条件触发判断"
    for token in ("lastPct", "grew", "turnsSince"):
        assert token in src, f"缺少条件触发的中间量：{token}"


def test_soft_check_text_no_longer_asks_model_to_run_command():
    src = _read(CRON)
    assert "先跑 `check-context --used <你估的百分比>`" not in src, \
        "文案又变成命令式了——那会多一次工具往返，正是要消掉的成本"


# ---------------------------------------------------------------- 22 prune 默认关闭


def test_prune_injected_defaults_to_false():
    src = _read(CRON)
    assert "pruneInjected: false" in src, "pruneInjected 默认值必须为 false（默认不删历史消息）"


def test_prune_comment_explains_prefix_cache():
    src = _read(CRON)
    assert "前缀" in src and "缓存" in src, "pruneInjected 那里必须写明为什么默认不改历史（缓存前缀）"


# ---------------------------------------------------------------- 23 source.name 分离


def test_source_names_are_separated():
    cron, startup = _read(CRON), _read(STARTUP)
    assert "const INJECT_SOURCE = 'lingshu-cron'" in cron, "cron 应使用独立的 'lingshu-cron'"
    assert "const INJECT_SOURCE = 'lingshu-startup'" in startup, "startup 应使用独立的 'lingshu-startup'"
    # 注入消息应当用常量，而不是又写回裸字符串
    assert "name: INJECT_SOURCE, form: 'instructions'" in cron, "cron 的 notice() 应使用 INJECT_SOURCE"
    assert "name: INJECT_SOURCE, form: 'instructions'" in startup, "startup 的注入应使用 INJECT_SOURCE"


def test_prune_only_removes_own_messages():
    """prune 只清自己那一种，绝不能把 startup 的记忆块也删掉。"""
    src = _read(CRON)
    assert "m?.source?.name !== INJECT_SOURCE" in src, "prune 过滤应为 !== INJECT_SOURCE"
    assert "m?.source?.name !== 'lingshu'" not in src, "prune 又按裸 'lingshu' 过滤了——会误删 startup 的块"


def test_water_estimate_excludes_all_lingshu_sources():
    src = _read(CRON)
    assert "LINGSHU_SOURCES" in src, "水位估算应统一排除灵枢家族的注入消息"
    for name in ("lingshu-cron", "lingshu-startup", "lingshu-im"):
        assert name in src, f"LINGSHU_SOURCES 应包含 {name}"


# ---------------------------------------------------------------- 24 指纹去重 + resume 极简


def test_digest_dedupe_exists():
    src = _read(STARTUP)
    assert "createHash" in src, "应 import createHash"
    assert "injectedDigests" in src, "应有 per-agent 已注入指纹集合"
    assert ".digest('hex')" in src, "应计算内容指纹"


def test_resume_uses_smaller_budget():
    src = _read(STARTUP)
    assert "resumeBudget" in src, "应支持 resumeBudget（resume 用极简版）"
    assert "source === 'resume'" in src, "应按 source 选择预算"


# ---------------------------------------------------------------- 真实导入（有 node 时）


def test_real_import_both_plugins():
    node = _node()
    if not node:
        print("   SKIP 未找到 node")
        return
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="ls-p2d-"))
    f = d / "probe.mjs"
    f.write_text(
        "import { pathToFileURL } from 'node:url'\n"
        f"const a = await import(pathToFileURL({json.dumps(str(CRON).replace(chr(92), '/'))}).href)\n"
        f"const b = await import(pathToFileURL({json.dumps(str(STARTUP).replace(chr(92), '/'))}).href)\n"
        "console.log(JSON.stringify({ cron: Object.keys(a).length, startup: Object.keys(b).length }))\n",
        encoding="utf-8")
    r = subprocess.run([node, str(f)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180)
    import shutil
    shutil.rmtree(d, ignore_errors=True)
    assert r.returncode == 0, f"node 导入失败：{(r.stdout or '') + (r.stderr or '')}"
    data = json.loads((r.stdout or "").strip().splitlines()[-1])
    assert data["cron"] > 0 and data["startup"] > 0, data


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
