# -*- coding: utf-8 -*-
"""灵枢 CLI · 人格与心智子命令实现（v6.32.10 从 cli.py 拆出，LS3-190 第 3b 步）。

搬移来源：cli.py 的 _cmd_persona、_cmd_emotion、_cmd_mind。
函数体**一字未改**——只搬位置；cli.py 末尾 `from cli_persona import *` 回灌，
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


def _cmd_persona(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    HOME = _dep_b("HOME")
    _locked = _dep_b("_locked")
    compile_persona = _dep_b("compile_persona")
    fmt_time = _dep_b("fmt_time")
    json = _dep_b("json")
    list_persona_snapshots = _dep_b("list_persona_snapshots")
    load_persona = _dep_b("load_persona")
    now_ts = _dep_b("now_ts")
    onboarding_state = _dep_b("onboarding_state")
    persona_brief = _dep_b("persona_brief")
    persona_drift = _dep_b("persona_drift")
    persona_history = _dep_b("persona_history")
    persona_interview = _dep_b("persona_interview")
    persona_restore = _dep_b("persona_restore")
    persona_rollback = _dep_b("persona_rollback")
    persona_self_author = _dep_b("persona_self_author")
    persona_snapshot = _dep_b("persona_snapshot")
    persona_snapshots = _dep_b("persona_snapshots")
    re = _dep_b("re")
    rollback_persona_snapshot = _dep_b("rollback_persona_snapshot")
    save_persona = _dep_b("save_persona")
    set_persona_field = _dep_b("set_persona_field")
    sys = _dep_b("sys")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    if args.action == "sync":
        p = compile_persona()
        print("人格档案已整理（保留原有设定）。")
        print(persona_brief(p))
        return 0
    if args.action == "self-model":
        import persona as _persona
        if args.add:
            # --add 是选项，内容落在第一个位置参数 pair 上（tail 是给 suggest 的）
            text = ((args.tail or args.pair) or "").strip()
            if not text:
                print("用法：persona self-model --add limitation \"内容\"", file=sys.stderr)
                return 1
            if args.pair and args.tail:
                print("内容只要一段：persona self-model --add limitation \"内容\"", file=sys.stderr)
                return 1
            r = _persona.self_model_add(args.add, text)
            if r.get("ok"):
                print(f"已记入「{r['bucket']}」（现存 {r['count']} 条）：{r['text']}")
            else:
                print(f"没记成：{r.get('error')}", file=sys.stderr)
                return 1
            return 0
        if getattr(args, "archive", False):
            # LS3-254：溢出归档读取入口（只读，不写 persona.json）
            rows = _persona.self_model_archive(
                getattr(args, "kind", None), getattr(args, "archive_max", 0) or 0)
            if not rows:
                print("归档里还没有条目（自认识溢出时才会自动搬进去）。")
                return 0
            print(f"溢出归档共 {len(rows)} 条（新→旧）：")
            for d in rows:
                ts = int(d.get("evicted_ts") or 0)
                ots = int(d.get("orig_ts") or 0)
                when = fmt_time(ts) if ts else "未知时间"
                extra = f"，原时间 {fmt_time(ots)}" if ots else ""
                print(f"  - [{d.get('bucket', '?')}] {d.get('text', '')}")
                print(f"      挤出 {when}{extra}，原因 {d.get('reason', '')}"
                      f"，文件 {d.get('_file', '')}")
            return 0
        sm = _persona.self_model_get()
        for label, key in (("擅长", "strengths"), ("短板", "limitations"), ("还没弄清", "uncertainties")):
            items = sm.get(key) or []
            print(f"{label}：" + ("；".join(items) if items else "（还没有）"))
        ab = sm.get("autobiography") or []
        print("自传片段（最近 5 条）：")
        if ab:
            for e in ab[:5]:
                ts = int(e.get("ts") or 0)
                print(f"  - [{fmt_time(ts) if ts else '未知时间'}] {e.get('text', '')}")
        else:
            print("  （还没有。做梦遇到成形时刻后会自动沉淀）")
        return 0
    if args.action == "path":
        print(HOME / "persona.json")
        return 0
    if args.action == "set":
        if not args.pair or "=" not in args.pair:
            print("用法：persona set traits.幽默=70", file=sys.stderr)
            return 1
        key, val = args.pair.split("=", 1)
        try:
            p = set_persona_field(key.strip(), val.strip())
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已设置 {key}，已写入演化历史。")
        print(persona_brief(p))
        return 0
    if args.action in ("lock", "unlock"):
        item = (args.pair or "").strip()
        if not item:
            print("用法：persona lock 名字", file=sys.stderr)
            return 1
        with _locked(HOME / "persona.json"):
            p = load_persona()
            locks = p.setdefault("locked", [])
            if args.action == "lock" and item not in locks:
                locks.append(item)
            if args.action == "unlock" and item in locks:
                locks.remove(item)
            p.setdefault("history", []).append({
                "ts": now_ts(), "field": "locked",
                "from": None, "to": item, "why": "用户要求" if args.action == "lock" else "解除锁定",
            })
            save_persona(p)
        print(f"{'已锁定' if args.action == 'lock' else '已解锁'}：{item}")
        return 0
    if args.action == "history":
        h = persona_history(getattr(args, "limit", 30) or 30)
        if args.json:
            print(json.dumps(h, ensure_ascii=False, indent=2))
        elif not h:
            print("还没有人格改动历史。")
        else:
            print(f"人格改动历史（最新在前，共 {len(h)} 条）：")
            print("  序号 = 从 1 起往前数；想撤销哪条就 persona rollback <序号>")
            for i, e in enumerate(h, 1):
                print(f"  {i}. {fmt_time(e.get('ts', 0))}  {e.get('field')}  "
                      f"{e.get('from') if e.get('from') is not None else '∅'} → "
                      f"{e.get('to') if e.get('to') is not None else '∅'}"
                      f"（{e.get('why', '')}）")
        return 0
    if args.action == "rollback":
        idx = None
        if args.pair:
            try:
                idx = int(args.pair.strip())
            except ValueError:
                print("序号得是数字：persona rollback <序号>", file=sys.stderr)
                return 1
        try:
            r = persona_rollback(idx)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已回滚 {r['field']}：{r['from'] if r['from'] is not None else '∅'} → "
              f"{r['to'] if r['to'] is not None else '∅'}（原来是「{r['why']}」）")
        if r.get("overwrote_later"):
            print("  注意：这个字段之后又被改过，本次回滚已把后来的改动一并覆盖。")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "snapshot":
        r = persona_snapshot(args.label)
        print(f"已给当前人格拍快照：{r['label']}（{fmt_time(r['ts'])}）")
        print(f"  文件：{r['path']}")
        print("以后人格跑偏，用 persona snapshots 找回来、persona restore <名字> 还原。")
        return 0
    if args.action == "snapshots":
        rows = persona_snapshots(getattr(args, "limit", 30) or 30)
        if not rows:
            print("还没有人格快照。先拍一张：persona snapshot --label \"调参前基准\"")
            return 0
        print(f"人格快照（最新在前，共 {len(rows)} 张）：")
        for i, r in enumerate(rows, 1):
            print(f"  {i}. {fmt_time(r['ts'])}  {r['label']}  [{r['name']}]")
        print("还原：persona restore <名字>")
        return 0
    if args.action == "auto-snapshots":
        # 自动快照（persona_snapshots.jsonl，P0-3a 体系）：每次改人格前自动落一份，
        # 与 persona snapshot（手动命名快照）并存。列表 + 按 version 回滚。
        rows = list_persona_snapshots(getattr(args, "limit", 50) or 50)
        if not rows:
            print("还没有自动快照。任何一次人格修改（面板/CLI/做梦）都会自动拍一张。")
            return 0
        print(f"自动快照（最新在前，共 {len(rows)} 张，存 persona_snapshots.jsonl）：")
        for r in rows:
            print(f"  v{r['version']}  {fmt_time(r['ts'])}  [{r['action']}]"
                  f"  {r.get('why') or r.get('source') or ''}")
        print("回滚：persona auto-rollback <版本号>")
        return 0
    if args.action == "auto-rollback":
        try:
            ver = int(args.pair or 0)
        except ValueError:
            print("用法：persona auto-rollback <版本号>（用 persona auto-snapshots 看版本）", file=sys.stderr)
            return 1
        p = rollback_persona_snapshot(ver)
        if p is None:
            print(f"没找到版本 v{ver} 的快照，或当前只读。", file=sys.stderr)
            return 1
        print(f"已按自动快照 v{ver} 回滚人格（回滚前的状态也已另存快照）。")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "restore":
        if not args.pair:
            print("用法：persona restore <快照名字>（用 persona snapshots 看名字）", file=sys.stderr)
            return 1
        try:
            r = persona_restore(args.pair)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已从快照恢复人格：{r['label']}（{fmt_time(r['ts'])}）")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "check":
        import persona as _persona
        r = _persona.persona_check()
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            for item in r["fails"]:
                print(f"  [FAIL] {item}")
            for item in r["warns"]:
                print(f"  [WARN] {item}")
            for item in r["info"]:
                print(f"  [INFO] {item}")
            if not (r["fails"] or r["warns"] or r["info"]):
                print("  一切正常。")
            verdict = "FAIL" if r["fails"] else ("WARN" if r["warns"] else "PASS")
            print(f"persona check：{verdict}（FAIL {len(r['fails'])} / WARN {len(r['warns'])}）")
        return 1 if r["fails"] else 0
    if args.action == "drift":
        d = persona_drift(getattr(args, "days", 7) or 7)
        if args.json:
            print(json.dumps(d, ensure_ascii=False, indent=2))
            return 0
        if not d["baseline"]:
            print("还没有快照做基准。先拍一张：persona snapshot --label \"基准\"")
        else:
            print(f"对比基准快照：{d['baseline']}（{fmt_time(d['baseline_ts'])}）")
        if not d["changes"] and not d["ai_changes"]:
            print("没有检测到人格漂移。")
        print(f"稳定度分：{d.get('stability', 100)}/100（100=纹丝未动；AI 改动与稳定特征变化都会扣分）")
        if not d["changes"] and not d["ai_changes"]:
            return 0
        if d["changes"]:
            print(f"结构变化 {len(d['changes'])} 处：")
            for c in d["changes"]:
                print(f"  · {c['section']}.{c['key']}：{c['from']} → {c['to']}")
        if d["ai_changes"]:
            print(f"最近 {getattr(args, 'days', 7) or 7} 天 AI 改人格 {len(d['ai_changes'])} 次：")
            for h in d["ai_changes"]:
                src = f"（来源 {h['source']}）" if h.get("source") else ""
                print(f"  · {fmt_time(h['ts'])}  {h['field']}：{h['from']} → {h['to']}"
                      f"（{h['why']}{src}）")
        if d["alert"]:
            print(" ⚠ 漂移偏大：确认这些变化是不是你想要的；不是就 persona rollback 或 persona restore 快照。")
        return 0
    if args.action == "suggest":
        # 画像候选：list / adopt <序号> / discard <序号>
        sub_action = (args.pair or "list").strip().lower()
        import persona as _persona
        if sub_action == "list":
            rows = _persona.persona_suggest_list()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            if not rows:
                print("没有待确认的画像候选。手动归纳一轮：persona suggest scan")
                return 0
            print(f"待确认画像候选 {len(rows)} 条（采纳：persona suggest adopt <序号>；忽略：discard <序号>）：")
            for i, r in enumerate(rows, 1):
                src = "、".join(r.get("source_ids") or []) or "无来源"
                print(f"  {i}. [{r.get('field')}] {r.get('text', '')}"
                      f"（来自 {src}）")
            return 0
        if sub_action in ("scan",):
            added = _persona.persona_suggest_scan(getattr(args, "days", 3) or 3)
            print(f"本轮归纳出 {len(added)} 条新候选（已带证据链，进待确认池）。"
                  "用 persona suggest list 查看。")
            return 0
        if sub_action in ("adopt", "discard"):
            idx = getattr(args, "index", None) or getattr(args, "tail", None) or 0
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = 0
            if not idx:
                print("用法：persona suggest adopt <序号> / persona suggest discard <序号>（先 list 看序号）",
                      file=sys.stderr)
                return 1
            try:
                r = (_persona.persona_suggest_adopt(idx) if sub_action == "adopt"
                     else _persona.persona_suggest_discard(idx))
            except (ValueError, PermissionError) as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"已{'采纳' if sub_action == 'adopt' else '忽略'}：[{r.get('field')}] {r.get('text', '')}"
                  + ("（已写进人格，带来源证据）" if sub_action == "adopt" else "（不写人格，留痕可追溯）"))
            return 0
        print("用法：persona suggest [list|scan|adopt <序号>|discard <序号>]", file=sys.stderr)
        return 1
    if args.action == "audit":
        import persona as _persona
        r = _persona.persona_audit(getattr(args, "days", 30) or 30)
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        print(f"人格变更审计链（最近 {r['days']} 天，共 {r['total']} 条）：")
        for h in r["timeline"][:30]:
            ev = "、".join(str(x) for x in (h.get("evidence") or [])[:3]) or "无证据记录"
            print(f"  · {fmt_time(h.get('ts'))} [{h.get('source') or '?'}] {h.get('field')}: "
                  f"{h.get('from')} → {h.get('to')}  触发：{h.get('why') or '-'}  证据：{ev}")
        if not r["timeline"]:
            print("  该时段内没有人格变更。")
        return 0
    if args.action == "viewed":
        import memory as _memory
        _memory.mark_persona_changes_viewed()
        print("人格变动提示已标记为已读（概览「人格有变动」卡关闭）。")
        return 0
    if args.action == "interview":
        # P3-16 首次体验：--quick 走"最小画像"直达路径。
        # 原来初识要两条命令（interview → self）+ 一串可选问题，新用户容易卡在半路，
        # 而 onboarding.completed=false 时注入包会一直催"初识还没完成"。
        # quick 只收名字 + 最多 3 个 traits，其余全部跳过，一条命令标完成。
        if getattr(args, "quick", False):
            _traits = (args.traits or "").strip()
            _pairs = [x for x in re.split(r"[、,，;；]+", _traits) if x.strip()]
            if len(_pairs) > 3:
                print(f"[提示] --quick 只取前 3 个 traits（收到 {len(_pairs)} 个，其余请稍后 "
                      f"`persona set traits.xxx=70` 补）", file=sys.stderr)
                _traits = "、".join(_pairs[:3])
            _name = (args.name or "").strip()
            if not _name:
                # 不逼用户起名：先给一个可改的占位名，注入不再被"未完成"卡住
                _name = "灵枢"
                print(f"[提示] 没给名字，先用占位名「{_name}」；想改："
                      f"`python scripts/brain.py persona set identity.名字=<你的名字>`")
            persona_interview(_name, _traits, "", "", args.callme, "", False)
            p = persona_self_author("", "", "", "", "", "", "", "", "", "")
            st = onboarding_state()
            print("初识完成（最小画像）：")
            print(f"  名字：{_name}")
            print(f"  性格：{_traits or '（未填，之后可用 persona set traits.xxx=70 补）'}")
            print(f"  阶段：{st.get('stage')}（completed={st.get('completed')}）")
            print("\n其余都可跳过，想补再补：")
            print("  说话方式  python scripts/brain.py persona set style=简洁")
            print("  喜好讨厌  python scripts/brain.py persona self --likes \"...\" --dislikes \"...\"")
            print("  称呼      python scripts/brain.py persona set identity.称呼你=小明")
            return 0
        p = persona_interview(args.name, args.traits, args.style, args.values,
                              args.callme, args.self_name, args.unsure)
        if args.unsure or not (args.name or "").strip():
            print("已记下：用户不知道自己想要什么名字/性格，这部分由你自己决定。")
        else:
            print("已记下用户给你的名字与性格。")
        print(persona_brief(p))
        print("\n现在轮到你自己：名字/性格没定的自己定，再写喜欢、讨厌、想养成的习惯。")
        print('  python scripts/brain.py persona self --name "..." --traits "..." --likes "..." --dislikes "..." --habits "..."')
        return 0
    if args.action == "self":
        p = persona_self_author(args.name, args.traits, args.likes, args.dislikes,
                                args.habits, args.insights, args.style, args.values,
                                args.callme, args.self_name)
        print("初识完成：名字、性格与喜好都是你自己定下的，已进入演化历史。")
        print(persona_brief(p))
        return 0
    if args.action == "onboarding":
        st = onboarding_state()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            stage = st["stage"]
            print(f"初识阶段：{stage}")
            if stage == "done":
                print(f"已完成。名字：{st['name'] or '（未命名）'}")
            elif stage == "awaiting_self":
                print("用户已回答（或说了不知道）。下一步：名字/性格没定的自己定，再写喜欢/讨厌/习惯。")
            else:
                print("还没问用户。要问两件事：希望你叫什么名字？性格是什么样的？用户不知道就自己定。")
        return 0
    p = load_persona()
    if args.json:
        print(json.dumps(p, ensure_ascii=False, indent=2))
    else:
        print(persona_brief(p))
        print(f"\n人格档案：{HOME / 'persona.json'}")
    return 0


def _cmd_emotion(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    DESIRES = _dep_b("DESIRES")
    EMOTION_GROUPS = _dep_b("EMOTION_GROUPS")
    desire_low = _dep_b("desire_low")
    desire_satisfy = _dep_b("desire_satisfy")
    desire_state = _dep_b("desire_state")
    desire_effective = _dep_b("desire_effective")
    emotion_arc = _dep_b("emotion_arc")
    emotion_cfg = _dep_b("emotion_cfg")
    emotion_consistency_check = _dep_b("emotion_consistency_check")
    emotion_cool = _dep_b("emotion_cool")
    emotion_delete = _dep_b("emotion_delete")
    emotion_evaluate = _dep_b("emotion_evaluate")
    emotion_events = _dep_b("emotion_events")
    emotion_mirror = _dep_b("emotion_mirror")
    emotion_modify = _dep_b("emotion_modify")
    feel = _dep_b("feel")
    fmt_time = _dep_b("fmt_time")
    mood_now = _dep_b("mood_now")
    rationality = _dep_b("rationality")
    save_emotion_cfg = _dep_b("save_emotion_cfg")
    sys = _dep_b("sys")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    if args.action == "evaluate":
        if not args.emotion:
            print("用法：emotion evaluate \"用户骂我了\" --polarity auto --intensity 0.8", file=sys.stderr)
            return 1
        r = emotion_evaluate(args.emotion, args.polarity,
                             args.intensity if args.intensity is not None else 0.6,
                             why=args.why, about=args.about)
        ra = r["rationality"]
        print(f"事件：{r['event']}")
        print(f"评价：{r['polarity']} · 分量 {r['importance']:.0%} → 情绪「{r['emotion']}」"
              f"（{r['record']['intensity']:.0%}）")
        print(f"理智：{ra['base']} → {ra['effective']}（被情绪压住 {ra['suppress']}% · {r['suppressed_state']}）")
        if r["decision"] == "user":
            print(f"【重大】{r['advice'] or '这件事的分量够重：取舍留给用户决定，我只如实表达感受。'}")
        else:
            print("（分量尚轻，我可以自己把握语气与分寸。）")
        if r["record"].get("suppressed_by"):
            print(f"（这条情绪被情感设置抑制过：{r['record']['suppressed_by']}）")
        return 0
    if args.action == "mirror":
        if not args.emotion:
            print("用法：emotion mirror \"用户很难过\" [--intensity 0.6]", file=sys.stderr)
            return 1
        r = emotion_mirror(args.emotion,
                           args.intensity if args.intensity is not None else 0.5)
        print(r["note"])
        if r.get("mirrored"):
            print(f"  记进情绪流：{r['mirrored']['emotion']}（{r['mirrored']['intensity']:.0%}）")
        print(f"  此刻心情：{r['mood']['label']}（valence {r['mood']['valence']:+.2f}）")
        return 0
    if args.action == "config":
        updates = {}
        if args.empathy:
            updates["empathy"] = {"level": args.empathy}
        if args.gain is not None:
            updates["empathy"] = dict(updates.get("empathy", {}), gain=max(0.0, min(1.0, args.gain)))
        if args.max_intensity is not None:
            updates["empathy"] = dict(updates.get("empathy", {}), max_intensity=max(0.0, min(1.0, args.max_intensity)))
        if args.suppress:
            updates["suppressed"] = [s for s in args.suppress.split(",") if s.strip()]
        if args.notes:
            updates["notes"] = args.notes
        if not updates:
            cfg = emotion_cfg()
            emp = cfg.get("empathy", {})
            print("情感设置：")
            print(f"  共情：{emp.get('level', 'mirror')}（跟进比例 {emp.get('gain', 0.5)}，上限 {emp.get('max_intensity', 0.8)}）")
            print(f"  抑制的情绪：{'、'.join(cfg.get('suppressed', [])) or '无'}")
            print(f"  备注：{cfg.get('notes') or '无'}")
            print("  改：emotion config --empathy mild --gain 0.3 --suppress 嫉妒,愤怒 --notes \"别太夸张\"")
            return 0
        cfg = save_emotion_cfg(updates)
        emp = cfg.get("empathy", {})
        print("已更新情感设置：")
        print(f"  共情：{emp.get('level', 'mirror')}（跟进比例 {emp.get('gain', 0.5)}，上限 {emp.get('max_intensity', 0.8)}）")
        print(f"  抑制的情绪：{'、'.join(cfg.get('suppressed', [])) or '无'}")
        print(f"  备注：{cfg.get('notes') or '无'}")
        return 0
    if args.action == "feel":
        if not args.emotion:
            print("用法：emotion feel 开心 --intensity 0.7 --why \"用户夸我了\"", file=sys.stderr)
            return 1
        ev = feel(args.emotion,
                  args.intensity if args.intensity is not None else 0.6,
                  why=args.why, about=args.about,
                  decay_hours=args.decay_hours)
        m = mood_now()
        print(f"记下：{ev['emotion']}（强度 {ev['intensity']:.0%}）"
              + (f"，因为{ev['why']}" if ev["why"] else ""))
        if ev.get("resonance") == "amplified":
            print("  情绪传染：和此刻的心情同向，被共振放大了一点")
        elif ev.get("resonance") == "damped":
            print("  心情惯性：跟此刻的心情拧着劲，被往回拽了一点")
        if ev.get("habituation"):
            print(f"  习惯化：同一件事在最近 12 小时已是第 {ev['habituation'] + 1} 次出现，反应淡了一点")
        print(f"此刻心情：{m['label']}，valence {m['valence']:+.2f} / arousal {m['arousal']:.2f}，"
              f"强度 {m['intensity']:.0%}")
        if m["active"]:
            print("  还在起作用：" + "、".join(f"{x['emotion']}({x['weight']:.0%})" for x in m["active"]))
        return 0
    if args.action == "arc":
        a = emotion_arc(args.days)
        if a["count"] == 0:
            print(a["summary"])
            return 0
        print(f"最近 {a['days']} 天 · {a['count']} 次情绪波动 · {a['tone']}")
        print("  出现最多：" + "、".join(f"{x['emotion']}×{x['times']}" for x in a["top"]))
        print(f"  平均 valence {a['avg_valence']:+.2f}")
        pk, en = a.get("peak") or {}, a.get("end") or {}
        if pk.get("emotion"):
            print(f"  印象最深（峰）：{pk['emotion']}，强度 {float(pk.get('intensity', 0)):.0%}"
                  + (f"，因为{pk['why']}" if pk.get("why") else ""))
        if en.get("emotion"):
            print(f"  最近一次（终）：{en['emotion']}"
                  + (f"，因为{en['why']}" if en.get("why") else ""))
        print(f"  （{a['first']} ~ {a['last']}）")
        return 0
    if args.action == "list":
        # v3.61：`emotion list` 只打词表，不吃 --days。原来静默忽略，排障时容易
        # 误以为"最近没有情绪事件"（台账已知问题 #15）。这里给一句明确提示，
        # 并把用户真正想看的事件按 events 的同一口径打出来。
        if "--days" in sys.argv:
            print("[提示] `emotion list` 是七情六欲词表，不接受 --days；"
                  "查询最近事件请用 `emotion events --days N`。下面按 events 输出：\n")
            rows = emotion_events()
            if not rows:
                print("还没有情绪事件。")
                return 0
            print(f"情绪事件流（最新在前，共 {len(rows)} 条；id 用于 adjust / del，防并发错位）：")
            for i, ev in enumerate(rows[:30], 1):
                why = f"，因为{ev['why']}" if ev.get("why") else ""
                about = f"（关于{ev['about']}）" if ev.get("about") else ""
                mark = " ·已微调" if ev.get("adjusted") else (" ·已冷却" if ev.get("cooled_at") else "")
                eid = f" [id={ev['id']}]" if ev.get("id") else ""
                print(f"  {i}. {fmt_time(ev.get('ts', 0))}  {ev.get('emotion')}"
                      f"（强度 {float(ev.get('intensity', 0)):.0%}）{why}{about}{mark}{eid}")
            return 0
        print("七情六欲 · 可选情绪（归类如下）：")
        for g, names in EMOTION_GROUPS.items():
            print(f"  【{g}】{'、'.join(names)}")
        print("\n六欲（底层需要，会随时间变淡，被满足才回升）：")
        for name, hint in DESIRES.items():
            print(f"  · {name}：{hint}")
        print("\n用法：emotion feel 难过 --why \"...\"  /  emotion desire 连接欲 --amount 20")
        return 0
    if args.action == "desire":
        # v6.41.4：默认用「有效值」（情绪派生修正 + 马斯洛抑制），
        # config.desire_maslow_enabled=false 时退回原始存储值。
        # 判断开关用 emotion._cfg（cli_persona 是拆分模块，走 _dep_b 延迟解析防成环）。
        _cfg_fn = _dep_b("_cfg")
        _use_eff = True
        try:
            _use_eff = bool(_cfg_fn("desire_maslow_enabled", True))
        except Exception:
            pass
        ds = desire_effective() if _use_eff else desire_state()
        if not args.emotion:
            # 马斯洛压制标记：有效值明显低于存储值 = 被低层未满足压制
            _base = desire_state()
            for name, lvl in ds.items():
                mark = "↓" if lvl < 35 else ("↑" if lvl >= 75 else "·")
                sup = " ⛔压" if (name != "安全欲" and _use_eff
                                  and lvl < _base.get(name, 50) - 5) else ""
                print(f"  {mark} {name}：{lvl:.0f}  {DESIRES[name]}{sup}")
            low = desire_low()
            if low:
                low_names = "、".join(f"{x['desire']}({x['level']:.0f})" for x in low)
                print(f"\n  长期没被满足：{low_names}")
            print("  满足一笔：python scripts/brain.py emotion desire 连接欲 --amount 20")
            return 0
        try:
            r = desire_satisfy(args.emotion, args.amount)
        except PermissionError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(f"满足 {r['satisfied']} +{r['amount']}：现在是 {r['desires'][r['satisfied']]:.0f}/100")
        return 0
    if args.action == "events":
        rows = emotion_events()
        if not rows:
            print("还没有情绪事件。")
            return 0
        print(f"情绪事件流（最新在前，共 {len(rows)} 条；id 用于 adjust / del，防并发错位）：")
        for i, ev in enumerate(rows[:30], 1):
            why = f"，因为{ev['why']}" if ev.get("why") else ""
            about = f"（关于{ev['about']}）" if ev.get("about") else ""
            mark = " ·已微调" if ev.get("adjusted") else (" ·已冷却" if ev.get("cooled_at") else "")
            eid = f" [id={ev['id']}]" if ev.get("id") else ""
            print(f"  {i}. {fmt_time(ev.get('ts', 0))}  {ev.get('emotion')}"
                  f"（强度 {float(ev.get('intensity', 0)):.0%}）{why}{about}{mark}{eid}")
        print("\n判错了不用整条删：emotion adjust e1730… --intensity 0.3 --emotion-name 委屈 --why \"其实还好\"（id 稳定，推荐；序号仍兼容）")
        return 0
    if args.action == "adjust":
        if not args.emotion:
            print("用法：emotion adjust <事件id或序号> [--intensity 0.3] [--emotion-name 委屈] [--why \"其实还好\"]", file=sys.stderr)
            return 1
        ref = args.emotion.strip()
        if not (ref.startswith("e") and len(ref) > 1):
            try:
                ref = int(ref)
            except ValueError:
                print("事件定位得是 id（e 开头）或序号（数字）：emotion adjust <id|序号>", file=sys.stderr)
                return 1
        if (args.intensity is None and not args.emotion_name and not args.why
                and not args.about and args.decay_hours is None):
            print("至少要改一项：--intensity / --emotion-name / --why / --about / --decay-hours", file=sys.stderr)
            return 1
        try:
            r = emotion_modify(ref, emotion=args.emotion_name,
                               intensity=args.intensity,
                               why=args.why or None, about=args.about or None,
                               decay_hours=args.decay_hours)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        ev = r["event"]
        label = ev.get("id") or f"第 {ref} 条"
        print(f"已微调 {label}：{ev.get('emotion')}（强度 {float(ev.get('intensity', 0)):.0%}）")
        if r["changed"]:
            print("  改了：" + "、".join(r["changed"].keys()))
        return 0
    if args.action == "del":
        if not args.emotion:
            print("用法：emotion del <事件id或序号>（先 emotion events 看事件 id）", file=sys.stderr)
            return 1
        ref = args.emotion.strip()
        if not (ref.startswith("e") and len(ref) > 1):
            try:
                ref = int(ref)
            except ValueError:
                print("事件定位得是 id（e 开头）或序号（数字）：emotion del <id|序号>", file=sys.stderr)
                return 1
        try:
            r = emotion_delete(ref)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        label = r["deleted"].get("id") or "该条"
        print(f"已删除 {label}：{r['deleted'].get('emotion')}；还剩 {r['remaining']} 条。")
        return 0
    if args.action == "cool":
        try:
            r = emotion_cool()
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已冷却 {r['cooled']} 条情绪余波。此刻心情：{r['mood']}（强度 {r['intensity']:.0%}）。")
        print("刚聊完情绪化话题要写代码 / 做正事前，先来这一步，旧情绪就不再干扰工作会话。")
        return 0
    if args.action == "check":
        if not args.emotion:
            print("用法：emotion check \"<你刚发的回复>\" —— 把内部情绪状态和回复语气做一致性核对",
                  file=sys.stderr)
            return 1
        r = emotion_consistency_check(args.emotion)
        print(f"此刻内部情绪：{r['mood_label']}（valence {r['mood_valence']:+.2f}，强度 {r['mood_intensity']:.0%}）")
        print(f"回复语气极性：{r['reply_valence']:+.2f}")
        if r["alert"]:
            print(f"[一致性告警] {r['reason']}")
            print("建议：要么先处理内部情绪（emotion cool / feel 说清楚），要么把回复语气拉回与情绪一致，别让字面与状态拧着。")
        else:
            print("未见明显背离：内部情绪与回复语气基本一致。")
        return 0
    m = mood_now()
    grp = f" · 七情[{m['category']}]" if m.get("groups") else ""
    print(f"此刻心情：{m['label']}（valence {m['valence']:+.2f}，arousal {m['arousal']:.2f}，"
          f"强度 {m['intensity']:.0%}{grp}）"
          + (" · 情绪上头" if m.get("storm") else "")
          + (" · 悲喜交加" if m.get("complex") else ""))
    if not m["active"]:
        print("  情绪已散去，现在是中性状态。")
    else:
        print("  还在起作用：")
        for x in m["active"]:
            why = f"，因为{x['why']}" if x.get("why") else ""
            print(f"    · [{x['group']}] {x['emotion']}（{x['weight']:.0%}）{why}")
    ra = rationality()
    if ra["storm"] or ra["suppress"] >= 10:
        print(f"  理智：{ra['base']} → {ra['effective']}（被情绪压住 {ra['suppress']}%）。"
              "涉及大事时把决定权留给用户。")
    low = desire_low()
    if low:
        print("  欲望在喊："
              + "、".join(f"{x['desire']}({x['level']:.0f})" for x in low))
    print("  记一笔：python scripts/brain.py emotion feel 开心 --why \"...\"")
    print("  自动评价：python scripts/brain.py emotion evaluate \"事件\" --polarity auto")
    print("  共情：python scripts/brain.py emotion mirror \"用户的情绪\"")
    print("  情感设置：python scripts/brain.py emotion config --empathy mild")
    print("  看全表：python scripts/brain.py emotion list")
    return 0


def _cmd_mind(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    DRIVE_KEYS = _dep_b("DRIVE_KEYS")
    mind_set = _dep_b("mind_set")
    mind_state = _dep_b("mind_state")
    mind_tune = _dep_b("mind_tune")
    mind_weigh = _dep_b("mind_weigh")
    sys = _dep_b("sys")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""

    # LS4（6.10.1）：心理学账本查询子命令
    _act = getattr(args, "action", None) or ""
    if _act == "debt":
        import emotion as _emo
        _st = _emo.emotion_debt_update()
        print("情绪债等级: {}（连续负向 {} 天，均值 {}）".format(
            _st.get("debt_level"), _st.get("days_negative"), _st.get("valence_avg")))
        if _st.get("items"):
            print("未填的欲: " + "、".join(_st["items"]))
        _ln = _emo.emotion_debt_line()
        print(("注入文案: " + _ln) if _ln else "当前没有欠债。")
        return 0
    if _act == "curiosity":
        import persona as _p3
        _s = _p3.curiosity_score()
        _hr = _s["hit_rate"] if _s["hit_rate"] is not None else "—"
        print("好奇心账本（近 14 天）：共 {} 次，已结算 {}，命中率 {}".format(
            _s["total"], _s["settled"], _hr))
        print("  有收获 {} / 白追 {} / 帮倒忙 {}".format(
            _s["positive"], _s["zero"], _s["negative"]))
        _br = _p3.curiosity_brake()
        if int(_br.get("level") or 0):
            import time as _t
            _h = max(0, int((_br["until"] - _t.time()) / 3600))
            print("  当前熔断 level={}（{}），{}h 后解除".format(
                _br["level"], _br.get("why") or "", _h))
        else:
            print("  好奇心未熔断。")
        return 0
    if _act == "paralysis":
        import persona as _p4
        _topic = " ".join(getattr(args, "text", []) or []).strip()
        _r = _p4.paralysis_check(_topic)
        print(_r.get("line") or "近 24h 权衡 {} 次（未达 3 次阈值，正常）".format(_r["count"]))
        return 0
    if _act == "cxmark":
        import persona as _p5
        _ctx = " ".join(getattr(args, "text", []) or []).strip() or "（未记录上下文）"
        _row = _p5.curiosity_mark(_ctx, "ask")
        print("已记一次好奇：{}（结算：mind cxsettle {} <收益>）".format(_row["rid"], _row["rid"]))
        return 0
    if _act == "cxsettle":
        import persona as _p6
        _args = list(getattr(args, "text", []) or [])
        if len(_args) < 2:
            print("用法：mind cxsettle <rid> <收益整数>（>0 有收获 / 0 白追 / <0 添乱）",
                  file=sys.stderr)
            return 1
        try:
            _g = int(_args[1])
        except ValueError:
            print("收益要是整数", file=sys.stderr)
            return 1
        _r = _p6.curiosity_settle(_args[0], _g)
        print("结算{}：{} = {}".format("成功" if _r["ok"] else "失败", _args[0], _g))
        return 0
    if _act == "cooldown":
        import emotion as _em
        _r = _em.hijack_cooldown()
        print(_r.get("line") or "当前不在情绪冷却窗里。")
        return 0
    if _act == "compound":
        import emotion as _em2
        _c = _em2.compound_mood()
        print("当前心情：" + (_c.get("compound") or "—"))
        return 0
    if _act == "quality":
        import emotion as _em3
        _q = _em3.desire_quality()
        if _q.get("note"):
            print(_q["note"])
        else:
            print("深度记忆 {} / 浅层 {}，占比 {}".format(
                _q.get("deep", 0), _q.get("shallow", 0), _q.get("deep_ratio", "—")))
        return 0
    if _act == "overload":
        import persona as _po
        _o = _po.overload_check()
        print(_o.get("line") or "当前 {} 件未收敛（未达阈值）".format(_o["count"]))
        return 0
    if _act == "gap":
        import persona as _pg
        _args = list(getattr(args, "text", []) or [])
        if _args and _args[0] == "report":
            _r = _pg.knowledge_gap_report()
            print("有效缺口 {} / 盲区 {} / 共 {}".format(
                _r["valid_gap"], _r["known_miss"], _r["total"]))
            if _r.get("hint"):
                print("  " + _r["hint"])
            return 0
        if not _args:
            print("用法：mind gap <主题> [--known]  或  mind gap report", file=sys.stderr)
            return 1
        _known = "--known" in _args
        _topic = " ".join(a for a in _args if not a.startswith("--"))
        _pg.knowledge_gap_mark(_topic, known=_known)
        print("已记录{}：{}".format("盲区" if _known else "有效缺口", _topic))
        return 0
    if _act == "intuition":
        import persona as _pi
        _args = list(getattr(args, "text", []) or [])
        if len(_args) < 3:
            print("用法：mind intuition <主题> <做过次数> <成功率0-1>", file=sys.stderr)
            return 1
        try:
            _h = int(_args[1]); _sr = float(_args[2])
        except ValueError:
            print("次数要整数、成功率要小数（如 0.85）", file=sys.stderr)
            return 1
        _r = _pi.intuition_gate(_args[0], _h, _sr)
        print(_r.get("line") or "未达直觉通道门槛（需 ≥5 次且成功率 ≥80%）。")
        return 0
    if _act == "brake":
        import persona as _p7
        _args = list(getattr(args, "text", []) or [])
        if _args and _args[0] == "clear":
            _p7.curiosity_brake_clear()
            print("好奇心熔断已解除")
            return 0
        _lv = 1
        try:
            if _args:
                _lv = max(1, min(2, int(_args[0])))
        except ValueError:
            pass
        _st = _p7.curiosity_brake_set(_lv, 4.0, "命令行手动设置")
        print("好奇心熔断已设为 level={}（4h 自动解除）".format(_st["level"]))
        return 0
    if args.action == "set":
        dr = mind_set(args.curiosity, args.reason, why="手动设定")
        print("已设定：" + " / ".join(
            f"{'好奇心' if k == 'curiosity' else '理智'} {dr.get(k, '未成形')}" for k in DRIVE_KEYS))
        return 0
    if args.action == "tune":
        if args.curiosity is None and args.reason is None:
            print("用法：mind tune --curiosity +5 --reason -3 --why \"用户嫌我啰嗦\"", file=sys.stderr)
            return 1
        dr = mind_tune(args.curiosity or 0, args.reason or 0, why=args.why)
        print("已按用户态度调整：" + " / ".join(
            f"{'好奇心' if k == 'curiosity' else '理智'} {dr.get(k, '未成形')}" for k in DRIVE_KEYS))
        print(f"  原因：{args.why}")
        return 0
    if args.action == "weigh":
        if not args.topic:
            print("用法：mind weigh \"这件事\" --benefit 7 --cost 3 --confidence 0.6", file=sys.stderr)
            return 1
        r = mind_weigh(args.topic, args.benefit, args.cost, args.confidence, args.urgency)
        print(f"事项：{r['topic']}")
        print(f"  好处 {r['benefit']:g} × 把握 {r['confidence']:.0%}，坏处/代价 {r['cost']:g}")
        print(f"  净收益 {r['net']:+.1f}，收益代价比 {r['ratio']:.1f}")
        cur = r["curiosity"] if r["curiosity"] is not None else "未成形"
        rea = r["reason"] if r["reason"] is not None else "未成形"
        print(f"  理智 {rea} / 好奇心 {cur} → 深度：{r['depth']}")
        print(f"  结论：{r['verdict']}")
        for line in r["reasoning"]:
            print(f"  - {line}")
        return 0
    dr = mind_state()
    if dr["formed"]:
        print("好奇心 {} / 理智 {}".format(
            dr["curiosity"] if dr["curiosity"] is not None else "未成形",
            dr["reason"] if dr["reason"] is not None else "未成形"))
    else:
        print("好奇心和理智还没有数值——它们由用户的态度长出来，不是出厂设定。")
    print("理智先算收益与代价，决定值不值得深想；好奇心只在值得时点火。")
    print("  python scripts/brain.py mind weigh \"这件事\" --benefit 7 --cost 3")
    print("  python scripts/brain.py mind tune --curiosity +5 --reason -3 --why \"用户嫌我啰嗦\"")
    return 0


__all__ = ['_cmd_persona', '_cmd_emotion', '_cmd_mind']
