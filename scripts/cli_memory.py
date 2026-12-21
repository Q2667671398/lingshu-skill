# -*- coding: utf-8 -*-
"""灵枢 CLI · 记忆子命令实现（v6.32.10 从 cli.py 拆出，LS3-190 第 3b 步）。

搬移来源：cli.py 的 _cmd_memory。
函数体**一字未改**——只搬位置；cli.py 末尾 `from cli_memory import *` 回灌，
`_main` 的分发调用面完全不变。

依赖约定：
  · 主体依赖走 `from core import *`（与 cli.py 相同，含 HOME/READONLY/
    now_ts/load_all/recall 等大多数名字）；
  · 少数来自业务模块的（persona/emotion/mind 的 API）通过 `_b("name")` 延迟取，
    经 brain 的合并命名空间解析——**禁止 import 期 import brain**（会成环）；
  · cli.py 自己的模块级辅助（_print_mem/_du/_file_sig 等）经 `_cli("name")` 延迟取。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from core import *  # noqa: F401,F403


def _dep_b(name):
    """从 brain 的合并命名空间取业务函数（persona/emotion/mind 等）。"""
    import brain
    return getattr(brain, name)


def _dep_cli(name):
    """从 cli 取本文件需要的模块级辅助（延迟解析，避免 import 环）。"""
    import cli
    return getattr(cli, name)


def _cmd_memory(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    HOME = _dep_b("HOME")
    _num = _dep_b("_num")
    boost = _dep_b("boost")
    diagnose = _dep_b("diagnose")
    display_text = _dep_b("display_text")
    due_for_review = _dep_b("due_for_review")
    fix_dead_links = _dep_b("fix_dead_links")
    fmt_date = _dep_b("fmt_date")
    fold = _dep_b("fold")
    json = _dep_b("json")
    mark_reviewed = _dep_b("mark_reviewed")
    pathlib = _dep_b("pathlib")
    purge = _dep_b("purge")
    revive = _dep_b("revive")
    safety = _dep_b("safety")
    set_frozen = _dep_b("set_frozen")
    sys = _dep_b("sys")
    trash_list = _dep_b("trash_list")
    trash_restore = _dep_b("trash_restore")
    unfold = _dep_b("unfold")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""

    # LS7（6.15.1）：扫描全库找重复退化污染（只报告不删，按规矩走垃圾桶）
    if getattr(args, "memory_action", None) == "scan-degenerate":
        import memory as _mem7
        _r = _mem7.scan_degenerate()
        print("扫描 {} 条记忆，发现 {} 条疑似退化污染：".format(
            _r["scanned"], _r["count"]))
        for _h in _r["hits"][:20]:
            print("  {} [{}] {} 字".format(_h["id"], _h["layer"], _h["len"]))
            print("     原因：{}".format(_h["reason"]))
            print("     预览：{}".format(_h["preview"]))
        if _r["count"] > 20:
            print("  …共 {} 条，只显示前 20".format(_r["count"]))
        if _r["count"]:
            print("\n处理建议：brain.py trash 前先人工确认，不要直接 purge。")
        return 0
    mem_cmd = getattr(args, "mem_cmd", None)
    if mem_cmd == "export":
        # IDEA-08 记忆交换导出
        import mem_exchange
        r = mem_exchange.export_exchange(out_path=args.out, include_dust=not args.no_dust)
        print(f"已导出 {r['counts']['memories']} 条记忆 / {r['counts']['edges']} 条关联边 → {r['out']}")
        return 0
    if mem_cmd == "import":
        # LS3-151（v6.21.1）：markdown 回灌——export 出的 md 现在能导回来，环闭合了。
        _fmt = getattr(args, "format", "auto") or "auto"
        if _fmt == "auto":
            _fmt = "md" if str(args.file).lower().endswith((".md", ".markdown")) else "json"
        if _fmt == "md":
            import mem_exchange as _mx
            try:
                _txt = pathlib.Path(args.file).read_text(encoding="utf-8", errors="replace")
            except OSError as _e:
                print("[错误] 读不了文件：%s" % _e, file=sys.stderr)
                return 1
            _r = _mx.import_markdown(_txt, apply=not args.dry_run)
            print("markdown 解析：共 %d 条记忆" % _r["parsed"])
            if _r["layers"]:
                print("  分层：" + "、".join("%s=%d" % (k, v) for k, v in _r["layers"].items()))
            if _r["skipped_sections"]:
                print("  跳过非记忆段：" + "、".join(_r["skipped_sections"]))
            if _r["applied"]:
                print("  已导入 %d 条 / 跳过重复 %d 条 / 失败 %d 条"
                      % (_r["imported"], _r["skipped_dup"], _r["failed"]))
                for _e in _r["errors"]:
                    print("    ! " + _e)
            else:
                print("  干跑：将导入 %d 条（去掉 --dry-run 才真写）" % _r["planned"])
            return 0 if _r["failed"] == 0 else 1
        # IDEA-08 记忆交换导入（兼容 mem0 风格）
        import mem_exchange
        r = mem_exchange.import_exchange(args.file, dry_run=args.dry_run,
                                         skip_duplicates=not args.allow_dup)
        tag = "（dry-run 预览，未写盘）" if r["dry_run"] else ""
        print(f"格式识别：{r['format']}  共 {r['total_in_file']} 条{tag}")
        print(f"新增 {r['added']} 条 / 跳过 {r['skipped']} 条（重复或空文本）")
        return 0
    if mem_cmd == "dust":
        fn = {"fold": fold, "unfold": unfold, "revive": revive}[args.action]
        try:
            m = fn(args.id, args.layer) if args.action == "revive" else fn(args.id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        verb = {"fold": "已折叠（原文收进 folded_text，只留 gist；unfold 可还原）",
                "unfold": "已展开还原（原文回到正文，记忆仍在淡忘区；revive 可复活）",
                "revive": f"已复活 → {m.get('layer')} 层"}[args.action]
        print(f"{m['id']} {verb}")
        print(f"  [{m.get('layer')}] {display_text(m)[:80]}")
        return 0
    if mem_cmd == "diagnose":
        d = diagnose()
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0
    if mem_cmd == "fix-links":
        r = fix_dead_links()
        if r["fixed_records"]:
            print(f"已清理 {r['fixed_records']} 条记忆里的 {r['removed_refs']} 个断链引用"
                  f"（只清链不删记忆，可用 restore 回滚）")
        else:
            print("没有死链，库里干干净净。")
        return 0
    # LS7（6.15.1）：扫描全库找重复退化污染（只报告不删，按规矩走垃圾桶）
    if mem_cmd == "scan-degenerate":
        import memory as _mem7
        _r = _mem7.scan_degenerate()
        print("扫描 {} 条记忆，发现 {} 条疑似退化污染：".format(
            _r["scanned"], _r["count"]))
        for _h in _r["hits"][:20]:
            print("  {} [{}] {} 字".format(_h["id"], _h["layer"], _h["len"]))
            print("     原因：{}".format(_h["reason"]))
            print("     预览：{}".format(_h["preview"]))
        if _r["count"] > 20:
            print("  …共 {} 条，只显示前 20".format(_r["count"]))
        if _r["count"]:
            print("\n处理建议：brain.py trash 前先人工确认，不要直接 purge。")
        return 0

    if mem_cmd == "boost":
        try:
            r = boost(args.id)
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"遗忘纠正完成：{r['id']}（{r.get('layer') or '?'} 层）")
        print(f"  last_access→现在（R 回 1），稳定度 {r['old_stability']:.0f}s→{r['stability']:.0f}s")
        if (r.get("layer") or "") == "dust":
            print("  提示：这条在淡忘区，想整条复活回活跃层用 `memory dust revive <id>`。")
        return 0
    # #28 记忆冻结：保留但不主动出现（召回/注入/做梦都跳过），可随时解冻
    if mem_cmd in ("freeze", "unfreeze"):
        try:
            r = set_frozen(args.id, frozen=(mem_cmd == "freeze"))
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("changed"):
            print(f"{r['id']} 已经是{'冻结' if r['frozen'] else '解冻'}状态，没有改动。")
        else:
            print(f"{'已冻结' if r['frozen'] else '已解冻'}：{r['id']}")
            if r["frozen"]:
                print("  冻结后不参与召回/启动注入/做梦合并，用 show 仍可查看；解冻立即恢复。")
        return 0
    # LS3-170（v6.28.1）：置顶 = 永久记忆。
    # 底层 pinned 早已受保护（不归档/不丢弃/不合并/不计可回收），这里补 CLI 出口。
    if mem_cmd == "archive-prune":
        import memory as _mem_ap
        try:
            r = _mem_ap.archive_prune(
                min_age_days=getattr(args, "min_age_days", None),
                max_importance=getattr(args, "max_importance", None),
                dry_run=bool(getattr(args, "dry_run", False)))
        except (PermissionError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("ok"):
            print("清理失败：%s" % r.get("reason"), file=sys.stderr)
            return 1
        verb = "会清理" if r.get("dry_run") else "已清理"
        print(f"{verb} {r.get('pruned', 0)} 条（归档层原有 {r.get('total_archive', '?')} 条）")
        if r.get("dry_run"):
            print("  · 这是 dry-run，没写盘；去掉 --dry-run 才真清理")
        elif r.get("trash"):
            print(f"  · 已移入垃圾桶：{r.get('trash')}（可恢复，不是删除）")
        print("  · 判定：从未被访问 + 重要度<=阈值 + 够旧（默认 14 天），置顶不碰")
        return 0

    if mem_cmd == "demote":
        import memory as _mem_dm
        try:
            r = _mem_dm.demote_aged_layers(limit=int(getattr(args, "limit", 200)),
                                          dry_run=bool(getattr(args, "dry_run", False)))
        except (PermissionError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("demoted"):
            print("没有需要降级的长期记忆（强度都还够，或都还在保护名单里）。")
            return 0
        verb = "会降" if getattr(args, "dry_run", False) else "已降"
        # v6.41.35：阶梯化后不再是固定的"长期→短期"，按实际变化汇总
        from collections import Counter as _Counter
        _moves = _Counter(r.get("moves") or [])
        _desc = "、".join(f"{k}×{v}" for k, v in _moves.items()) or "逐级下台阶"
        print(f"{verb} {r['demoted']} 条（{_desc}）")
        for _id in r.get("ids") or []:
            print(f"  {_id}")
        print("\n  · 阶梯：长期(cortex) → 短期(hippo) → 淡忘(dust) → 归档(archive)")
        print("  · 每次只降一级：再被用到就会重新沉淀，用不到就继续往下")
        print("  · 每条留痕 layer_demoted_at/from/reason，可用 `memory show <id>` 查看")
        if getattr(args, "dry_run", False):
            print("  · 这是 dry-run，没写盘；去掉 --dry-run 才真降")
        return 0

    if mem_cmd in ("pin", "unpin"):
        import memory as _mem_pin
        try:
            # v6.41.30：pin 时把模式（review/permanent）传下去；unpin 不需要
            _pin_mode = None
            if mem_cmd == "pin":
                _pin_mode = "permanent" if getattr(args, "permanent", False) else "review"
            r = _mem_pin.bulk_memory_action([args.id], mem_cmd, value=_pin_mode)
        except (LookupError, PermissionError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("updated"):
            print(f"{args.id} 没有改动（可能 id 不存在，或本来就是"
                  f"{'置顶' if mem_cmd == 'pin' else '未置顶'}状态）。", file=sys.stderr)
            return 1
        if mem_cmd == "pin":
            if _pin_mode == "permanent":
                print(f"已置顶为【永久】记忆：{args.id}")
                print("  锁死：新证据不可推翻、不可 discard/淡忘/归档/合并。只有 `memory unpin` 能解。")
                print("  适合：约定、重大决定、用户明确要求长记的事。")
            else:
                print(f"已置顶（可复核）：{args.id}")
                print("  默认形态：不主动衰减，但**可被新证据推翻**——被取代时自动降级并留痕")
                print("  （pinned_downgraded_at/by）。想要钉死用 `--permanent`。")
                print("  取消用 `memory unpin " + str(args.id) + "`。")
        else:
            print(f"已取消永久置顶：{args.id}")
            print("  之后会按重要度/访问频率随时间自然衰减（仍可用 boost 拉回）。")
        return 0
    # 按 id 取整条记忆（索引法注入后取正文的正路；支持唯一前缀）
    if mem_cmd == "show":
        import memory as _mem
        r = _mem.fetch(args.id)
        if not r.get("ok"):
            print(f"[错误] {r.get('reason')}", file=sys.stderr)
            return 1
        m = r["memory"]
        if args.json:
            print(json.dumps(m, ensure_ascii=False, indent=2))
            return 0
        print(f"{m.get('id')}  [{m.get('layer')}] {m.get('kind')} "
              f"★{_num(m.get('importance'), 0.5) * 5:.0f}")
        if m.get("index"):
            print(f"  索引：{m['index']}")
        print(f"  {display_text(m)}")
        if m.get("tags"):
            print(f"  标签：{'、'.join(m['tags'])}")
        return 0

    # 六爻位体检（只读）：把六元特征映射到 64 格，用当位/得中/有应判结构
    if mem_cmd == "shape-audit":
        import shape_audit as _sa
        rep = _sa.audit(limit=args.limit)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if not rep.get("error") else 1
        print(_sa.render(rep))
        return 0

    # 软删除台账：purge 删掉的东西还能捞回来
    if mem_cmd == "trash-list":
        rows = trash_list(50)
        if not rows:
            print("软删除台账是空的（purge 时才会往里留底）。")
            return 0
        print(f"{len(rows)} 条留底（最近优先）：")
        for r in rows:
            layer = r.get("deleted_layer") or "?"
            print(f"- {r.get('id')} · {fmt_date(r.get('deleted_at'))} · [{layer}] "
                  f"{display_text(r)[:70]}")
        print("\n恢复：memory trash-restore <id>（回热层，可立即 recall）")
        return 0
    if mem_cmd == "trash-restore":
        try:
            r = trash_restore(args.id)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已恢复：{r['id']} → {r['layer']} 层（台账里这条已移除）")
        return 0
    # #34 物理删除：双重确认（dust 冷静期 7 天 + --confirm <id前8位>）
    if mem_cmd == "purge":
        # v3.52：同样先打影响面（令牌已由 --confirm 提供，视为已确认）
        safety.confirm_destructive(
            "物理删除记忆",
            [f"从 {HOME} 的归档层删除 {args.id} 的正文与索引",
             "关联边会被切断，操作不可恢复",
             "冷静期未满 7 天的归档会被拒绝（该判断在 memory.purge 内）"],
            assume_yes=True,
        )
        try:
            r = purge(args.id, args.confirm)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已物理删除：{args.id}（原在 {r['layer']} 层，关联边已切断）")
        print("  此操作不可恢复。")
        return 0
    # v3.02 #10：事实保质期复核——到期列出 / 用户确认后静音
    if mem_cmd == "review-list":
        due = due_for_review(50)
        if not due:
            print("没有到期待复核的记忆。")
            return 0
        print(f"{len(due)} 条到期待复核（最早优先）：")
        for m in due:
            print(f"- {m['id']} · {fmt_date(m.get('review_by'))} 到期 · "
                  f"[{m.get('layer')}] {display_text(m)[:80]}")
        print("用户确认仍有效：memory review-confirm <id>；已过时就重新 remember 覆盖。")
        return 0
    if mem_cmd == "review-confirm":
        try:
            m = mark_reviewed(args.id)
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已确认复核：{m['id']}（下次到期前不再提醒「待复核」）")
        print(f"  [{m.get('layer')}] {display_text(m)[:80]}")
        return 0
    # v3.02 #25：记忆哈希链完整性校验——只报告，不自动修复
    if mem_cmd == "integrity":
        import memory as _mem_mod
        r = _mem_mod.verify_integrity()
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        elif r["ok"]:
            print(f"完整性校验通过：{r['count']} 条记忆（热层+归档），哈希链完好。")
        else:
            print(f"完整性校验失败：第 {r['broken_pos']} 条（id={r['broken_at']}）处链断裂，"
                  f"共扫描 {r['count']} 条。可能被手工改动或中间条目被增删；只报告不修复，"
                  "请核对后从备份恢复或重建。", file=sys.stderr)
        return 0 if r["ok"] else 1
    print("用法：memory dust fold|unfold|revive <id> [--layer cortex|hippo] / "
          "memory boost <id> / memory diagnose / memory fix-links / memory integrity",
          file=sys.stderr)
    return 1


__all__ = ['_cmd_memory']
