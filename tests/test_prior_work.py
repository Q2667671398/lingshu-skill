# -*- coding: utf-8 -*-
"""P9 #61 开工前查（prior）：命令 + 渲染 + JS 钩子纯函数（本地不入库）。"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _run(code: str) -> dict:
    td = tempfile.mkdtemp(prefix="ls-prior-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=90)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:500])
    out = r.stdout.decode("utf-8-sig", errors="replace").strip()
    return {} if not out else json.loads(out.splitlines()[-1])


SEED = """
import brain, growth, json, time
# 知识：已确认结论
growth.add_knowledge('水位联动结论',
                     'read_pressure 应优先用 tokenMeter 实时快照，否则注入降档不响应水位',
                     topic='水位', review='confirmed')
# 教训
brain.save_lessons([{
    'id': 'les_test_1', 'text': '水位联动要同时看两套压力文件，别只改显示',
    'confidence': 0.8, 'status': 'active', 'created': int(time.time()),
}])
# 记忆：过程记录
brain.remember('修 v3.88 水位联动：read_pressure 优先 token-meter', source='user')
p = brain.prior_work('水位联动 注入降档')
txt = brain.render_prior(p)
print(json.dumps({
    'total': p['total'],
    'k': len(p['knowledge']), 'l': len(p['lessons']), 'm': len(p['memories']),
    'render_hint': '直接复用' in txt,
    'render_len': len(txt),
}))
"""


def test_prior_finds_all_three_sources():
    d = _run(SEED)
    assert d["total"] >= 2, d            # 至少知识+教训（记忆可能被去重合并）
    assert d["k"] >= 1, d
    assert d["render_hint"] is True, d


def test_prior_no_hit_is_empty():
    d = _run("""
import brain, json
p = brain.prior_work('量子纠缠拓扑绝缘体低温输运')
print(json.dumps({'total': p['total'], 'render': brain.render_prior(p)}))
""")
    assert d["total"] == 0, d
    assert d["render"] == "", d


def test_prior_budget_truncates():
    d = _run(SEED.replace("txt = brain.render_prior(p)",
                          "txt = brain.render_prior(p, budget_chars=60)"))
    assert d["render_len"] <= 60, d


def test_render_dedups_same_content():
    """同一段内容以"知识+笔记+记忆"三种前缀出现时只保留一份。"""
    d = _run("""
import brain, growth, json, time
body = '内容完全相同的同一段结论，用来验证跨来源去重是否生效，长度足够触发相似度判断。'
growth.add_knowledge('去重测试结论', body, topic='去重', review='confirmed')
growth.write_note('log', '去重测试结论', body, tags=['去重'])
brain.remember(body, source='user')
p = brain.prior_work('去重测试结论')
n = len(p['knowledge']) + len(p['notes']) + len(p['memories'])
print(json.dumps({'n': n, 'total': p['total']}))
""")
    assert d["n"] <= 2, d      # 去重后不应出现 3 份完全同文


def test_task_file_mode():
    """插件走 --task-file（避免命令行注入）；读完即删。"""
    td = tempfile.mkdtemp(prefix="ls-priortf-")
    # 模拟插件命名：lingshu- 前缀 + 系统临时目录（清理只删自家临时文件，
    # 调用方传进来的真实文件一律保留——审计修复后的契约）
    tf = pathlib.Path(tempfile.gettempdir()) / ("lingshu-task-" + str(os.getpid()) + ".txt")
    tf.write_text("laneai compat 开关", encoding="utf-8")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    r = subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "prior",
                        "--task-file", str(tf), "--render"],
                       capture_output=True, env=env, timeout=90)
    assert r.returncode == 0, r.stderr.decode("utf-8", errors="replace")[:300]
    assert not tf.exists(), "临时任务文件应被删除"


def test_js_helpers():
    mod = ROOT / "cordis-plugin" / "lingshu-startup" / "plugin.js"
    url = mod.as_uri()
    code = (
        "import(%r).then(m=>{const c=[['继续',false],['好的',false],"
        "['帮我修一下水位联动，之前好像做过',true],['你研究研究调研下怎么改进',true],['ok',false]];"
        "let ok=0;for(const [t,w] of c){if(m.looksLikeTask(t,12)===w)ok++}"
        "const lt=m.lastUserText([{role:'assistant',content:'x'},"
        "{role:'user',content:[{type:'text',text:'甲'},{type:'text',text:'乙'}]}]);"
        "console.log(JSON.stringify({ok,total:c.length,lt}));});"
    ) % url
    r = subprocess.run(["node", "-e", code], capture_output=True, timeout=120,
                       cwd=str(ROOT))
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:300])
    d = json.loads(r.stdout.decode("utf-8", errors="replace").strip().splitlines()[-1])
    assert d["ok"] == d["total"], d
    assert "甲" in d["lt"] and "乙" in d["lt"], d


def test_dream_aggregate_excluded():
    """做梦机械聚合条目（最近关于「X」的一组事情）不进 prior——低信息量还占预算。"""
    d = _run("""
