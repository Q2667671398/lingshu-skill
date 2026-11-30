# -*- coding: utf-8 -*-
"""cmd_backup 的健壮性（2026-11-29 根因回归，本地不入库）。

根因：备份遍历整个 HOME 时，safety_net 的修剪会把 `.safety/<旧快照>` **移进**
`.safety/.pruned/`，于是「rglob 已列出、写包时已不存在」→ WinError 2 →
整个备份失败 → cron 每 6 小时的备份全废（实测 2026-11-29 08:23）。

两条回归：
  1. `.safety` / `.pruned` / `.trash` 等内部目录根本不进备份包；
  2. 即使某个文件在写包时消失，也只跳过它、备份整体仍然成功。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _run(code: str, home: str) -> str:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:800])
    return r.stdout.decode("utf-8-sig", errors="replace")


def _mk_home() -> str:
    home = tempfile.mkdtemp(prefix="ls-backup-")
    h = pathlib.Path(home)
    (h / "cortex.jsonl").write_text('{"id":"m1"}\n', encoding="utf-8")
    (h / "persona.json").write_text('{"name":"砚"}', encoding="utf-8")
    # 会被并发「移入 .pruned」的快照目录
    (h / ".safety" / "20260101-000000_save_all").mkdir(parents=True)
    (h / ".safety" / "20260101-000000_save_all" / "cortex.jsonl").write_text("old\n", encoding="utf-8")
    (h / ".safety" / ".pruned" / "20251231-000000_save_all").mkdir(parents=True)
    (h / ".safety" / ".pruned" / "20251231-000000_save_all" / "x.txt").write_text("y", encoding="utf-8")
    (h / ".trash" / "old").mkdir(parents=True)
    (h / ".trash" / "old" / "a.txt").write_text("z", encoding="utf-8")
    (h / "__pycache__").mkdir()
    (h / "__pycache__" / "c.pyc").write_bytes(b"\x00")
    return home


def test_backup_skips_internal_dirs():
    home = _mk_home()
    out = str(pathlib.Path(home) / "_out")
    code = ("import json;rc=brain.cmd_backup(r'%s', keep=0, assume_yes=True);"
            "print(json.dumps({'rc':rc}))" % out)
    rc = json.loads(_run(code, home).strip().splitlines()[-1])["rc"]
    assert rc == 0, rc
    zips = list(pathlib.Path(out).glob("*.zip"))
    assert zips, "没产出 zip"
    names = zipfile.ZipFile(zips[0]).namelist()
    assert any(n == "cortex.jsonl" for n in names), names
    assert any(n == "persona.json" for n in names), names
    bad = [n for n in names if ".safety" in n or ".pruned" in n
           or ".trash" in n or "__pycache__" in n]
    assert bad == [], f"内部目录进了备份包：{bad}"


def test_backup_survives_vanishing_file():
    """模拟并发：写包时 cortex.jsonl 突然消失 → 整体仍成功（旧实现会整包失败）。"""
    home = _mk_home()
    out = str(pathlib.Path(home) / "_out2")
    code = """
import json, zipfile
_orig = zipfile.ZipFile.write
def _boom(self, filename, arcname=None, *a, **k):
    if 'cortex.jsonl' in str(filename):
        raise FileNotFoundError(2, '系统找不到指定的文件。', str(filename))
    return _orig(self, filename, arcname, *a, **k)
zipfile.ZipFile.write = _boom
rc = brain.cmd_backup(r'%s', keep=0, assume_yes=True)
print(json.dumps({'rc': rc}))
""" % out
    rc = json.loads(_run(code, home).strip().splitlines()[-1])["rc"]
    assert rc == 0, f"单文件消失却导致备份失败（rc={rc}）"
    zips = list(pathlib.Path(out).glob("*.zip"))
    assert zips, "没产出 zip"
    names = zipfile.ZipFile(zips[0]).namelist()
    assert "persona.json" in names, names          # 其它文件照常入包
    assert "cortex.jsonl" not in names, names      # 消失的那个被跳过


def test_failed_backup_moves_partial_to_pruned():
    """整体失败时，半截 zip 必须移入 .pruned/，不能留在备份目录里当"有效备份"。"""
    home = _mk_home()
    out = pathlib.Path(home) / "_out3"
    code = """
import json, zipfile
def _boom(self, filename, arcname=None, *a, **k):
    raise RuntimeError('模拟打包中断')
zipfile.ZipFile.write = _boom
rc = brain.cmd_backup(r'%s', keep=0, assume_yes=True)
print(json.dumps({'rc': rc}))
""" % str(out)
    rc = json.loads(_run(code, home).strip().splitlines()[-1])["rc"]
    assert rc == 2, f"应失败，实际 rc={rc}"
    assert not list(out.glob("*.zip")), f"半截包还留在备份目录：{list(out.glob('*.zip'))}"
    partials = list((out / ".pruned").glob("*.partial"))
    assert partials, f"半截包没有移入 .pruned/：{list((out / '.pruned').glob('*'))}"


def _ensure_utf8_stdout() -> None:
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
            except (OSError, ValueError, AttributeError):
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
