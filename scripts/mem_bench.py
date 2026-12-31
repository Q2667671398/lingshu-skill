#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记忆检索回归基准（MQ-001）。

## 为什么需要它

改 `mem_recall.py` 的打分/排序时，我们**没有任何办法证明改好了还是改坏了**——
只能靠"感觉召回的更准了"。2026-12-15 外部调研把它列为 P0：
「没有评测基准，任何记忆改动都无法证明变好还是变坏」。

## 三个子命令

  gen      从真实历史抽**草稿**问答对（必须人工校对后再用）
  run      跑一遍，出命中率
  baseline 跑完存基线；改动后再 run --compare 基线看跌幅

## 判定口径（刻意简单、可解释）

每个问答对给「期望能召回的关键词」（expect 数组，任一命中即算该题通过）。
为什么不用 LLM 判分：那会引入成本与不确定性，且与实现同源会失去独立性。
人工校对过的关键词表是最朴素也最可信的标尺。

用法：
    python scripts/mem_bench.py gen --out 测试/bench/qa.jsonl --n 50
    python scripts/mem_bench.py run --qa 测试/bench/qa.jsonl
    python scripts/mem_bench.py run --qa 测试/bench/qa.jsonl --baseline
    python scripts/mem_bench.py run --qa 测试/bench/qa.jsonl --compare 测试/bench/baseline.json
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

DEFAULT_QA = ROOT / "测试" / "bench" / "qa.jsonl"
DEFAULT_BASE = ROOT / "测试" / "bench" / "baseline.json"


def _load_qa(path: Path) -> list[dict]:
    rows = []
    if not path.is_file():
        raise SystemExit(f"问答对文件不存在：{path}\n先用 gen 生成草稿，再人工校对。")
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("//"):
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("q") and r.get("expect"):
            if isinstance(r["expect"], str):
                r["expect"] = [r["expect"]]
            # 2026-12-31：草稿题里有 3 条把「机械聚合条目」当期望答案
            # （`最近关于「X」的一组事情（N 条）：原文；原文…`）。这类派生视图现在已
            # 被 recall 主动排除（低信息量、不该被召回），拿它当 ground truth 会
            # 反过来把「正确排除」判成失败——bench 分数虚降 3.3pp。跳过这类题。
            if any("最近关于「" in str(e) and "的一组事情" in str(e) for e in r["expect"]):
                continue
            rows.append(r)
    return rows


def _records(rows: list) -> list[dict]:
    """把 recall 的返回统一成记录列表。

    recall 的真实返回是 `[(记录 dict, 分数 float, 分数明细 dict), ...]`
    （实测：元素是 3 元 tuple，不是裸 dict）。这里兼容两种形态，
    免得以后它变结构时基准脚本跟着炸。
    """
    out = []
    for r in rows or []:
        if isinstance(r, tuple) and r:
            out.append(r[0] if isinstance(r[0], dict) else {})
        elif isinstance(r, dict):
            out.append(r)
    return out


def _hit(recall_rows: list, expect: list[str]) -> bool:
    """任一期望关键词出现在**任一**召回条目的正文里，即算命中。

    为什么是「任一」而不是「全部」：一条记忆可能被拆成多条存，
    要求全部命中会把"部分正确"误判成失败。
    """
    recs = _records(recall_rows)
    blob = " ".join(
        str(r.get("text") or "") + " " + str(r.get("summary") or r.get("gist") or "")
        for r in recs
    ).lower()
    return any(str(e).lower() in blob for e in expect)


