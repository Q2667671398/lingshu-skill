# -*- coding: utf-8 -*-
"""审计剩余高危修复回归（本地不入库）。

盯住三条"静默毁数据 / 开后门"的风险：
  ① 云端 index.json 解析失败**不许**重建空清单回写（否则清空整个市场目录）
     —— 但"清单确实不存在"仍允许新建（首次发布）
  ② 拓展包与面板包**同等**校验 sha256（拓展解压即用，不校验等于远程代码后门）
  ③ `purge` 归档分支**先写软删除台账、再物理删除**（台账失败也不能真丢）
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p34-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:900])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


FAKE = '''
class _Fake:
    def __init__(self, raw):
        self.raw = raw
        self.puts = []
    def get(self, repo, path, token, branch):
        return self.raw
    def put(self, repo, path, token, branch, data, msg, author=None):
        self.puts.append((path, data))
'''


def test_corrupt_catalog_aborts_without_wiping():
    """① 清单坏了 → 抛错中止，且**绝不**写 index.json（否则整目录被清空）。"""
    home, env = _env()
    d = _run(env, '''
import panel_cloud as pc
''' + FAKE + '''
f = _Fake(b'{"panels": [{"name": "a"}, ')
og, op = pc._gitee_get, pc._gitee_put
pc._gitee_get, pc._gitee_put = f.get, f.put
raised = False
try:
    pc._push_one("gitee", "o/r", "t", "master", "mypanel", b"z", None, ".png",
                 {"name": "mypanel"}, "msg", kind_key="panels")
except ValueError as e:
    raised = True
finally:
    pc._gitee_get, pc._gitee_put = og, op
print(json.dumps({"raised": raised,
                  "index_written": any(p == "index.json" for p, _ in f.puts)}))
''')
    assert d["raised"] is True, f"清单坏了竟然没中止：{d}"
    assert d["index_written"] is False, f"清单坏了还写了 index.json（会清空目录）：{d}"


def test_missing_catalog_allows_first_publish():
    """①b 清单不存在 = 首次发布，应当允许新建。"""
    home, env = _env()
    d = _run(env, '''
import panel_cloud as pc
''' + FAKE + '''
f = _Fake(None)
og, op = pc._gitee_get, pc._gitee_put
pc._gitee_get, pc._gitee_put = f.get, f.put
try:
    pc._push_one("gitee", "o/r", "t", "master", "p2", b"z", None, ".png",
                 {"name": "p2"}, "msg", kind_key="panels")
finally:
    pc._gitee_get, pc._gitee_put = og, op
idx = [dd for p, dd in f.puts if p == "index.json"]
n = len(json.loads(idx[0]).get("panels") or []) if idx else -1
print(json.dumps({"index_written": bool(idx), "panels": n}))
''')
    assert d["index_written"] is True, d
    assert d["panels"] == 1, d


def test_extension_without_sha256_rejected():
    """② 拓展条目缺 sha256 → 拒绝（面板包早已如此）。"""
    home, env = _env()
    d = _run(env, '''
import panel_cloud as pc
ol = pc.cloud_list
pc.cloud_list = lambda force=False: {"panels": [], "extensions": [{"id": "ext1"}]}
msg = ""
try:
    pc._verify_sha256("ext1", b"x", kind_key="extensions")
except ValueError as e:
    msg = str(e)
pc.cloud_list = ol
print(json.dumps({"rejected": bool(msg), "msg": msg[:40]}, ensure_ascii=False))
''')
    assert d["rejected"] is True, f"缺 sha256 的拓展竟然通过：{d}"


def test_extension_sha_mismatch_rejected():
    """②b sha256 不匹配 → 拒绝。"""
    home, env = _env()
    d = _run(env, '''
import panel_cloud as pc
ol = pc.cloud_list
pc.cloud_list = lambda force=False: {"panels": [], "extensions": [
    {"id": "ext1", "sha256": "deadbeef"}]}
msg = ""
try:
    pc._verify_sha256("ext1", b"x", kind_key="extensions")
except ValueError as e:
    msg = str(e)
pc.cloud_list = ol
print(json.dumps({"rejected": bool(msg)}, ensure_ascii=False))
''')
    assert d["rejected"] is True, d


def test_extension_sha_ok_passes():
    """②c 匹配时必须放行（别把校验做成永久拒绝）。"""
    home, env = _env()
    d = _run(env, '''
import hashlib
import panel_cloud as pc
raw = b"payload"
h = hashlib.sha256(raw).hexdigest()
ol = pc.cloud_list
pc.cloud_list = lambda force=False: {"panels": [], "extensions": [{"id": "ext1", "sha256": h}]}
ok = True
try:
    pc._verify_sha256("ext1", raw, kind_key="extensions")
except Exception:
    ok = False
pc.cloud_list = ol
print(json.dumps({"passed": ok}))
''')
    assert d["passed"] is True, d


def test_purge_ledger_before_delete():
    """③ 源码顺序：_ledger_add 必须在 write_jsonl(archive) 之前。"""
    src = (ROOT / "scripts" / "memory.py").read_text(encoding="utf-8")
    i = src.find('reason="purge-archive"')
    assert i > 0, "没找到 purge-archive 分支"
    seg = src[max(0, i - 800):i + 200]
    led = seg.find("_ledger_add")
    wr = seg.find('write_jsonl(HOME / "archive.jsonl"')
    assert led != -1 and wr != -1, "定位失败"
    assert led < wr, "purge 归档分支仍是先删后写台账（台账失败就真丢）"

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
