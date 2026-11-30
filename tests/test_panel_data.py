# -*- coding: utf-8 -*-
"""面板数据页：备份/恢复/修剪语义（本地不入库）。

⚠️ 全部用 BRAIN_MEMORY_BACKUP_DIR 隔离——备份目录选址是跨卷的，
不设就会写真实备份目录（本会话曾因此误删真实备份，见台账 P10 #69）。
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


def _env():
    home = tempfile.mkdtemp(prefix="ls-dhome-")
    bdir = tempfile.mkdtemp(prefix="ls-dbak-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, BRAIN_MEMORY_BACKUP_DIR=bdir,
               PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "remember", "测试记忆内容"],
                   capture_output=True, env=env, timeout=90)
    return env, bdir


def _run(env, code):
    """跑一段代码，从 stdout 里取**最后一行 JSON**（前面的备份日志不用管）。"""
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\nimport panel_data as pd\n"
              + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=180)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:600])
    lines = [ln for ln in r.stdout.decode("utf-8-sig", errors="replace").splitlines()
             if ln.strip().startswith("{")]
    if not lines:
        raise AssertionError("没拿到 JSON 输出："
                             + r.stdout.decode("utf-8-sig", "replace")[-300:])
    return json.loads(lines[-1])


def test_backup_dir_isolated():
    env, bdir = _env()
    d = _run(env, "print(json.dumps({'dir': pd.list_backups()['dir']}))")
    assert os.path.normcase(bdir) == os.path.normcase(d["dir"]), d


def test_panel_backup_does_not_prune():
    """面板手动备份默认 keep=0：连做 3 次应保留 3 份，不删历史。"""
    env, bdir = _env()
    d = _run(env, """
for _ in range(3):
    pd.make_backup()
print(json.dumps({'count': pd.list_backups()['count']}))
""")
    assert d["count"] == 3, d


def test_cli_prune_counts_only_real_backups():
    """cmd_backup 的 keep 只数真备份，不把 .sha256 算进去（P10 #69 根因）。"""
    env, bdir = _env()
    d = _run(env, """
import cli
for _ in range(4):
    cli.cmd_backup(keep=0, assume_yes=True)
cli.cmd_backup(keep=2, assume_yes=True)
lst = pd.list_backups()
print(json.dumps({'count': lst['count'],
                  'sha': len(list(iter(p for p in __import__('pathlib').Path(lst['dir']).glob('*.sha256'))))}))
""")
    assert d["count"] == 2, d          # 只留 2 份真备份
    assert d["sha"] == 2, d            # sha256 与之配平，不留孤儿


def test_restore_rejects_traversal():
    env, bdir = _env()
    d = _run(env, """
out = {}
for bad in ('../../evil.zip', '/etc/passwd', 'nope.zip', 'x.txt'):
    try:
        pd.restore_backup(bad); out[bad] = 'ACCEPTED'
    except (FileNotFoundError, ValueError):
        out[bad] = 'rejected'
print(json.dumps(out))
""")
    assert all(v == "rejected" for v in d.values()), d


def test_restore_works_and_keeps_prebackup():
    """恢复成功，且恢复前自动给现状备份（cmd_restore 保证）。"""
    env, bdir = _env()
    d = _run(env, """
b = pd.make_backup()
name = b['created']['name']
before = pd.list_backups()['count']
r = pd.restore_backup(name)
after = pd.list_backups()['count']
print(json.dumps({'ok': r['ok'], 'before': before, 'after': after}))
""")
    assert d["ok"] is True, d
    assert d["after"] >= d["before"], d   # 恢复前自动备份 → 份数不减


def test_suspicious_empty_backup_flagged():
    """22 字节空壳（PK\\x05\\x06）应被标记为可疑，前端禁止恢复。"""
    env, bdir = _env()
    d = _run(env, """
import pathlib
(bdirp := pathlib.Path(pd.list_backups()['dir'])).mkdir(parents=True, exist_ok=True)
(bdirp / 'brain-memory_19990101_000000.zip').write_bytes(b'PK\\x05\\x06' + b'\\x00' * 18)
items = pd.list_backups()['items']
hit = [x for x in items if x['name'].startswith('brain-memory_1999')]
print(json.dumps({'found': bool(hit), 'suspicious': hit[0]['suspicious'] if hit else None}))
""")
    assert d["found"] is True and d["suspicious"] is True, d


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
