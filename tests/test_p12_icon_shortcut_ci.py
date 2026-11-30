# -*- coding: utf-8 -*-
"""P12 回归：图标存在且多尺寸、快捷方式自动生成/幂等/可关、CI 每文件独立 HOME。"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-p12h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return env


def _run(env, code):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=180)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:600])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("无 JSON：" + r.stdout.decode("utf-8", "replace")[-300:])
    return json.loads(lines[-1])


def test_icon_exists_multi_size():
    ico = ROOT / "assets" / "lingshu.ico"
    assert ico.is_file(), "图标文件不存在"
    assert ico.stat().st_size > 2000, "图标太小，可能是占位"
    raw = ico.read_bytes()
    assert raw[:4] == b"\x00\x00\x01\x00", "不是合法 .ico 头"
    # ICO 头里第 5-6 字节是图像数量；我们塞了 7 个尺寸
    count = int.from_bytes(raw[4:6], "little")
    assert count >= 5, f"应含多尺寸，实际 {count}"


def test_icon_generator_runs():
    """生成器能重跑（保证可复现，不是一次性手工作品）。"""
    out = pathlib.Path(tempfile.mkdtemp(prefix="ls-ico-")) / "t.ico"
    r = subprocess.run([PY, str(ROOT / "scripts" / "make_icon.py"), "--out", str(out),
                        "--preview", str(out.with_suffix(".png"))],
                       capture_output=True, timeout=180)
    assert r.returncode == 0, r.stderr[:300]
    assert out.is_file() and out.stat().st_size > 2000


def test_shortcut_uses_icon_and_ensure_idempotent():
    env = _env()
    d = _run(env, """
import desktop_shortcut as ds
ico = ds._icon_path()
r1 = ds.ensure()
r2 = ds.ensure()
print(json.dumps({
  'icon': str(ico) if ico else None,
  'icon_exists': bool(ico),
  'first_ok': r1.get('ok'),
  'second_skipped': bool(r2.get('skipped')),
  'lnk_exists': ds.shortcut_exists(),
}))
""")
    assert d["icon_exists"] is True, d
    assert d["first_ok"] is True, d
    assert d["lnk_exists"] is True, d
    assert d["second_skipped"] is True, d      # 幂等：已有就不动


def test_shortcut_can_be_disabled():
    env = _env()
    d = _run(env, """
import desktop_shortcut as ds
core.config_set('desktop_shortcut', 'false')
r = ds.ensure()
print(json.dumps({'skipped': bool(r.get('skipped')), 'reason': r.get('reason')}))
""")
    assert d["skipped"] is True, d
    assert "desktop_shortcut" in (d["reason"] or ""), d


def test_ci_isolates_home_per_file():
    """CI 的 tests 步骤必须每个文件独立 HOME（否则 test_context_ab 会毒到 test_inject_lazy）。"""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "LS_CI_ROOT" in ci, "CI 应使用 LS_CI_ROOT 做每文件 HOME 根"
    assert "ls-ci-home-$i" in ci, "CI 应在循环里按序号建独立 HOME"
    # 不允许再在 step 级 env 里写死共享 BRAIN_MEMORY_HOME
    step = ci[ci.index("- name: tests"):ci.index("- name: doctor")]
    assert "BRAIN_MEMORY_HOME: ${{ runner.temp }}" not in step, \
        "tests 步骤不应再共享同一个 BRAIN_MEMORY_HOME"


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
