# -*- coding: utf-8 -*-
"""P6 安全修复回归（本地不入库）。

验证 5 个真漏洞的修复：
- #41 guard 只读白名单不再含 read/glob/grep/web_search
- #44 guard IM 会话身份解析失败 fail-closed（bindings 有 session 但 describe 空）
- #45 guard isOwner 不认裸 senderId
- #42 IM 桥接 cmd 回退不拼危险字符串、拒绝 cmd 元字符参数
- #43 channel user 第三方查询按 --group 作用域校验
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = Path = pathlib.Path(__file__).resolve().parent.parent
GUARD = ROOT / "cordis-plugin" / "lingshu-guard" / "plugin.js"
IM = ROOT / "cordis-plugin" / "lingshu-im" / "plugin.js"
CLI = (ROOT / "scripts" / "cli.py").read_text(encoding="utf-8")


def test_guard_readonly_whitelist_tightened():
    src = GUARD.read_text(encoding="utf-8")
    block = re.search(r"const DEFAULT_READ_ONLY = \[(.*?)\]", src, re.S).group(1)
    for danger in ("'read'", "'glob'", "'grep'", "'web_search'"):
        assert danger not in block, f"只读白名单仍含危险工具 {danger}"


def test_guard_owner_no_bare_sender():
    src = GUARD.read_text(encoding="utf-8")
    fn = re.search(r"function isOwner\(owners, id\) \{(.*?)\n\}", src, re.S).group(1)
    assert "id.senderId" not in fn.split("candidates")[1].split("for (const owner")[0], \
        "isOwner 仍把裸 senderId 当候选"
    assert "suspiciousOwners" in src, "缺少裸 senderId 启动告警"


def test_guard_fail_closed_on_binding():
    src = GUARD.read_text(encoding="utf-8")
    assert "bindings.has(sessionId)" in src, "IM 绑定解析失败未 fail-closed"


def test_im_no_cmd_string_concat():
    src = IM.read_text(encoding="utf-8")
    assert "windowsVerbatimArguments: true" not in src, "仍有 verbatim cmd 拼接"
    assert "DANGEROUS" in src and '["&|<>^%]' in src, "缺少 cmd 元字符拦截"


def test_channel_user_group_scope():
    p_ch_user = CLI[CLI.index('ch_sub.add_parser("user"'):]
    p_ch_user = p_ch_user[:p_ch_user.index("p_ch_user =") + 600] if "p_ch_user =" in p_ch_user else p_ch_user[:600]
    assert '"--group"' in CLI, "channel user 缺少 --group 参数"
    assert "_consented(args.user, grant_group)" in CLI, "第三方判定未带群作用域"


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