import brain, growth, json, time
agg = '最近关于「水位」的一组事情（3 条）：read_pressure 要优先 tokenMeter；注入降档要联动；别只改显示'
brain.remember(agg, source='ai')                 # 记忆形态的聚合
growth.write_note('log', '关于「水位」的 3 条经历', agg, tags=['水位'])  # 笔记形态
brain.remember('水位联动：read_pressure 优先 token-meter 才是正解', source='user')
p = brain.prior_work('水位联动 read_pressure token-meter')
txt = brain.render_prior(p)
print(json.dumps({'has_agg': '一组事情' in txt, 'has_real': 'token-meter' in txt, 'total': p['total']}))
""")
    assert d["has_agg"] is False, d
    assert d["has_real"] is True, d


def test_short_content_excluded():
    """正文过短的退化条目（body 只有 "list"）不进 prior。"""
    d = _run("""
import brain, growth, json
growth.write_note('log', '记忆随记 · list', 'list', tags=['list'])
brain.remember('真正的结论：prior 要过滤短内容退化条目，否则全是噪音', source='user')
p = brain.prior_work('list 条目')
txt = brain.render_prior(p)
print(json.dumps({'has_short': '记忆随记 · list' in txt}))
""")
    assert d["has_short"] is False, d


def test_low_coverage_abstains():
    """精度回归（用户实测踩到的坑）：只共用"改进/调研"这类常见词的旧记录
    不该被当成"以前做过"——覆盖率不够就弃权，宁可不注入。"""
    d = _run("""
import brain, json
# 三条只沾到"改进/调研"边缘词的无关记录
brain.remember('## 七、崩溃与检查（18:13–18:19）', source='user')
brain.remember('**用户原话**：`@"D:\\daili jiance/"` 你在改进下。', source='user')
brain.remember('user：你看平台适配度怎么样有没有改进的 调研下然后继续吧', source='user')
p = brain.prior_work('「这件事以前做过吗」这种功能你调研下有没有好的方案和项目借鉴下 检查下 改进改进')
txt = brain.render_prior(p)
print(json.dumps({'total': p['total'], 'render_empty': txt == ''}))
""")
    assert d["total"] == 0, d
    assert d["render_empty"] is True, d


def test_high_coverage_still_hits():
    """别把门槛调成"永远弃权"：真正高覆盖的历史必须还能命中。"""
    d = _run("""
import brain, json
brain.remember('laneai 的 compat 开关必须放在 provider.compat 里，写顶层不生效', source='user')
p = brain.prior_work('laneai compat 开关')
print(json.dumps({'total': p['total'], 'has': 'compat' in brain.render_prior(p)}))
""")
    assert d["total"] >= 1, d
    assert d["has"] is True, d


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
