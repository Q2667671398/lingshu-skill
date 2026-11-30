# -*- coding: utf-8 -*-
"""P9 #59 哈希链封链/校验粒度一致（本地不入库）。

save_all 按文件封链，verify_integrity 按文件校验——
跨层移动（forget）后链不应断，且 verify 能真检出内容篡改。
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


def _run(code: str, home: str | None = None) -> dict:
    td = home or tempfile.mkdtemp(prefix="ls-chain-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
    out = r.stdout.decode("utf-8-sig", errors="replace").strip()
    if not out:
        return {}          # 脚本没有输出（只做写入）时返回空 dict
    return json.loads(out.splitlines()[-1])


def test_fresh_library_integrity_ok():
    d = _run("""
import brain, json
for i in range(6):
    brain.remember(f'测试记忆第{i}条：记录一些真实内容用于校验链', source='user')
print(json.dumps(brain.verify_integrity()))
""")
    assert d["ok"] is True, d


def test_forget_keeps_chain_intact():
    """跨层移动（hippo→dust）后链不能断——原来整库封链 vs 按文件校验会误报。"""
    d = _run("""
import brain, json
ids = []
for i in range(5):
    m, _ = brain.remember(f'待遗忘记忆{i}：内容足够长以便通过最小长度限制', source='user')
    ids.append(m['id'])
# 移两条到 dust（跨文件）
brain.forget(ids[0])
brain.forget(ids[1])
print(json.dumps({**brain.verify_integrity(), 'forgot': 2}))
""")
    assert d["ok"] is True, d


def test_tamper_is_detected():
    """真篡改内容必须被检出（否则校验形同虚设）。"""
    home = tempfile.mkdtemp(prefix="ls-tamper-")
    _run("""
import brain, json
topics = ['苹果香蕉梨子水果清单', '服务器备份策略与保留周期', '前端构建产物体积优化', '数据库索引调优经验']
for t in topics:
    brain.remember(t, source='user')
""", home)
    # 直接改一条记忆的 text（不改 h），模拟篡改
    p = pathlib.Path(home) / "hippocampus.jsonl"
    lines = [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    rows = [json.loads(x) for x in lines]
    assert len(rows) >= 2, f"样本不足：{len(rows)}"
    rows[1]["text"] = "被篡改后的内容"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    d = _run("import brain, json\nprint(json.dumps(brain.verify_integrity()))", home)
    assert d["ok"] is False, d
    assert d["broken_at"] == rows[1]["id"], d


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
