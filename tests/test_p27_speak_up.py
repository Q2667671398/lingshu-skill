# -*- coding: utf-8 -*-
"""P1-3 主动搭话回归（本地不入库）。

钉住四道闸 + 验收线：
  ① `speak_up_prob=0` → 永不触发
  ② 这一轮是提问 → 不搭话
  ③ 冷却期内不重复
  ④ 理智 ≤30（情绪激动）→ 不搭话
  ⑤ 20 轮纯陈述 + 默认概率 → 至少搭话 1 次
  ⑥ 模板里必须带主题词（不是干巴巴固定话术）
  ⑦ CLI `--statement-file` 能读且用完删除
"""
from __future__ import annotations

import json
import os
import pathlib
import random
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _env():
    home = tempfile.mkdtemp(prefix="ls-p27-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return pathlib.Path(home), env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib,random;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\nimport speak_up as su\n"
              + code.strip("\n") + "\n")
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
    if r.returncode != 0 and "TimeoutError" in r.stderr.decode("utf-8", "replace") \
            and "写锁" in r.stderr.decode("utf-8", "replace"):
        # 测试环境里多个短命进程密集写同一个临时 HOME，偶发撞上锁超时；
        # 产品侧已有孤儿锁接管（ORPHAN_LOCK_GRACE），这里给一次重试机会。
        time.sleep(1.5)
        r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=timeout)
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


SEED_MEM = '''
import time as _t
for _i in range(6):
    for _try in range(3):
        try:
            mem.remember("关于灵枢面板与部署的讨论 %d：记得把状态写清楚" % _i,
                         kind="fact", importance=0.5, tags=["面板"], entities=["灵枢"])
            break
        except TimeoutError:
            if _try == 2:
                raise
            _t.sleep(1.5)
'''


def test_prob_zero_never_triggers():
    home, env = _env()
    d = _run(env, '''
core.config_set("speak_up_prob", 0)
''' + SEED_MEM + '''
hits = 0
for i in range(200):
    r = su.maybe("今天做了点事", now=1000000 + i * 100000)
    if r.get("triggered"):
        hits += 1
print(json.dumps({"hits": hits}))
''')
    assert d["hits"] == 0, d


def test_question_never_triggers():
    home, env = _env()
    d = _run(env, SEED_MEM + '''
core.config_set("speak_up_prob", 1.0)
out = {}
for label, text in (("问号", "这个怎么改？"), ("请求", "帮我看看这段代码"),
                    ("是否", "要不要现在就跑"), ("陈述", "今天把面板修好了")):
    out[label] = su.maybe(text, force=True, now=2000000)["triggered"]
print(json.dumps(out, ensure_ascii=False))
''')
    assert d["问号"] is False, d
    assert d["请求"] is False, d
    assert d["是否"] is False, d
    assert d["陈述"] is True, d


def test_cooldown_blocks_repeat():
    home, env = _env()
    d = _run(env, SEED_MEM + '''
core.config_set("speak_up_prob", 1.0)
core.config_set("speak_up_cooldown_min", 15)
t0 = 3000000
a = su.maybe("今天做了点事", now=t0)
b = su.maybe("又做了点事", now=t0 + 60)          # 1 分钟后：冷却中
c = su.maybe("还做了点事", now=t0 + 16 * 60)     # 16 分钟后：过冷却
print(json.dumps({"first": a["triggered"], "within": b["triggered"],
                  "after": c["triggered"], "reason": b.get("reason")}, ensure_ascii=False))
''')
    assert d["first"] is True, d
    assert d["within"] is False, d
    assert d["after"] is True, d
    assert "冷却" in str(d["reason"]), d