def cmd_run(args) -> int:
    import memory

    # v6.40.1：基准**必须跑在真实记忆库上**——否则用隔离的 BRAIN_MEMORY_HOME
    # 跑会得到 0% 的假跌幅（实测踩过：测试隔离环境里基线 16.7%→0%，误报"改动导致退化"）。
    # 所以先打印实际用的库路径，让读数的人一眼看出这是不是真库。
    _home = getattr(memory, "HOME", None)
    if _home is not None:
        print(f"记忆库：{_home}")
    if args.require_real_home:
        _env = __import__("os").environ.get("BRAIN_MEMORY_HOME", "").strip()
        if _env:
            raise SystemExit(
                "BRAIN_MEMORY_HOME 被设成了 %s —— 基准必须在真实库上跑，"
                "否则命中率没有意义。去掉这个环境变量再试。" % _env)

    qa = _load_qa(Path(args.qa))
    if not qa:
        raise SystemExit("问答对为空")

    details = []
    passed = 0
    for item in qa:
        q = str(item["q"])
        expect = item["expect"]
        try:
            rows = memory.recall(q, k=args.k, strengthen=False)
        except Exception as exc:  # noqa: BLE001
            details.append({"q": q, "ok": False, "err": f"{type(exc).__name__}: {exc}"})
            continue
        ok = _hit(rows, expect)
        if ok:
            passed += 1
        _recs = _records(rows)
        details.append({"q": q, "ok": ok, "n": len(_recs),
                        "expect": expect,
                        "top": str((_recs[0] if _recs else {}).get("text") or "")[:60]})

    total = len(qa)
    rate = passed / total if total else 0.0
    out = {
        "ts": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
        "k": args.k,
        "total": total,
        "passed": passed,
        "rate": round(rate, 4),
        "failed": [d["q"] for d in details if not d["ok"]][:15],
    }

    print(f"命中 {passed}/{total} = {rate * 100:.1f}%（k={args.k}）")
    if out["failed"]:
        print("未命中示例：")
        for q in out["failed"][:5]:
            print("  · " + str(q)[:70])

    if args.baseline:
        p = Path(args.baseline) if isinstance(args.baseline, str) else DEFAULT_BASE
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"基线已保存：{p}")

    if args.compare:
        p = Path(args.compare)
        if not p.is_file():
            print(f"[警告] 基线不存在：{p}", file=sys.stderr)
            return 0
        base = json.loads(p.read_text(encoding="utf-8"))
        br = float(base.get("rate") or 0)
        delta = rate - br
        print(f"对比基线 {base.get('ts', '?')}：{br * 100:.1f}% → {rate * 100:.1f}%"
              f"（{delta * 100:+.1f}pp）")
        # 门禁：跌幅 > 5 个百分点拦下（调研文档建议「只做不倒退门禁，不设绝对分数」）
        if delta < -0.05:
            print("[失败] 命中率跌幅超过 5pp，这轮改动应当回退或重做", file=sys.stderr)
            return 1
    return 0


def cmd_gen(args) -> int:
    """从真实历史抽草稿问答对：**只是草稿，必须人工校对**。"""
    import memory

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = memory.load_all() + memory.load_archive()
    # 只挑正文够长、有信息量的（太短的抽出来当题干没意义）
    cand = [r for r in rows
            if isinstance(r, dict) and len(str(r.get("text") or "")) >= 24]
    random.seed(args.seed)
    random.shuffle(cand)

    written = 0
    with out.open("w", encoding="utf-8") as f:
        f.write('// 自动生成的**草稿**问答对：expect 用的是原记忆片段，\n')
        f.write('// 请人工改成「真正能验证是否召回对了」的关键词，再用于回归。\n')
        for r in cand:
            if written >= args.n:
                break
            text = str(r.get("text") or "").strip()
            # 题干取正文首句的问法化表达（粗糙但可作起点）
            stem = text[:40].replace("\n", " ")
            item = {
                "q": args.template.format(stem=stem),
                "expect": [text[:18]],
                "src": r.get("id"),
                "note": "草稿：请人工核对题干与关键词",
            }
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
            written += 1

    print(f"已生成草稿 {written} 条 -> {out}")
    print("⚠ 这些是**草稿**，必须人工校对 expect 关键词后再当回归集用。")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="记忆检索回归基准")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("gen", help="从真实历史抽草稿问答对")
    g.add_argument("--out", default=str(DEFAULT_QA))
    g.add_argument("--n", type=int, default=50)
    g.add_argument("--seed", type=int, default=7)
    g.add_argument("--template", default="以前关于「{stem}」我记过什么？")

    r = sub.add_parser("run", help="跑基准")
    r.add_argument("--qa", default=str(DEFAULT_QA))
    r.add_argument("--k", type=int, default=8)
    r.add_argument("--baseline", nargs="?", const=str(DEFAULT_BASE), default=None,
                   help="保存基线（缺省路径 测试/bench/baseline.json）")
    r.add_argument("--compare", default=None, help="与基线对比，跌幅 >5pp 返回 1")
    r.add_argument("--require-real-home", action="store_true",
                   help="发现 BRAIN_MEMORY_HOME 被设过就拒绝运行（防止在隔离库上跑出假跌幅）")

    a = ap.parse_args(argv)
    return cmd_gen(a) if a.cmd == "gen" else cmd_run(a)


if __name__ == "__main__":
    for _n in ("stdout", "stderr"):
        _s = getattr(sys, _n, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8")
            except Exception:
                pass
    sys.exit(main())
