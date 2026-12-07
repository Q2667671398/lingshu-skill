# -*- coding: utf-8 -*-
"""v5.34 APP 实时上下文：直接读宿主会话 JSONL（本地不入库）。

覆盖：目录名编码、撕裂末行容忍、按 id 去重、折叠建议、真实 analyze。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable
SCRIPTS = ROOT / "scripts"


def _run(code: str, home: str) -> str:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(SCRIPTS)
              + "import app_context\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=120)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:600])
    return r.stdout.decode("utf-8-sig", errors="replace")


def _write_session(path: pathlib.Path, events: list[dict], torn_tail: bool = False) -> None:
    import zstandard
    body = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
    if torn_tail:
        body += '{"type": "user/message", "seq": 999, "data": {"mess'  # 撕裂的半行
    path.parent.mkdir(parents=True, exist_ok=True)
    cctx = zstandard.ZstdCompressor()
    path.write_bytes(cctx.compress(body.encode("utf-8")))


def test_session_dir_name_encoding():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    out = _run("print(app_context.session_dir_name(r'E:\\<用户名>\\文档\\程序'))", home)
    got = out.strip().splitlines()[-1]
    # 非 ASCII 按码点逐字编码（用 ~7528、户 ~6237、名 ~540D）；ASCII 的 <> 折成 -
    assert got == "--E--~7528~6237~540D--~6587~6863-~7A0B~5E8F--", got


def test_read_tolerates_torn_tail_and_dedupes():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "s.v4.jsonl.zstd"
    uid = "u1"
    msg = {"content": [{"type": "text", "text": "hi"}], "role": "user", "id": uid}
    events = [
        {"type": "session", "id": "session-x", "cwd": "C:\\x", "agentPreset": "standard"},
        {"type": "user/message", "seq": 1, "data": {"message": msg}, "surfaceOp": "append"},
        # 同一个 id 又从 inbox/spliced 出现 → 应去重成 1 条
        {"type": "agent/inbox/spliced", "seq": 2, "data": {"inserted": [msg]}},
        {"type": "assistant/message", "seq": 3,
         "data": {"message": {"role": "assistant", "id": "a1",
                              "content": [{"type": "text", "text": "yo"}]}}},
    ]
    _write_session(f, events, torn_tail=True)
    code = ("import json;p=r'%s';ev=app_context.read_events(__import__('pathlib').Path(p));"
            "ms=app_context.reconstruct_messages(ev);"
            "print(json.dumps({'events':len(ev),'msgs':[m['id'] for m in ms]}))" % f)
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["events"] == 4  # 撕裂末行被丢弃
    assert d["msgs"] == ["u1", "a1"], d


def test_plan_ranges_needs_contiguous_text():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    msgs = [{"seq": i, "id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant",
             "chars": 10, "tool_call_id": ""} for i in range(12)]
    code = ("import json;ms=%s;print(json.dumps(app_context.plan_ranges(ms)))"
            % json.dumps(msgs))
    plan = json.loads(_run(code, home).strip().splitlines()[-1])
    # 12 条，KEEP_RECENT=6 → 只考虑前 6 条，连续纯文本 6 条 >= 4 → 一段
    assert len(plan) == 1 and plan[0]["messages"] == 6, plan


def test_plan_ignores_tool_messages():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    msgs = [{"seq": i, "id": f"m{i}", "role": "tool", "chars": 10, "tool_call_id": "c"} for i in range(12)]
    code = ("import json;ms=%s;print(json.dumps(app_context.plan_ranges(ms)))" % json.dumps(msgs))
    assert json.loads(_run(code, home).strip().splitlines()[-1]) == []


def test_analyze_real_session():
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "session.v4.jsonl.zstd"
    events = [
        {"type": "session", "id": "session-t", "cwd": "C:\\x", "agentPreset": "standard",
         "createdAt": 1},
        {"type": "request/context", "seq": 1,
         "data": {"provider": "p", "model": "m", "contextWindow": 1000000}},
        {"type": "turn/start", "seq": 2, "data": {"turn": 1}},
        {"type": "user/message", "seq": 3,
         "data": {"message": {"role": "user", "id": "u1",
                              "content": [{"type": "text", "text": "hello"}]}}},
        {"type": "assistant/message", "seq": 4,
         "data": {"message": {"role": "assistant", "id": "a1", "content": [
             {"type": "reasoning", "text": "think"}, {"type": "text", "text": "hi"}]}}},
        {"type": "tool/call", "seq": 5, "data": {"name": "pwsh"}},
        {"type": "tool/result", "seq": 6, "data": {"message": {
            "role": "tool", "id": "t1", "toolCallId": "c1", "isError": True,
            "source": {"kind": "tool"}, "content": [{"type": "text", "text": "boom"}]}}},
        {"type": "turn/end", "seq": 7, "data": {"turn": 1, "reason": {
            "kind": "error", "error": {"message": "服务不可用", "code": "PI_AI_ERROR"}}}},
    ]
    _write_session(f, events)
    code = ("import json;p=r'%s';d=app_context.analyze(__import__('pathlib').Path(p));"
            "d.pop('_messages',None);d.pop('_events',None);print(json.dumps(d,ensure_ascii=False))" % f)
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert d["meta"]["session"] == "session-t", d
    assert d["context_window"] == 1000000, d
    assert d["totals"]["messages"] == 3, d            # u1 + a1 + t1
    assert d["totals"]["text_chars"] == len("hello") + len("hi") + len("boom"), d
    assert d["totals"]["reasoning_chars"] == len("think"), d
    assert d["tools"] == {"pwsh": 1}, d
    assert len(d["errors"]) == 1 and d["errors"][0]["code"] == "PI_AI_ERROR", d
    assert len(d["tool_errors"]) == 1, d


def test_msg_of_handles_both_shapes():
    """user/message 的 data 本身就是消息；assistant/message 的在 data.message 里。

    只认后者会把**所有用户消息整条丢掉**（v5.34 实测踩过：摘要报"没读到用户消息"）。
    """
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "s.v4.jsonl.zstd"
    _write_session(f, [
        {"type": "user/message", "seq": 1, "data": {
            "role": "user", "id": "u1", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "assistant/message", "seq": 2, "data": {"turn": 1, "step": 1, "message": {
            "role": "assistant", "id": "a1", "content": [{"type": "text", "text": "yo"}]}}},
    ])
    code = ("import json,pathlib;ev=app_context.read_events(pathlib.Path(r'%s'));"
            "print(json.dumps([(app_context._msg_of(e) or {}).get('id') for e in ev]))" % f)
    ids = json.loads(_run(code, home).strip().splitlines()[-1])
    assert ids == ["u1", "a1"], ids


def test_user_message_inherits_turn_from_turn_start():
    """用户消息不带 turn，要按 turn/start 的 seq 推归属，否则按轮折叠会把它漏掉。"""
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "s.v4.jsonl.zstd"
    _write_session(f, [
        {"type": "turn/start", "seq": 2, "data": {"turn": 1}},
        {"type": "user/message", "seq": 3, "data": {
            "role": "user", "id": "u1", "content": [{"type": "text", "text": "动手吧"}]}},
        {"type": "assistant/message", "seq": 4, "data": {"turn": 1, "step": 1, "message": {
            "role": "assistant", "id": "a1", "content": [{"type": "text", "text": "好"}]}}},
    ])
    code = ("import json,pathlib;ev=app_context.read_events(pathlib.Path(r'%s'));"
            "ms=app_context.reconstruct_messages(ev);"
            "print(json.dumps([(m['id'], m['turn']) for m in ms]))" % f)
    got = json.loads(_run(code, home).strip().splitlines()[-1])
    assert got == [["u1", 1], ["a1", 1]], got


def test_turn_cost_counts_reasoning_and_tools():
    """真实成本要含 reasoning 与工具结果，否则压缩比被严重低估。"""
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    msgs = [
        {"turn": 1, "chars": 10, "reasoning": 5, "tool_call_id": ""},
        {"turn": 1, "chars": 20, "reasoning": 0, "tool_call_id": "c1"},
        {"turn": 2, "chars": 99, "reasoning": 99, "tool_call_id": ""},
    ]
    code = ("import json;ms=%s;print(json.dumps(app_context.turn_cost(ms,1)))"
            % json.dumps(msgs))
    c = json.loads(_run(code, home).strip().splitlines()[-1])
    assert c["messages"] == 2, c
    assert c["text_chars"] == 30, c
    assert c["reasoning_chars"] == 5, c
    assert c["total_chars"] == 35, c
    assert c["tool_results"] == 1, c


def test_create_fold_end_to_end_writes_ledger():
    """整轮折叠：入账、摘要含目标段、chars_before 按真实成本算。"""
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "session.v4.jsonl.zstd"
    _write_session(f, [
        {"type": "turn/start", "seq": 1, "data": {"turn": 1}},
        {"type": "user/message", "seq": 2, "data": {
            "role": "user", "id": "u1",
            "content": [{"type": "text", "text": "把注入改成懒加载，不要动记忆正文"}]}},
        {"type": "assistant/message", "seq": 3, "data": {"turn": 1, "step": 1, "message": {
            "role": "assistant", "id": "a1", "content": [
                {"type": "reasoning", "text": "想一想"}, {"type": "text", "text": "已加开关"}]}}},
        {"type": "tool/call", "seq": 4, "data": {"turn": 1, "step": 1, "name": "pwsh"}},
        {"type": "turn/end", "seq": 5, "data": {"turn": 1, "reason": {"kind": "completed"}}},
    ])
    code = ("import json,pathlib;e=app_context.create_fold(1, pathlib.Path(r'%s'), keep_turns=0);"
            "print(json.dumps(e, ensure_ascii=False))" % f)
    e = json.loads(_run(code, home).strip().splitlines()[-1])
    assert "## 目标" in e["summary"], e["summary"]
    assert "懒加载" in e["summary"], e["summary"]
    assert e["chars_before"] >= 20, e
    assert e["message_ids"], e
    assert "pwsh" in (e.get("tool_digest") or ""), e
    led = pathlib.Path(home) / "context-folds.json"
    assert led.is_file(), "账本没写盘"
    assert json.loads(led.read_text(encoding="utf-8"))["folds"], "账本空"


def test_unfold_marks_restored_and_fold_replace_supersedes():
    """还原 = 标 restored（插件随即不再折这一轮）；--replace = 旧条目被取代且留痕。"""
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    f = pathlib.Path(home) / "session.v4.jsonl.zstd"
    _write_session(f, [
        {"type": "turn/start", "seq": 1, "data": {"turn": 1}},
        {"type": "user/message", "seq": 2, "data": {
            "role": "user", "id": "u1", "content": [{"type": "text", "text": "第一版需求"}]}},
        {"type": "turn/end", "seq": 3, "data": {"turn": 1, "reason": {"kind": "completed"}}},
        {"type": "turn/start", "seq": 4, "data": {"turn": 2}},
        {"type": "user/message", "seq": 5, "data": {
            "role": "user", "id": "u2", "content": [{"type": "text", "text": "继续"}]}},
        {"type": "turn/end", "seq": 6, "data": {"turn": 2, "reason": {"kind": "completed"}}},
    ])
    code = """
