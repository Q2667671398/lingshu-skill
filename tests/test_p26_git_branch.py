# -*- coding: utf-8 -*-
"""P1-4 Git 分支感知回归（本地不入库）。

钉住：
  ① 探测：git 仓库能拿到分支名；非 git 目录返回 ""；带缓存
  ② 记录：remember 写入 branch 字段；关掉 git_branch_memory 就不写
  ③ 降权：跨分支记忆分数 ×0.5（验收线"降权 ≥50%"），同分支不动
  ④ 非 git 目录行为不变（不降权、不写字段）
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


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)


_BASE = {}


def _repo_with_branches() -> pathlib.Path:
    """造一个带 main/feature 两个分支的仓库。"""
    repo = pathlib.Path(tempfile.mkdtemp(prefix="ls-git-"))
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    # 默认分支名因 git 版本/配置而异（main / master）——取实际值，别硬编码
    base = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    _BASE[str(repo)] = base
    return repo


def _env(home):
    return dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")


def _init_home():
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p26-"))
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=_env(home), timeout=90)
    return home


def _run(env, code, cwd=None, timeout=300):
    script = ("import sys,json,pathlib,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\n" + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env,
                       cwd=str(cwd) if cwd else None, timeout=timeout)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", "replace")[:800])
    out = r.stdout.decode("utf-8-sig", "replace").strip()
    for line in reversed(out.splitlines()):
        s = line.strip()
        if s.startswith(("{", "[")):
            try:
                return json.loads(s)
            except Exception:
                continue
    raise AssertionError("无 JSON：" + out[-300:])


def test_detect_branch_in_git_repo():
    repo = _repo_with_branches()
    home = _init_home()
    d = _run(_env(home), '''
print(json.dumps({"branch": mem._git_branch()}))
''', cwd=repo)
    assert d["branch"] == "feature", d


def test_non_git_dir_returns_empty():
    plain = pathlib.Path(tempfile.mkdtemp(prefix="ls-nogit-"))
    home = _init_home()
    d = _run(_env(home), '''
print(json.dumps({"branch": mem._git_branch()}))
''', cwd=plain)
    assert d["branch"] == "", d


def test_remember_records_branch():
    repo = _repo_with_branches()
    home = _init_home()
    d = _run(_env(home), '''
rec, _ = mem.remember("分支记录测试", kind="fact", importance=0.5)
print(json.dumps({"branch": rec.get("branch"),
                  "saved": (mem.fetch(rec["id"]).get("memory") or {}).get("branch")}))
''', cwd=repo)
    assert d["branch"] == "feature", d
    assert d["saved"] == "feature", d


def test_branch_memory_can_be_disabled():
    repo = _repo_with_branches()
    home = _init_home()
    d = _run(_env(home), '''
core.config_set("git_branch_memory", False)
rec, _ = mem.remember("关掉分支记录测试", kind="fact", importance=0.5)
print(json.dumps({"branch": rec.get("branch")}))
''', cwd=repo)
    assert d["branch"] in (None, ""), d


def test_cross_branch_downweighted_by_half():
    """核心验收：跨分支记忆的分数必须是同分支的 50%。"""
    repo = _repo_with_branches()
    home = _init_home()
    # 在 feature 分支记一条
    d1 = _run(_env(home), '''
rec, _ = mem.remember("部署脚本用 make deploy 走灰度（feature 分支记的首条）", kind="fact", importance=0.8)
print(json.dumps({"id": rec["id"], "branch": rec.get("branch")}))
''', cwd=repo)
    assert d1["branch"] == "feature", d1
    # 切到 main，另记一条同内容（用来对比：它属于 main）
    _git(repo, "checkout", "-q", _BASE.get(str(repo), "main"))
    d2 = _run(_env(home), '''
rec, _ = mem.remember("部署脚本用 make deploy 走灰度（master 分支记的第二条）", kind="fact", importance=0.8)
print(json.dumps({"id": rec["id"], "branch": rec.get("branch")}))
''', cwd=repo)
    assert d2["branch"] == _BASE.get(str(repo), "main"), d2
    # 在 main 上召回：main 那条应高于 feature 那条，且 feature 的分约等于一半
    d3 = _run(_env(home), '''
res = mem.recall("部署脚本 make deploy 灰度", k=5, mode="fast", strengthen=False)
rows = [{"id": m.get("id"), "branch": m.get("branch"), "score": round(s, 4)}
        for m, s, _p in res]
print(json.dumps({"rows": rows, "cur": mem._git_branch()}))
''', cwd=repo)
    by_branch = {}
    for r in d3["rows"]:
        by_branch.setdefault(r["branch"], []).append(r["score"])
    base = _BASE.get(str(repo), "main")
    assert base in by_branch and "feature" in by_branch, d3
    sm, sf = max(by_branch[base]), max(by_branch["feature"])
    ratio = sf / sm if sm else 0
    assert 0.4 <= ratio <= 0.6, f"跨分支分数比 {ratio:.2f}（应≈0.5，即降权 50%）：{d3}"
    assert d3["cur"] == base, d3


def test_non_git_behaviour_unchanged():
    """非 git 目录：不写 branch、不降权（分数应接近满额）。"""
    plain = pathlib.Path(tempfile.mkdtemp(prefix="ls-plain-"))
    home = _init_home()
    d = _run(_env(home), '''
rec, _ = mem.remember("非 git 目录里的记忆内容", kind="fact", importance=0.8)
res = mem.recall("非 git 目录里的记忆内容", k=3, mode="fast", strengthen=False)
print(json.dumps({"branch": rec.get("branch"),
                  "scores": [round(s, 4) for _m, s, _p in res]}))
''', cwd=plain)
    assert d["branch"] in (None, ""), d
    assert d["scores"] and d["scores"][0] > 0, d


def test_branch_cache_used():
    """同目录连续探测应命中缓存（不重复 spawn git）。"""
    repo = _repo_with_branches()
    home = _init_home()
    d = _run(_env(home), '''
mem._git_branch()          # 先填缓存
before = len(mem._BRANCH_CACHE)
b1 = mem._git_branch()
b2 = mem._git_branch()
print(json.dumps({"same": b1 == b2, "cache_n": before, "branch": b1}))
''', cwd=repo)
    assert d["same"] is True, d
    assert d["cache_n"] >= 1, d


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
