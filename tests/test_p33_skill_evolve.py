# -*- coding: utf-8 -*-
"""P2-2 技能自我进化回归（本地不入库）。

钉住：
  ① 只认 `skill:<name>` / `skill/<name>` 标签，且同一技能 **≥2 条**才产贴士
  ② 只写**已存在**的技能目录，绝不新建（防错标签造出假技能）
  ③ 追加模式 + 按正文 sha256 去重（重复 self-review 不刷屏）
  ④ 贴士正文引用记忆索引原文，不臆造
  ⑤ `dry_run` 不落盘
  ⑥ self_review 的返回体里有 skill_evolve；doctor 有 skill-evolve 一项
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
    home = pathlib.Path(tempfile.mkdtemp(prefix="ls-p33-"))
    env = dict(os.environ, BRAIN_MEMORY_HOME=str(home), PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,time,os;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem, growth\n" + code.strip("\n") + "\n")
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


SETUP_SKILL = '''
sd = growth.SKILLS_DIR / "demo-skill"
sd.mkdir(parents=True, exist_ok=True)
(sd / "SKILL.md").write_text("---\\nname: demo-skill\\nversion: 1.0\\n---\\n# d\\n", encoding="utf-8")
'''


def test_needs_two_memories():
    """只有 1 条相关记忆时不出贴士（单条不足以成经验）。"""
    home, env = _env()
    d = _run(env, SETUP_SKILL + '''
mem.remember("用 demo-skill 忘了建目录", kind="mistake", importance=0.7,
             tags=["skill:demo-skill"])
r = growth.skill_evolve(days=7)
sd = growth.SKILLS_DIR / "demo-skill"
print(json.dumps({"skills": len(r.get("skills") or []),
                  "written": r.get("total_written"),
                  "file": (sd / growth.TIPS_FILENAME).is_file()}))
''')
    assert d["skills"] == 0, d
    assert d["written"] == 0, d
    assert d["file"] is False, d


def test_two_memories_generate_tips():
    home, env = _env()
    d = _run(env, SETUP_SKILL + '''
mem.remember("用 demo-skill 时忘了先建目录，直接跑就报路径不存在", kind="mistake",
             importance=0.7, tags=["skill:demo-skill"])
mem.remember("demo-skill 的 --force 会覆盖已有文件", kind="mistake",
             importance=0.6, tags=["skill/demo-skill"])
r = growth.skill_evolve(days=7)
sd = growth.SKILLS_DIR / "demo-skill"
tf = sd / growth.TIPS_FILENAME
txt = tf.read_text(encoding="utf-8") if tf.is_file() else ""
print(json.dumps({"written": r.get("total_written"), "file": tf.is_file(),
                  "has_heading": "灵枢给这个技能的贴士" in txt,
                  "mentions": "忘了先建目录" in txt,
                  "no_invent": "幻觉" not in txt}, ensure_ascii=False))
''')
    assert d["written"] == 2, d
    assert d["file"] is True, d
    assert d["has_heading"] is True, d
    assert d["mentions"] is True, "贴士没有引用记忆原文"
    assert d["no_invent"] is True, d


def test_no_new_skill_dir_created():
    """记忆里标了不存在的技能名 → 跳过，绝不新建目录。"""
    home, env = _env()
    d = _run(env, '''
mem.remember("ghost-skill 用起来有问题一", kind="mistake", importance=0.6,
             tags=["skill:ghost-skill"])
mem.remember("ghost-skill 用起来有问题二", kind="mistake", importance=0.6,
             tags=["skill:ghost-skill"])
r = growth.skill_evolve(days=7)
ghost = growth.SKILLS_DIR / "ghost-skill"
sk = (r.get("skills") or [{}])[0]
print(json.dumps({"dir_exists": ghost.exists(), "skipped": sk.get("skipped"),
                  "written": r.get("total_written")}, ensure_ascii=False))
''')
    assert d["dir_exists"] is False, "不该为不存在的技能新建目录"
    assert d["written"] == 0, d
    assert d["skipped"], d


def test_append_is_deduped():
    """重复跑 self-review 不重复写同样内容（按正文 sha256 去重）。"""
    home, env = _env()
    d = _run(env, SETUP_SKILL + '''
mem.remember("用 demo-skill 忘了建目录会报错", kind="mistake", importance=0.7,
             tags=["skill:demo-skill"])
mem.remember("demo-skill 的 --force 会覆盖文件", kind="mistake", importance=0.6,
             tags=["skill:demo-skill"])
a = growth.skill_evolve(days=7)
b = growth.skill_evolve(days=7)
sd = growth.SKILLS_DIR / "demo-skill"
txt = (sd / growth.TIPS_FILENAME).read_text(encoding="utf-8")
print(json.dumps({"first": a.get("total_written"), "second": b.get("total_written"),
                  "lines": txt.count("- 踩过的坑")}, ensure_ascii=False))
''')
    assert d["first"] == 2, d
    assert d["second"] == 0, f"第二次又写了 {d['second']} 条（去重失效）"
    assert d["lines"] == 2, d


def test_dry_run_does_not_write():
    home, env = _env()
    d = _run(env, SETUP_SKILL + '''
mem.remember("用 demo-skill 忘了建目录", kind="mistake", importance=0.7,
             tags=["skill:demo-skill"])
mem.remember("demo-skill --force 覆盖文件", kind="mistake", importance=0.6,
             tags=["skill:demo-skill"])
r = growth.skill_evolve(days=7, dry_run=True)
sd = growth.SKILLS_DIR / "demo-skill"
print(json.dumps({"tips": (r.get("skills") or [{}])[0].get("tips"),
                  "written": r.get("total_written"),
                  "file": (sd / growth.TIPS_FILENAME).is_file()}))
''')
    assert d["tips"] == 2, d
    assert d["written"] == 0, d
    assert d["file"] is False, d


def test_cli_and_doctor():
    home, env = _env()
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "skill-evolve", "--json"],
                       capture_output=True, env=env, timeout=180)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[:300]
    out = r.stdout.decode("utf-8", "replace")
    assert '"ok": true' in out or '"ok":true' in out, out[:300]

    r2 = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "doctor", "--json"],
                        capture_output=True, env=env, timeout=300)
    data = json.loads(r2.stdout.decode("utf-8", "replace"))
    names = [c["name"] for c in data.get("checks") or []]
    assert "skill-evolve" in names, names


def test_self_review_reports_skill_evolve():
    home, env = _env()
    d = _run(env, '''
r = growth.self_review(force=True, days=2)
print(json.dumps({"has": isinstance(r.get("skill_evolve"), dict),
                  "ok": (r.get("skill_evolve") or {}).get("ok")}))
''')
    assert d["has"] is True, d
    assert d["ok"] is True, d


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