import json, pathlib, app_context
p = pathlib.Path(r'%s')
a = app_context.create_fold(1, p, keep_turns=0)
b = app_context.create_fold(1, p, keep_turns=0, replace=True)
doc = app_context.load_folds()
acts = [x for x in doc['folds'] if not x.get('restored')]
old = [x for x in doc['folds'] if x['id'] == a['id']][0]
after = app_context.restore_fold(b['id'])
doc2 = app_context.load_folds()
print(json.dumps({
    'ids': [x['id'] for x in doc['folds']],
    'active_after_replace': [x['id'] for x in acts],
    'old_restored': old.get('restored'),
    'old_superseded_by': old.get('superseded_by') == b['id'],
    'restored_flag': after.get('restored'),
    'active_final': [x['id'] for x in doc2['folds'] if not x.get('restored')],
}, ensure_ascii=False))
""" % f
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    assert len(d["ids"]) == 2, d                      # 两次都入账
    assert d["active_after_replace"] and d["active_after_replace"] != d["ids"][:1], d
    assert len(d["active_after_replace"]) == 1, d      # 只有新条目生效
    assert d["old_restored"] is True, d                # 旧条目被标还原
    assert d["old_superseded_by"] is True, d           # 且写明被谁取代
    assert d["restored_flag"] is True, d
    assert d["active_final"] == [], d                  # 还原后无生效折叠


def test_simulate_folds_and_tool_pair_guard():
    """只读模拟：正常折叠算收益；折叠会把工具结果变成悬挂时，整条跳过。"""
    home = tempfile.mkdtemp(prefix="ls-ctx-")
    msgs = [
        {"id": "a1", "role": "assistant", "chars": 10, "reasoning": 90,
         "tool_call_id": "", "tool_call_ids": ["c1"]},
        {"id": "t1", "role": "tool", "chars": 10, "reasoning": 0,
         "tool_call_id": "c1", "tool_call_ids": []},
        {"id": "u2", "role": "user", "chars": 10, "reasoning": 0,
         "tool_call_id": "", "tool_call_ids": []},
    ]
    code = """
