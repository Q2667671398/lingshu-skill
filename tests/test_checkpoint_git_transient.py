# -*- coding: utf-8 -*-
"""checkpoint git 取证：瞬时失败重试 + 不把"取证失败"谎报成"不是仓库"（本地不入库）。

台账 #71 的回归：原来 `_git()` 吞掉所有异常返回 ""，一次瞬时占用就变成
`{"ok": False, "reason": "不是 git 仓库"}`，测试偶发失败且消息为空。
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
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

# 必须先 import brain：它负责把各子模块命名空间合并（compile_persona 等跨模块名），
# 单独 import core 会在 core._sync_state() 里踩 NameError。
import brain  # noqa: E402,F401
import persona  # noqa: E402,F401


def _fresh_home():
    td = tempfile.mkdtemp(prefix="ls-cktr-")
    home = pathlib.Path(td) / "home"
    home.mkdir()
    os.environ["BRAIN_MEMORY_HOME"] = str(home)
    import core
    core.HOME = home
    core._recompute_paths()
    core._sync_state()
    core.ensure_home()
    cfg = core.load_config()
    cfg["embed"]["url"] = ""
    cfg["embed"]["fallback"]["enabled"] = False
    core.atomic_json(home / "config.json", cfg)
    persona.load_persona()
    return home


def _repo(td: pathlib.Path) -> pathlib.Path:
    repo = td / "proj"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "SKILL.md").write_text("version: 9.9\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=repo, check=True)
    return repo


def test_git_retries_transient_oserror():
    """WinError 32/5 这类占用要重试满 3 次才放弃。"""
    import checkpoint as ck
    calls = {"n": 0}
    real = ck.subprocess.run

    class Fake:
        @staticmethod
        def run(*a, **k):
            calls["n"] += 1
            raise OSError(32, "in use")

    ck.subprocess.run = Fake.run
    try:
        try:
            ck._git(".", "rev-parse", "--show-toplevel")
            raise AssertionError("应该抛 GitUnavailable")
        except ck.GitUnavailable:
            pass
    finally:
        ck.subprocess.run = real
    assert calls["n"] == 3, f"应重试 3 次，实际 {calls['n']}"


def test_git_nonzero_exit_is_not_transient():
    """真不是仓库（git 非零退出）不重试、不抛，返回空串。"""
    import checkpoint as ck
    td = tempfile.mkdtemp(prefix="ls-nr-")
    plain = pathlib.Path(td) / "plain"
    plain.mkdir()
    assert ck._git(str(plain), "rev-parse", "--show-toplevel") == ""


def test_collect_raises_when_git_dir_exists_but_git_fails():
    """有 .git 却取证失败 → GitUnavailable，而不是静默返回 None。"""
    import checkpoint as ck
    td = tempfile.mkdtemp(prefix="ls-gd-")
    fake = pathlib.Path(td) / "fake"
    fake.mkdir()
    (fake / ".git").mkdir()
    real = ck._git
    ck._git = lambda *a, **k: (_ for _ in ()).throw(ck.GitUnavailable("模拟"))
    try:
        try:
            ck.collect(str(fake))
            raise AssertionError("应抛 GitUnavailable")
        except ck.GitUnavailable:
            pass
    finally:
        ck._git = real


def test_checkpoint_reports_transient_not_not_a_repo():
    """checkpoint 遇到取证失败要标 transient，理由不能是"不是 git 仓库"。"""
    home = _fresh_home()
    import checkpoint as ck
    td = tempfile.mkdtemp(prefix="ls-tr-")
    fake = pathlib.Path(td) / "fake"
    fake.mkdir()
    (fake / ".git").mkdir()
    real = ck._git
    ck._git = lambda *a, **k: (_ for _ in ()).throw(ck.GitUnavailable("模拟瞬时失败"))
    try:
        r = ck.checkpoint(str(fake), home=home)
    finally:
        ck._git = real
    assert r.get("ok") is False, r
    assert r.get("transient") is True, r
    assert "不是 git 仓库" not in str(r.get("reason", "")), r


def test_normal_repo_still_works():
    home = _fresh_home()
    import checkpoint as ck
    td = pathlib.Path(tempfile.mkdtemp(prefix="ls-ok-"))
    repo = _repo(td)
    r = ck.checkpoint(str(repo), home=home)
    assert r.get("ok") and r.get("memory_id"), r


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