def test_low_rationality_blocks():
    home, env = _env()
    d = _run(env, SEED_MEM + '''
core.config_set("speak_up_prob", 1.0)
import emotion
emotion.rationality = lambda *a, **k: {"effective": 10}   # 情绪激动
r = su.maybe("今天做了点事", now=4000000)
print(json.dumps({"triggered": r["triggered"], "reason": r.get("reason")}, ensure_ascii=False))
''')
    assert d["triggered"] is False, d
    assert "理智" in str(d["reason"]) or "激动" in str(d["reason"]), d


def test_twenty_statement_turns_at_least_one():
    """验收线：20 轮纯陈述 + 默认概率 → 至少搭话 1 次。"""
    home, env = _env()
    d = _run(env, SEED_MEM + '''
core.config_set("speak_up_prob", 0.10)
core.config_set("speak_up_cooldown_min", 0)      # 冷却另有用例，这里只测概率
rng = random.Random(20261125)
hits, texts = 0, []
t = 5000000
for i in range(20):
    t += 60
    r = su.maybe("第%d轮：今天一直在写代码" % i, rng=rng, now=t)
    if r.get("triggered"):
        hits += 1
        texts.append(r["text"])
print(json.dumps({"hits": hits, "texts": texts[:3]}, ensure_ascii=False))
''')
    assert d["hits"] >= 1, f"20 轮纯陈述一次都没搭话：{d}"
    assert d["hits"] <= 10, f"20 轮搭话 {d['hits']} 次，太吵了：{d}"


def test_template_contains_topic():
    home, env = _env()
    d = _run(env, SEED_MEM + '''
core.config_set("speak_up_prob", 1.0)
r = su.maybe("今天做了点事", force=True, now=6000000)
print(json.dumps({"text": r.get("text"), "topic": r.get("topic")}, ensure_ascii=False))
''')
    assert d["text"], d
    assert d["topic"], d
    assert d["topic"] in d["text"], f"模板里没有主题词：{d}"
    assert len(d["text"]) <= 40, f"搭话太长（应短句）：{d}"


def test_no_topic_stays_silent():
    """库太空、抽不到主题词时宁可不说，也不说空洞的固定话术。"""
    home, env = _env()
    d = _run(env, '''
core.config_set("speak_up_prob", 1.0)
su._topic_from_recent = lambda: ""      # 确定性：模拟"抽不到话题词"
r = su.maybe("今天做了点事", force=True, now=7000000)
print(json.dumps({"triggered": r["triggered"], "reason": r.get("reason")}, ensure_ascii=False))
''')
    assert d["triggered"] is False, d
    assert "主题词" in str(d["reason"]), d


def test_cli_statement_file():
    home, env = _env()
    _run(env, SEED_MEM + 'print(json.dumps({"ok":1}))')
    # 模拟插件命名：lingshu- 前缀 + 系统临时目录（清理逻辑只删自家临时文件）
    import tempfile as _tf
    stmt = pathlib.Path(_tf.gettempdir()) / ("lingshu-stmt-" + str(os.getpid()) + ".txt")
    stmt.write_text("今天把面板和部署都修好了", encoding="utf-8")
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "speak-up",
                        "--statement-file", str(stmt), "--force", "--json"],
                       capture_output=True, env=env, timeout=180)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[:300]
    d = json.loads([l for l in r.stdout.decode("utf-8", "replace").splitlines()
                    if l.strip().startswith("{")][-1])
    assert d.get("triggered") is True, d
    assert not stmt.exists(), "临时 statement 文件用完应删除"


def test_config_defaults_and_settings():
    home, env = _env()
    d = _run(env, '''
import panel_settings as ps
items = {i["key"]: i for i in ps.all_items()}
print(json.dumps({"prob": core.load_config().get("speak_up_prob"),
                  "cd": core.load_config().get("speak_up_cooldown_min"),
                  "in_settings": ("speak_up_prob" in items
                                  and "speak_up_cooldown_min" in items)}))
''')
    assert abs(float(d["prob"]) - 0.10) < 1e-9, d
    assert int(d["cd"]) == 15, d
    assert d["in_settings"] is True, d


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
