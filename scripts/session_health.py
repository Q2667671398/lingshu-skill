#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话健康度（session-health）：工具通道/环境不稳定的检测与降级建议。

## 问题（2026-12-15 实测）

长会话晚期（横跨两天、近百步）开始出现工具通道不稳定：
- PowerShell 引号嵌套炸解析器（TerminatorExpectedAtEndOfString）
- Python 内联 -c 多行输出被静默吞掉
- git 取证偶发失败（"取证失败，可能被杀软/索引器短暂占用"）
- .git 三件套反复丢失（9 次）、提交被吞

**这些症状在会话早期从不出现**——它们是长会话晚期的必然状态，不是灵枢的 bug。
但当时没有任何机制提醒"该收尾了"，直到工具调用连续失败才意识到。

## 调研依据（360 引擎，2026-12-15）

工具调用失败分类学（CSDN 生产级容错文章）：
- 可恢复性：临时性（网络波动）/ 永久性（权限不足）
- 失败感知的 ReAct 循环：失败历史进入上下文，让 agent 自己决定降级
- 腾讯云复盘：工具调用失败率 1-5% 是常态，需要连接管理而非逐次修复

**核心借鉴**：失败要**分类记录 + 汇总成健康度读数**，而不是每次失败只 toast 一条。
会话晚期特征是"不同类型的失败开始一起出现"——单看每次都是偶发，横看就是趋势。

## 设计

三个读数（全部从**已有日志**派生，不新增埋点）：
1. 失败密度：最近 N 条日志里 warn/error 占比
2. 失败多样性：出现的失败种类数（1 种=偶发，≥3 种=通道不稳）
3. 已知晚期特征：.git 丢失 / fsync 失败 / 取证失败 / 解析错误

输出 verdict：
  ok（正常）/ watch（开始观察）/ degrade（建议收尾）/ critical（立即收尾）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

# 晚期特征 → 匹配规则（msg 或 kind 包含即计一次）
_LATE_SIGNATURES = [
    ("git 取证/占用", ("取证失败", "被杀软", "索引器短暂占用")),
    ("fsync/写盘失败", ("fsync", "Bad file descriptor", "写盘失败")),
    ("解析/编码错误", ("TerminatorExpected", "ParserError", "mojibake", "SyntaxWarning")),
    ("静默异常增多", ("静默异常",)),
    ("面板接口失败", ("接口内部错误", "ping", "ECONNRESET")),
]

# 阈值
_WARN_DENSITY_DEGRADE = 0.25   # warn/error 占比超过 25% → degrade
_WARN_DENSITY_WATCH = 0.10     # 超过 10% → watch
_KINDS_CRITICAL = 4            # 晚期特征种类 ≥4 → critical
_KINDS_DEGRADE = 3             # ≥3 → degrade


def _tail_log(n: int = 120) -> list[dict]:
    """读日志尾部 n 条（复用 core 的 LOG_FILE，避免重复实现轮转读取）。"""
    try:
        import core
        rows = core.read_logs(n)
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def session_health(rows: list[dict] | None = None) -> dict:
    """从日志尾部计算会话健康度。rows 传入则用传入的（便于测试）。"""
    if rows is None:
        rows = _tail_log()
    total = len(rows)
    if not total:
        return {"verdict": "ok", "total": 0, "warn": 0, "error": 0,
                "density": 0.0, "signatures": [], "note": "日志为空"}

    warn = sum(1 for r in rows if r.get("level") == "warn")
    error = sum(1 for r in rows if r.get("level") == "error")
    density = (warn + error) / total

    # 晚期特征扫描
    sig_hits = {}
    for r in rows:
        blob = str(r.get("msg") or "") + " " + str(r.get("kind") or "")
        for name, pats in _LATE_SIGNATURES:
            if any(p in blob for p in pats):
                sig_hits[name] = sig_hits.get(name, 0) + 1
    signatures = sorted(sig_hits.items(), key=lambda kv: -kv[1])

    # 判级：特征种类优先（"不同类型的失败一起出现"才是通道不稳的标志）
    n_sigs = len(signatures)
    if n_sigs >= _KINDS_CRITICAL:
        verdict = "critical"
        note = "检测到 %d 类晚期特征同时出现——工具通道已明显不稳，建议立即收尾：" % n_sigs
    elif n_sigs >= _KINDS_DEGRADE or density >= _WARN_DENSITY_DEGRADE:
        verdict = "degrade"
        note = "通道开始不稳（%d 类特征，warn/error 占比 %.0f%%）——建议收尾本会话，" \
               "灵枢 startup 会把未完成事项带回来" % (n_sigs, density * 100)
    elif n_sigs >= 1 or density >= _WARN_DENSITY_WATCH:
        verdict = "watch"
        note = "出现零星失败（%d 类特征）——继续工作，但留意是否增多" % n_sigs
    else:
        verdict = "ok"
        note = "通道正常"

    return {"verdict": verdict, "total": total, "warn": warn, "error": error,
            "density": round(density, 3),
            "signatures": [{"name": k, "count": v} for k, v in signatures],
            "note": note}


def render(rep: dict) -> str:
    v = rep.get("verdict")
    icon = {"ok": "✅", "watch": "👀", "degrade": "⚠️", "critical": "🛑"}.get(v, "·")
    lines = ["%s 会话健康度：%s" % (icon, v)]
    lines.append("  近 %d 条日志：warn %d / error %d（占比 %.0f%%）"
                 % (rep.get("total", 0), rep.get("warn", 0),
                    rep.get("error", 0), rep.get("density", 0) * 100))
    sigs = rep.get("signatures") or []
    if sigs:
        lines.append("  晚期特征：" + "、".join(
            "%s×%d" % (s["name"], s["count"]) for s in sigs[:5]))
    if rep.get("note"):
        lines.append("  " + rep["note"])
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="会话健康度检测")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rep = session_health()
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(render(rep))