import json, app_context
msgs = %s
doc = {"folds": [{"id": "f1", "turn": 1, "summary": "## 目标\\n- x",
                  "message_ids": ["a1", "t1"], "tool_digest": "pwsh×1",
                  "restored": False}]}
ok = app_context.simulate_folds(msgs, doc)
bad = app_context.simulate_folds(msgs, {"folds": [dict(doc["folds"][0], message_ids=["a1"])]})
print(json.dumps({
  "ok_before": ok["messages_before"], "ok_after": ok["messages_after"],
  "ok_folded": ok["folded_turns"], "ok_skipped": ok["skipped"],
  "ok_saved": ok["saved_chars"],
  "bad_after": bad["messages_after"], "bad_folded": bad["folded_turns"],
  "bad_skipped": bad["skipped"],
}, ensure_ascii=False))
""" % json.dumps(msgs)
    d = json.loads(_run(code, home).strip().splitlines()[-1])
    # 正常：3 条折成 2 条（a1+t1 → 1 条摘要），reasoning 也一并省掉
    assert (d["ok_before"], d["ok_after"], d["ok_folded"]) == (3, 2, 1), d
    assert d["ok_skipped"] == [], d
    assert d["ok_saved"] > 0, d
    # 对抗：只折 a1、留下 t1 → 会产生悬挂工具结果 → 整条跳过、上下文不变
    assert d["bad_folded"] == 0 and d["bad_after"] == 3, d
    assert d["bad_skipped"] == ["f1"], d


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass


def test_plan_turns_skips_host_checkpoint_turns():
    """§54：宿主 compaction 的 checkpoint 说明那段已被压过，我们的折叠计划要跳过。

    LS-115（v5.71）：修复本测试的可执行性——旧实现里 sys.exit 位于
    test 函数**之前**（__main__ 块在 312 行前），本测试直接运行时永远执行不到。
    现在 __main__ 块在文件末尾收集全部 test_*（含本函数）；plan_turns 显式导入。
    """
    # plan_turns 在 scripts/app_context.py；先确保 scripts 目录在 sys.path（它依赖 core）
    if "app_context" not in globals():
        _scripts = str(pathlib.Path(__file__).resolve().parent.parent / "scripts")
        if _scripts not in sys.path:
            sys.path.insert(0, _scripts)
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "app_context", str(pathlib.Path(__file__).resolve().parent.parent
                               / "scripts" / "app_context.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        globals()["app_context"] = _mod
    msgs = [
        {"id": "m1", "turn": 1, "chars": 100, "has_tool_call": False, "tool_call_id": ""},
        {"id": "m2", "turn": 2, "chars": 50, "has_tool_call": False, "tool_call_id": "",
         "is_checkpoint": True, "source": "compact-checkpoint"},
        {"id": "m3", "turn": 3, "chars": 80, "has_tool_call": False, "tool_call_id": ""},
    ]
    plan = app_context.plan_turns(msgs, completed={1, 2, 3}, max_turn=8, keep_turns=0)
    turns = [p["turn"] for p in plan]
    assert 2 not in turns, plan
    assert turns == [1, 3], plan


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
