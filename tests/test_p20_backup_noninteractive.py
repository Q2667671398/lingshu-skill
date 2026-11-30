# -*- coding: utf-8 -*-
"""回归：backup 绝不能"报告成功却什么都没做"。

真 bug（2026-11-24 发现）：非交互环境读不到输入时，`backup` 打印"已取消"却 **exit 0**。
cron 只把 0/10 当成功 → 按小时备份可能静默空转、state 还照常推进。
修法：EOF（无法确认）→ exit 3 并给明确指引；用户主动取消（Ctrl-C / 答 n）才 exit 0。

不变式（这个测试钉的就是它）：
    exit == 0  ⟹  一定真的产出了备份包
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-bkr-h-")
    bdir = tempfile.mkdtemp(prefix="ls-bkr-b-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, BRAIN_MEMORY_BACKUP_DIR=bdir,
               PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "remember", "回归用一条记忆"],
                   capture_output=True, env=env, timeout=90)
    return bdir, env


def _zip_count(bdir) -> int:
    return len(list(pathlib.Path(bdir).glob("*.zip")))


def _run(env, extra=(), stdin_mode="pipe"):
    kw = {"stdin": subprocess.PIPE} if stdin_mode == "pipe" else {"stdin": subprocess.DEVNULL}
    return subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "backup", *extra],
                          capture_output=True, env=env, cwd=str(pathlib.Path.home()),
                          timeout=180, **kw)


def test_pipe_stdin_backs_up_successfully():
    """node spawn 用管道：应当直接备份成功（这是 cron 的真实调用方式）。"""
    bdir, env = _env()
    r = _run(env)
    assert r.returncode == 0, (r.returncode, r.stderr[:300])
    assert _zip_count(bdir) == 1, "exit 0 就必须真的建出包"


def test_yes_flag_backs_up():
    bdir, env = _env()
    r = _run(env, extra=("--yes",))
    assert r.returncode == 0, (r.returncode, r.stderr[:300])
    assert _zip_count(bdir) == 1


def test_never_success_without_work():
    """核心不变式：不管什么 stdin 环境，**exit 0 就必须有包**；否则必须非零退出。"""
    for mode in ("pipe", "devnull"):
        bdir, env = _env()
        r = _run(env, stdin_mode=mode)
        n = _zip_count(bdir)
        if r.returncode == 0:
            assert n > 0, f"[{mode}] exit 0 却没有产出备份包——静默空转 bug 复现了"
        else:
            err = (r.stderr or b"").decode("utf-8", "replace")
            assert "无法确认" in err or "错误" in err, f"[{mode}] 非零退出要给明确原因：{err[:200]}"


def test_cant_confirm_exits_nonzero():
    """读不到输入时必须非零退出并提示 --yes（Windows NUL 的 isatty 可能是 True）。"""
    bdir, env = _env()
    r = _run(env, stdin_mode="devnull")
    if r.returncode == 0:
        # 某些平台 DEVNULL 的 isatty 为 False → 直接走备份，也是正确行为
        assert _zip_count(bdir) == 1
    else:
        assert r.returncode == 3, f"应为 3（无法确认），实际 {r.returncode}"
        err = (r.stderr or b"").decode("utf-8", "replace")
        assert "--yes" in err, err[:200]


def test_cron_argv_has_yes():
    """cron 的 backup 任务必须显式带 --yes（自动化不该依赖 stdin 语义）。"""
    js = (ROOT / "cordis-plugin" / "lingshu-cron" / "plugin.js").read_text(encoding="utf-8")
    assert "'backup', '--yes'" in js, "cron 的 backup 任务缺少 --yes"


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
