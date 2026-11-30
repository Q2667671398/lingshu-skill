# -*- coding: utf-8 -*-
"""doctor app-pin 回归：必须出现在体检清单里，且能识别 git 固定 commit（本地不入库）。"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _doctor():
    home = tempfile.mkdtemp(prefix="ls-dp-h-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                       capture_output=True, env=env, timeout=300)
    out = r.stdout.decode("utf-8-sig", "replace")
    data = json.loads(out)
    return {c["name"]: c for c in data.get("checks", [])}


def test_app_pin_check_exists():
    checks = _doctor()
    assert "app-pin" in checks, list(checks)
    c = checks["app-pin"]
    assert c["status"] in ("PASS", "WARN"), c
    assert c.get("detail"), c


def test_app_pin_reports_git_pin_or_npm():
    """要么说"声明为 git pin（sha）…"，要么说"声明 ^x.y.z…"——不能是空的。"""
    checks = _doctor()
    detail = checks["app-pin"]["detail"]
    assert ("git pin" in detail) or ("声明" in detail), detail


def test_doctor_has_no_fail_on_clean_home():
    """干净 HOME 下 doctor 不应有 FAIL（app-pin 是 WARN 级）。"""
    checks = _doctor()
    fails = [n for n, c in checks.items() if c["status"] == "FAIL"]
    assert not fails, f"不该有 FAIL：{fails}"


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
