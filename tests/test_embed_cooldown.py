# -*- coding: utf-8 -*-
"""P9 #65 embedding 冷却持久化：跨进程生效（本地不入库）。

原来冷却状态只在模块全局里，brain.py 每次调用都是新进程 → Ollama 不可用时
每次 recall 都要白等满 timeout。现在写盘后新进程直接走降级。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY = sys.executable


def _home_with_dead_embed() -> str:
    td = tempfile.mkdtemp(prefix="ls-embcool-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=td, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    cfg = pathlib.Path(td) / "config.json"
    d = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    d["embed"] = {"url": "http://127.0.0.1:9/v1/embeddings", "model": "nope",
                  "timeout_sec": 1, "fail_cooldown_sec": 300}
    cfg.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return td


def _run(code: str, home: str) -> dict:
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    script = ("import sys;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, mem_embed\n" + code)
    r = subprocess.run([PY, "-c", script], capture_output=True, env=env, timeout=120)
    if r.returncode != 0:
        raise AssertionError(r.stderr.decode("utf-8", errors="replace")[:400])
    out = r.stdout.decode("utf-8-sig", errors="replace").strip()
    return {} if not out else json.loads(out.splitlines()[-1])


def test_failure_writes_cooldown_file():
    home = _home_with_dead_embed()
    d = _run("""
import json, time, pathlib
mem_embed.embed_texts(['测试文本'])
p = pathlib.Path(core.HOME) / '_embed_state.json'
data = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
print(json.dumps({'exists': p.exists(), 'future': float(data.get('down_until') or 0) > time.time()}))
""", home)
    assert d["exists"] is True, d
    assert d["future"] is True, d


def test_new_process_honors_cooldown():
    home = _home_with_dead_embed()
    # 进程 A：制造失败并落盘冷却
    _run("mem_embed.embed_texts(['测试文本'])", home)
    # 进程 B（全新解释器）：应能读到冷却且判定为"仍在冷却期"
    d = _run("""
import json, time
until = mem_embed._load_down_until()
print(json.dumps({'until_future': until > time.time(), 'gap_sec': round(until - time.time())}))
""", home)
    assert d["until_future"] is True, d
    assert d["gap_sec"] > 60, d      # 300s 冷却里应剩很多


def test_success_clears_cooldown():
    """嵌入成功时清掉冷却标记（避免恢复后被旧标记永久压制）。"""
    home = tempfile.mkdtemp(prefix="ls-embok-")
    d = _run("""
import json, pathlib
mem_embed._save_down_until(0)
p = pathlib.Path(core.HOME) / '_embed_state.json'
print(json.dumps({'exists_after_clear': p.exists()}))
""", home)
    assert d["exists_after_clear"] is False, d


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
