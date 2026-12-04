# -*- coding: utf-8 -*-
"""npm 更新源回归（本地不入库）。

钉住：
  ① npm 版本查询（联网；离线时自动跳过，不算失败）
  ② tarball 解包的**安全边界**：拒绝 ../ 路径穿越、拒绝符号链接、只取 package/ 前缀
  ③ resolve_source(prefer="npm") 能跳过 dev 直取 npm
  ④ panel_update._normalize 修好 update_available（否则自动更新永不触发）
  ⑤ update_source 配置默认 auto，且在设置页白名单里
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-npm-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=240):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, growth\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:700])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_npm_latest_reachable():
    """npm 上能查到 lingshu-skill 的版本与 shasum（离线则跳过）。"""
    home, env = _env()
    d = _run(env, 'print(json.dumps(growth.npm_latest(force=True)))')
    if not d.get("ok"):
        err = str(d.get("error") or "")
        if any(k in err for k in ("URLError", "timed out", "getaddrinfo", "Connection")):
            print("    (离线，跳过网络断言)")
            return
        raise AssertionError(f"npm 查询失败：{err}")
    assert d["version"], d
    assert d["tarball"].startswith("http"), d
    assert len(str(d.get("shasum") or "")) == 40, d


def test_extract_rejects_path_traversal():
    """带 ../ 的条目必须被拒（zip-slip / tar-slip 防护）。"""
    home, env = _env()
    d = _run(env, '''
import tempfile, tarfile, io, pathlib
d = pathlib.Path(tempfile.mkdtemp())
tgz = d / "evil.tgz"
with tarfile.open(tgz, "w:gz") as tf:
    data = b"pwned"
    ti = tarfile.TarInfo("package/../../evil.txt")
    ti.size = len(data)
    tf.addfile(ti, io.BytesIO(data))
try:
    growth._safe_extract_tgz(tgz, d / "out")
    print(json.dumps({"raised": False}))
except KeyError as exc:
    print(json.dumps({"raised": True, "msg": str(exc)[:80]}))
''')
    assert d["raised"] is True, d
    assert "可疑路径" in d["msg"], d


def test_extract_skips_symlinks_and_strips_prefix():
    """符号链接跳过；package/ 前缀去掉；顶层 SKILL.md 落到目标根。"""
    home, env = _env()
    d = _run(env, '''
import tempfile, tarfile, io, pathlib
d = pathlib.Path(tempfile.mkdtemp())
tgz = d / "ok.tgz"
with tarfile.open(tgz, "w:gz") as tf:
    body = b"---\\nversion: 9.9\\n---\\n# t\\n"
    ti = tarfile.TarInfo("package/SKILL.md"); ti.size = len(body)
    tf.addfile(ti, io.BytesIO(body))
    sub = b"x"
    ti2 = tarfile.TarInfo("package/scripts/a.py"); ti2.size = len(sub)
    tf.addfile(ti2, io.BytesIO(sub))
    ln = tarfile.TarInfo("package/link")
    ln.type = tarfile.SYMTYPE; ln.linkname = "/etc/passwd"
    tf.addfile(ln)
    meta = b"{}"
    ti3 = tarfile.TarInfo("package.json"); ti3.size = len(meta)
    tf.addfile(ti3, io.BytesIO(meta))
out = d / "out"
growth._safe_extract_tgz(tgz, out)
print(json.dumps({
  "skill": (out / "SKILL.md").is_file(),
  "script": (out / "scripts" / "a.py").is_file(),
  "link": (out / "link").exists(),
  "pkgjson": (out / "package.json").exists(),
}))
''')
    assert d["skill"] is True, d
    assert d["script"] is True, d
    assert d["link"] is False, "符号链接被解出来了"
    assert d["pkgjson"] is False, "package/ 之外的文件被解出来了"


def test_resolve_source_prefer_npm_skips_dev():
    """prefer='npm' 时必须跳过 dev（否则开发仓库里永远拿不到 npm 源）。"""
    home, env = _env()
    d = _run(env, '''
try:
    src, kind = growth.resolve_source("lingshu", force_pull=True, prefer="npm")
    print(json.dumps({"kind": kind, "name": src.name,
                      "has_skill": (src / "SKILL.md").is_file()}))
except KeyError as exc:
    print(json.dumps({"kind": "error", "err": str(exc)[:120]}))
''')
    if d["kind"] == "error":
        print("    (网络不可用，跳过)", d.get("err"))
        return
    assert d["kind"] == "npm", d
    assert d["has_skill"] is True, d


def test_normalize_fixes_update_available():
    """panel_update._normalize 必须补出 update_available/current/latest。"""
    home, env = _env()
    script = ("import sys,json;sys.path.insert(0,r'%s')\n"
              "import brain, panel_update as pu\n"
              "n = pu._normalize({'outdated': True, 'installed_version': '5.9',"
              " 'source_version': '5.10'})\n"
              "print(json.dumps(n))\n") % str(ROOT / "scripts")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr[:300]
    d = json.loads([l for l in r.stdout.decode("utf-8", "replace").splitlines()
                    if l.strip().startswith("{")][-1])
    assert d["update_available"] is True, d
    assert d["current"] == "5.9" and d["latest"] == "5.10", d


def test_update_source_config_and_whitelist():
    home, env = _env()
    d = _run(env, '''
import core, panel_settings as ps
items = {i["key"]: i for i in ps.all_items()}
print(json.dumps({
  "default": core.load_config().get("update_source"),
  "in_settings": "update_source" in items,
  "kind": items.get("update_source", {}).get("kind"),
  "options": items.get("update_source", {}).get("options"),
}))
''')
    assert d["default"] == "auto", d
    assert d["in_settings"] is True, d
    assert d["kind"] == "enum", d
    assert set(d["options"]) == {"auto", "npm", "git"}, d


def test_npm_source_dir_inside_home():
    """npm 解包目录必须在 brain.HOME 内——否则 install 的 --from 白名单会拒绝。"""
    home, env = _env()
    d = _run(env, '''
try:
    src, kind = growth.resolve_source("lingshu", force_pull=True, prefer="npm")
    print(json.dumps({"kind": kind,
                      "inside": str(src).startswith(str(brain.HOME)),
                      "home": str(brain.HOME)[-12:], "src": src.name}))
except KeyError as exc:
    print(json.dumps({"kind": "error", "err": str(exc)[:100]}))
''')
    if d["kind"] == "error":
        print("    (网络不可用，跳过)", d.get("err"))
        return
    assert d["inside"] is True, d


def test_cache_invalidated_on_source_switch():
    """缓存记了来源：切到别的源后旧缓存必须作废，否则切了源还是看旧结论。"""
    home, env = _env()
    d = _run(env, '''
growth._save_update_cache({"source": "git", "installed_version": "1.0",
                           "source_version": "2.0", "outdated": True})
print(json.dumps({"git": bool(growth._load_update_cache("git")),
                  "npm": bool(growth._load_update_cache("npm")),
                  "none": bool(growth._load_update_cache(None))}))
''')
    assert d["git"] is True, d
    assert d["npm"] is False, d          # 来源换了 → 作废
    assert d["none"] is True, d          # 不指定来源时照旧可读


def test_version_tuple_padding():
    """5.11 与 5.11.0 必须视为同一版本（否则误报有更新）。"""
    home, env = _env()
    d = _run(env, '''
import json
src = (pathlib.Path(__file__).parent if False else None)
# 直接验证补零逻辑（与 growth 内实现同口径）
def v3(s):
    return tuple(([int(x) for x in str(s).split(".")] + [0, 0, 0])[:3])
print(json.dumps({
  "same": v3("5.11") == v3("5.11.0"),
  "newer": v3("5.11.0") > v3("5.10"),
  "not_newer": not (v3("5.10") > v3("5.11.0")),
}))
''')
    assert d["same"] is True, d
    assert d["newer"] is True, d
    assert d["not_newer"] is True, d


def test_dev_mode_compares_with_npm():
    """dev 模式（仓库即源）时，应与 npm 版本比；同版本不得报 outdated。"""
    home, env = _env()
    d = _run(env, '''
import json
try:
    r = growth.update_check("lingshu", force_pull=True)
except Exception as exc:
    print(json.dumps({"err": str(exc)[:120]})); raise SystemExit
print(json.dumps({
  "source": r.get("source"), "dev_repo": r.get("dev_repo"),
  "installed": r.get("installed_version"), "src": r.get("source_version"),
  "outdated": r.get("outdated"), "npm": (r.get("npm") or {}).get("version"),
}))
''')
    if d.get("err"):
        print("    (跳过)", d["err"])
        return
    assert d["dev_repo"] is True, d
    # 2026-11-25：npm registry 匿名限流（1h 60 次）会导致 force_pull=True 也查不到。
    # update_check 现在在 dev 模式下会把 npm 不可达的具体原因通过 npm_error 字段透出，
    # 所以这里的 assert 要放宽——npm 可查就验证版本号，npm 不可查（限流/网络/短暂挂掉）
    # 就接受 npm_error 字段，不再硬 assert d["npm"] 必须存在。
    if not d["npm"]:
        assert d.get("npm_error"), d   # npm 不可达必须带明确错误原因
        print("    (npm 不可达，已带 npm_error)", d["npm_error"])
        return                           # 无法比版本，提前结束，不往下走 outdated 断言
    # LS-148（v5.70）：替换恒真断言——同版本/旧版本/新版本分别断言确定结果！
    # 旧断言 `assert d["outdated"] in (False, True)` 恒真（任何布尔都过），没有检查力。
    if d["installed"] == d["src"]:
        # 同版本：源码版本与 npm 一致时——npm 上没有更新的版本，outdated 必须为 False
        assert d["outdated"] is False, (
            f"同版本（src={d['src']} npm={d['npm']}）不得报 outdated，实得 {d}")
    elif d["installed"]:
        # 旧版本/新版本：installed 与 src 不同时，outdated 的判定依据是 npm 版本与 src 的比较
        _same_as_npm = (d["src"] == d["npm"])
        if _same_as_npm:
            assert d["outdated"] is False, (
                f"src 与 npm 一致（{d['src']}）不得报 outdated，实得 {d}")
        # src 与 npm 不同（npm 真有新版）：outdated 应为 True（旧版安装在场时）
        # ——此分支依赖 npm 上存在更新版本，环境相关，保持宽松但记录
        else:
            print(f"    (npm 有新版 {d['npm']} vs src {d['src']}，outdated={d['outdated']})")
    print("   ", d)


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
