# -*- coding: utf-8 -*-
"""记忆写入脱敏回归（本地不入库）。

背景：`core.redact()` 从 v3.02 就有，docstring 也写明"用于记忆写入（capture/remember）
与运行日志"，但 `make_record()` **从未调用它** —— 于是对话里出现的 API key / 私钥
会被明文写进 hippocampus.jsonl，而备份默认**不加密**，凭据随记忆一起落地。

现在 `make_record` 落盘前统一过 `core.redact()`。本测试同时守住两件事：
  ① 该脱的全脱（含 sk-proj / URL 凭据 / PEM 私钥块这些新补的形态）
  ② **不该动的一个不动**（中文正文不能被 kv-secret 误吞）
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p36-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\n" + code.strip("\n") + "\n")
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


SECRETS = [
    ("sk-proj", "我的 key 是 sk-proj-abcdefghijklmnopqrstuvwxyz0123 别外传"),
    ("npm", "npm_abcdefghijklmnopqrstuvwxyz0123456789"),
    ("github_pat", "github_pat_abcdefghijklmnopqrstuvwxyz0123"),
    ("ghp", "ghp_abcdefghijklmnopqrstuvwxyz0123456789"),
    ("slack", "xoxb-1234567890-abcdefghij"),
    ("aws", "AKIAIOSFODNN7EXAMPLE"),
    ("bearer", "Bearer eyJhbGciOiJIUzI1NiJ9abcdefghijklmnop"),
    ("url-cred", "连 postgres://admin:S3cretPass@db.local/x 失败"),
    ("url-token", "打开 https://api.x.com/v1?access_token=abcdef123456789 看看"),
    ("private-key", "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234\n"
                    "-----END RSA PRIVATE KEY-----"),
]

SAFE = [
    "用户说他忘了密码，让我帮他重置一下",
    "把 token 加到请求头里就行",
    "token: 加到请求头就行",
    "打开 https://example.com/docs 看看",
    "这个 password_check() 每次都返回 False",
    "讨论一下 API key 该怎么保管",
]


def test_all_secret_shapes_redacted():
    """十种凭据形态全部脱敏。"""
    home, env = _env()
    d = _run(env, '''
cases = %s
res = {}
for name, text in cases:
    res[name] = (core.redact(text) != text)
print(json.dumps(res))
''' % json.dumps([[n, t] for n, t in SECRETS], ensure_ascii=False))
    missing = [n for n, ok in d.items() if not ok]
    assert not missing, f"这些形态没被脱敏：{missing}"


def test_plain_text_untouched():
    """正常文本一个字都不许改（误伤比漏掉更难查）。"""
    home, env = _env()
    d = _run(env, '''
cases = %s
bad = []
for t in cases:
    if core.redact(t) != t:
        bad.append([t, core.redact(t)])
print(json.dumps({"bad": bad}, ensure_ascii=False))
''' % json.dumps(SAFE, ensure_ascii=False))
    assert not d["bad"], f"正常文本被误改：{d['bad']}"


def test_remember_never_stores_plaintext():
    """端到端：remember 之后库里的文本不含明文。"""
    home, env = _env()
    d = _run(env, '''
tok = "sk-proj-ZZZZsecretsecretsecret1234567890"
rec, _ = mem.remember("这是我的 key " + tok + " 千万别丢", kind="fact")
rows = mem.load_all()
hit = [m for m in rows if tok in str(m.get("text") or "")]
print(json.dumps({"returned_clean": tok not in rec["text"],
                  "stored_plaintext": len(hit),
                  "has_mark": "REDACTED" in rec["text"]}))
''')
    assert d["returned_clean"] is True, d
    assert d["stored_plaintext"] == 0, f"库里仍有明文：{d}"
    assert d["has_mark"] is True, d


def test_disk_file_has_no_plaintext():
    """直接读盘确认（不信内存对象）。"""
    home, env = _env()
    tok = "sk-proj-DISKCHECKsecretsecret1234567890"
    _run(env, '''
mem.remember("盘上检查 %s", kind="fact")
print(json.dumps({"ok": True}))
''' % tok)
    for name in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl"):
        f = home / name
        if f.is_file():
            txt = f.read_text(encoding="utf-8", errors="replace")
            assert tok not in txt, f"{name} 里仍有明文 token"


def test_single_implementation():
    """只允许一套脱敏实现：memory.py 不得再自定义 _redact_secrets。"""
    mem_src = (ROOT / "scripts" / "memory.py").read_text(encoding="utf-8")
    assert "_redact_secrets" not in mem_src, \
        "memory.py 里又出现了自定义脱敏（应统一用 core.redact）"
    assert "redact(text)" in mem_src, "make_record 没有调用 core.redact()"
    core_src = (ROOT / "scripts" / "core.py").read_text(encoding="utf-8")
    assert "def redact(" in core_src, "core.redact 不见了"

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
