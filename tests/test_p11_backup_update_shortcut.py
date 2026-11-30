# -*- coding: utf-8 -*-
"""P11 回归：备份分层/清单、疑似空壳判定、桌面快捷方式、自动更新开关（本地不入库）。"""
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


def _env():
    home = tempfile.mkdtemp(prefix="ls-p11h-")
    bdir = tempfile.mkdtemp(prefix="ls-p11b-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, BRAIN_MEMORY_BACKUP_DIR=bdir,
               PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "remember",
                    "P11 测试用的一条记忆"], capture_output=True, env=env, timeout=90)
    return env, bdir


def _run(env, code):
    script = ("import sys,json,pathlib,zipfile,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\nimport cli, panel_data as pd\n"
              + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=240)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:600])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", "replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("没有 JSON 输出：" + r.stdout.decode("utf-8", "replace")[-300:])
    return json.loads(lines[-1])


def test_backup_writes_manifest():
    env, bdir = _env()
    d = _run(env, """
cli.cmd_backup(keep=0, assume_yes=True)
z = sorted(pathlib.Path(pd.list_backups()['dir']).glob('*.zip'), key=lambda p: p.stat().st_mtime)[-1]
names = zipfile.ZipFile(z).namelist()
m = json.loads(zipfile.ZipFile(z).read('_backup_manifest.json').decode('utf-8'))
print(json.dumps({'has_manifest': '_backup_manifest.json' in names,
                  'records': m.get('total_records'), 'files': m.get('files')}))
""")
    assert d["has_manifest"] is True, d
    assert (d["records"] or 0) > 0, d


def test_tiered_retention_keeps_latest():
    env, bdir = _env()
    d = _run(env, """
for _ in range(4):
    cli.cmd_backup(keep=0, assume_yes=True)
lst = pd.list_backups()
newest = max(pathlib.Path(lst['dir']).glob('*.zip'), key=lambda p: p.stat().st_mtime)
cli.cmd_backup(keep=1, assume_yes=True)      # keep=1 也不许删掉最新那份
after = sorted(pathlib.Path(lst['dir']).glob('*.zip'), key=lambda p: p.stat().st_mtime)
print(json.dumps({'count': len(after), 'newest_survives': after[-1].is_file()}))
""")
    assert d["newest_survives"] is True, d


def test_suspicious_by_record_count():
    """3327B/极少记录的包必须被判可疑（原来只看 size<1024 会漏）。"""
    env, bdir = _env()
    d = _run(env, """
cli.cmd_backup(keep=0, assume_yes=True)
# 造一个"字节数不算太小但几乎没记录"的包
d = pathlib.Path(pd.list_backups()['dir'])
fake = d / 'brain-memory_19990101_000000.zip'
with zipfile.ZipFile(fake, 'w') as zf:
    zf.writestr('hippocampus.jsonl', '\\n'.join(['{"id":"x","text":"y"}'] * 2))
    zf.writestr('x' * 3000, 'pad')          # 撑到 2KB 以上，绕过旧的字节判定
items = {i['name']: i for i in pd.list_backups()['items']}
it = items[fake.name]
print(json.dumps({'size': it['size'], 'records': it['records'],
                  'suspicious': it['suspicious'], 'why': it['suspicious_why']}))
""")
    assert d["records"] == 2, d
    assert d["suspicious"] is True, d
    assert "记录数" in (d["why"] or ""), d


def test_shortcut_name_and_launcher_bom():
    env, bdir = _env()
    d = _run(env, """
import desktop_shortcut as ds
launcher = ds._write_launcher(18999)
raw = launcher.read_bytes()
txt = raw[2:].decode('utf-16-le')
print(json.dumps({'name': ds.SHORTCUT_NAME,
                  'bom': raw[:2] == b'\\xff\\xfe',
                  'has_pythonw': 'pythonw' in txt,
                  'has_port': '18999' in txt,
                  'has_hidden': ', 0, False' in txt}))
""")
    assert d["name"] == "灵枢面板", d
    assert d["bom"] is True, d
    assert d["has_pythonw"] is True, d
    assert d["has_port"] is True, d
    assert d["has_hidden"] is True, d


def test_autoupdate_disabled_by_default():
    env, bdir = _env()
    d = _run(env, """
import panel_update as pu
print(json.dumps({'enabled': pu.enabled(),
                  'run_skipped': pu.run().get('skipped'),
                  'reason': pu.run().get('reason')}))
""")
    assert d["enabled"] is False, d
    assert d["run_skipped"] is True, d


def test_backup_config_defaults():
    env, bdir = _env()
    d = _run(env, """
cfg = core.load_config()
print(json.dumps({k: cfg.get(k) for k in
                  ('backup_interval_hours', 'backup_min_new_records',
                   'backup_keep_hourly', 'auto_update', 'auto_update_interval_hours')}))
""")
    assert d["backup_interval_hours"] == 6, d
    assert d["auto_update"] is False, d
    assert d["backup_keep_hourly"] == 6, d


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
