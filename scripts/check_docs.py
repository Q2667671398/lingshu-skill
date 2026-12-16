#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档数字自检（§3 C）。

为什么要有它：文档里的"45 个情绪名 / 13 项体检 / 15 个页签 / 29 项设置 / 75 个命令"
全是**手写**的，改代码时没人回去同步，于是反复对不上（实测一次就抓出 5 处）。
这里从代码**现算**真值，再和文档里抓到的数字比对，不一致就非零退出——接进 CI
就能防复发（与 check_version.py 同层）。

用法：
    python scripts/check_docs.py            # 报告差异（不一致 exit 1）
    python scripts/check_docs.py --json
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import core  # noqa: E402


def _truth() -> dict:
    """从代码现算真实数字。任何一项失败就留 None（不猜）。"""
    t: dict = {}

    # 情绪：名数 + 分组
    try:
        import emotion
        emos = getattr(emotion, "EMOTIONS", {}) or {}
        t["emotions"] = len(emos)
        grp = getattr(emotion, "EMOTION_GROUPS", None)
        if isinstance(grp, dict) and grp:
            t["emotion_groups"] = len(grp)
    except Exception:
        t["emotions"] = None

    # doctor 项数：直接跑 --json 数（最不容易和实现漂移）
    try:
        r = subprocess.run([sys.executable, str(SCRIPTS / "brain.py"), "doctor", "--json"],
                           cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        txt = r.stdout
        i = txt.find("{")
        t["doctor"] = len(json.loads(txt[i:]).get("checks") or [])
    except Exception:
        t["doctor"] = None

    # 面板页签：从产物里数 data-tab 的唯一名字
    try:
        html = (ROOT / "assets" / "panel.html").read_text(encoding="utf-8", errors="replace")
        names = re.findall(r'data-tab="([^"]+)"', html)
        t["panel_tabs"] = len(set(names))
    except Exception:
        t["panel_tabs"] = None

    # 设置项/组
    try:
        import panel_settings
        schema = getattr(panel_settings, "CONFIG_SCHEMA", None)
        if isinstance(schema, dict):
            t["settings_groups"] = len(schema)
            n = 0
            for v in schema.values():
                if isinstance(v, dict):
                    items = v.get("items") or v.get("fields") or []
                    n += len(items)
            if n:
                t["settings_items"] = n
        elif isinstance(schema, list):
            t["settings_items"] = len(schema)
            groups = {(x or {}).get("group") for x in schema if isinstance(x, dict)}
            groups.discard(None)
            if groups:
                t["settings_groups"] = len(groups)
    except Exception as _e:
        core.log_event("check_docs", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    # CLI 命令数：--help 的 choices
    try:
        r = subprocess.run([sys.executable, str(SCRIPTS / "brain.py"), "--help"],
                           cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        m = re.search(r"\{([a-z0-9,\-_]+)\}", r.stdout)
        if m:
            t["cli_commands"] = len(m.group(1).split(","))
    except Exception:
        t["cli_commands"] = None
    return t


# 文档里的"数字断言"： (文档, 正则, 真值键, 说明)
CLAIMS = [
    ("SKILL.md", r"(\d+)\s*个情绪名", "emotions", "情绪名数量"),
    ("SKILL.md", r"doctor\s*\[--json\][^\n]*?(\d+)\s*项体检", "doctor", "doctor 体检项数"),
    ("SKILL.md", r"(\d+)\s*项体检", "doctor", "doctor 体检项数"),
    ("README.md", r"(\d+)\s*项体检", "doctor", "doctor 体检项数"),
    ("README.md", r"(\d+)\s*个页签", "panel_tabs", "面板页签数"),
    ("README.md", r"设置页\s*(\d+)\s*项", "settings_items", "设置项数"),
    ("README.md", r"(\d+)\s*个 CLI 命令", "cli_commands", "CLI 命令数"),
]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    truth = _truth()
    mismatches = []
    for rel, pat, key, label in CLAIMS:
        p = ROOT / rel
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(pat, text):
            claimed = int(m.group(1))
            real = truth.get(key)
            if real is None:
                continue
            if claimed != real:
                line = text[:m.start()].count("\n") + 1
                mismatches.append({"file": rel, "line": line, "label": label,
                                   "claimed": claimed, "real": real,
                                   "snippet": text[max(0, m.start() - 30):m.end() + 20].replace("\n", " ")})

    # 额外：命令名必须真实存在（照做会报错的那类）
    bad_cmds = []
    try:
        r = subprocess.run([sys.executable, str(SCRIPTS / "brain.py"), "--help"],
                           cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        m = re.search(r"\{([a-z0-9,\-_]+)\}", r.stdout)
        valid = set(m.group(1).split(",")) if m else set()
        for rel in ("README.md", "SKILL.md"):
            p = ROOT / rel
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for cm in re.finditer(r"brain\.py\s+([a-z][a-z0-9\-]+)", text):
                name = cm.group(1)
                if not valid or name in valid:
                    continue
                # 有些命令（如 `skill`）是隐藏的：不进 --help 的 choices 但确实可用。
                # 所以不靠列表下结论，真跑一次 --help 验证（只对少数候选做，代价可忽略）。
                try:
                    rr = subprocess.run([sys.executable, str(SCRIPTS / "brain.py"), name, "--help"],
                                        cwd=ROOT, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace", timeout=60)
                    if rr.returncode == 0 or "invalid choice" not in (rr.stderr or ""):
                        continue
                except Exception as _e:
                    core.log_event("check_docs", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
                line = text[:cm.start()].count("\n") + 1
                bad_cmds.append({"file": rel, "line": line, "command": name})
    except Exception as _e:
        core.log_event("check_docs", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    if "--json" in argv:
        print(json.dumps({"truth": truth, "mismatches": mismatches,
                          "bad_commands": bad_cmds}, ensure_ascii=False, indent=2))
    else:
        print("[check_docs] 代码现算的真值：")
        for k, v in truth.items():
            print(f"   {k:<16} = {v}")
        if not mismatches and not bad_cmds:
            print("\n[check_docs] 文档数字与命令名全部对得上 ✔")
        for m in mismatches:
            print(f"\n[不一致] {m['file']}:{m['line']} {m['label']}：文档写 {m['claimed']}，实际 {m['real']}")
            print(f"          …{m['snippet']}…")
        seen = set()
        for b in bad_cmds:
            key = (b["file"], b["command"])
            if key in seen:
                continue
            seen.add(key)
            print(f"\n[命令不存在] {b['file']}:{b['line']} `brain.py {b['command']}`")
    return 1 if (mismatches or bad_cmds) else 0


if __name__ == "__main__":
    for _n in ("stdout", "stderr"):
        _s = getattr(sys, _n, None)
        _f = getattr(_s, "reconfigure", None)
        if callable(_f):
            try:
                _f(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
                pass
    sys.exit(main())
