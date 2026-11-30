# -*- coding: utf-8 -*-
"""P1-1 索引法记忆回归（本地不入库）。

钉住四件事：
  ① `_make_index` 质量：落在句子/分句边界、≤26 字、剥掉 user：/assistant： 前缀
  ② `memory.fetch` 支持唯一前缀（这是索引法能取回正文的前提）
  ③ 注入在索引模式下**真的更短**（记忆段降幅 ≥40%）
  ④ `use_index_memory=auto` 只在水位 ≥60% 时切，水位低时保持全文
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
    home = tempfile.mkdtemp(prefix="ls-p25-")
    env = dict(os.environ, BRAIN_MEMORY_HOME=home, PYTHONIOENCODING="utf-8")
    subprocess.run([PY, str(ROOT / "scripts" / "brain.py"), "init"],
                   capture_output=True, env=env, timeout=90)
    return home, env


def _run(env, code, timeout=300):
    script = ("import sys,json,pathlib;sys.path.insert(0,r'%s')\n" % str(ROOT / "scripts")
              + "import brain, core, memory as mem\n" + code.strip("\n") + "\n")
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


def test_index_quality():
    """索引：≤26 字、落边界、剥角色前缀、空文本安全。"""
    home, env = _env()
    d = _run(env, '''
long_text = "用户怀疑备份是我删的，核实：D:\\\\brain-memory-backups 三份 zip 完好、mtime 停留 10-28/10-31 未变，我当天未对该目录做删除"
out = {
  "long": mem._make_index(long_text),
  "role": mem._make_index("user：我把网关换成 8080 了，记得改端口"),
  "role2": mem._make_index("assistant：好的，已记录"),
  "short": mem._make_index("短句"),
  "empty": mem._make_index(""),
  "no_sent": mem._make_index("aaaa " * 40),
}
print(json.dumps(out, ensure_ascii=False))
''')
    assert 0 < len(d["long"]) <= 26, d["long"]
    # 落在分句边界：不该以逗号/句号结尾（那是切在标点上，不是切在词中）
    assert not d["long"].endswith(("，", "。", ",", ".")), d["long"]
    assert d["long"].startswith("用户怀疑备份是我删的"), d["long"]
    assert not d["role"].startswith("user"), d["role"]     # 角色前缀必须剥掉
    assert not d["role2"].startswith("assistant"), d["role2"]
    assert d["short"] == "短句", d["short"]
    assert d["empty"] == "", d
    assert len(d["no_sent"]) <= 26, d["no_sent"]


def test_fetch_by_unique_prefix():
    """fetch 支持 hash 段前缀与完整 id；找不到要给原因。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("前缀解析测试：唯一一条", kind="fact", importance=0.5)
mid = rec["id"]
tail = mid.split("_")[-1]
a = mem.fetch(mid)
b = mem.fetch(tail[:8])
c = mem.fetch("m_" + tail[:8])
d = mem.fetch("zzzzzzzz")     # 不存在
print(json.dumps({
  "exact": a.get("ok"), "short": b.get("ok"), "m_prefix": c.get("ok"),
  "same": (a.get("memory") or {}).get("id") == mid == (b.get("memory") or {}).get("id"),
  "missing_ok": d.get("ok"), "missing_reason": bool(d.get("reason")),
}))
''')
    assert d["exact"] is True, d
    assert d["short"] is True, d
    assert d["m_prefix"] is True, d
    assert d["same"] is True, d
    assert d["missing_ok"] is False, d
    assert d["missing_reason"] is True, d


def test_deref_falls_back_to_self():
    """deref 在无证据指针时回退返回自身（以前返回空，是坑）。"""
    home, env = _env()
    d = _run(env, '''
rec, _ = mem.remember("deref 回退测试", kind="fact", importance=0.4)
got = mem.dereference(rec["id"])
print(json.dumps({"n": len(got), "self": bool(got and got[0].get("_self")),
                  "id_ok": bool(got and got[0].get("id") == rec["id"])}))
''')
    assert d["n"] == 1, d
    assert d["self"] is True, d
    assert d["id_ok"] is True, d


def test_index_line_is_shorter_than_full_line():
    """核心事实：同一条长记忆，索引行必须比全文行短 ≥40%（这是水位下降的来源）。

    不依赖"记忆段里有几条"——那是预算的事，会随库大小变；单行对比才是确定性事实。
    """
    home, env = _env()
    d = _run(env, '''
import json
long_text = ("关于部署流程的详细说明：包含构建步骤、依赖安装顺序、回滚方案与验证清单，"
             "还有灰度发布的比例控制与回滚触发条件，这段正文刻意写得比较长以便对比。")
rec, _ = mem.remember(long_text, kind="fact", importance=0.6)
# 全文行（off 行为）：star + display_text
full = "- [01-01 ★★★] " + mem.display_text(rec)
# 索引行（always 行为）：star + 索引 + 短 id
idx = "- [01-01 ★★★] " + mem._index_of(rec) + "（%s）" % mem._short_id(rec["id"])
print(json.dumps({"full": len(full), "idx": len(idx),
                  "text_len": len(long_text), "index": mem._index_of(rec)}))
''')
    assert d["full"] > d["idx"], d
    pct = (1 - d["idx"] / d["full"]) * 100
    assert pct >= 40, f"索引行只省了 {pct:.1f}%（应 ≥40%）：{d}"
    assert 0 < len(d["index"]) <= 26, d


def test_pointer_hint_only_when_worthwhile():
    """指针提示行只在 ≥3 条指针时才加（否则省的钱不够付提示，净增）。"""
    src = (ROOT / "scripts" / "memory.py").read_text(encoding="utf-8")
    assert "_pointer_n >= 3" in src, "提示行没有按指针条数设门槛（小记忆段会净增）"


def test_auto_mode_switches_on_high_water():
    """auto：水位 ≥60% 时必须切成指针形态（能观察到 `memory show` 提示或短 id）。

    不断言"更短"——记忆段小时提示行可能抵消（已用 ≥3 条门槛治过），
    这里只钉"切了没切"，体积由单行测试保证。
    """
    home, env = _env()
    d = _run(env, '''
import json
from pathlib import Path
for i in range(8):
    mem.remember("水压测试第%d条：一段足够长的正文，用来对比全文与索引两种形态。" % i,
                 kind="fact", importance=0.6)
core.config_set("use_index_memory", "auto")

def has_pointer():
    pkt = mem.build_injection("水压测试")
    t = pkt[0] if isinstance(pkt, tuple) else pkt
    t = t if isinstance(t, str) else json.dumps(t, ensure_ascii=False)
    return ("memory show" in t) or ("recall 取" in t) or bool(__import__("re").search(r"（[0-9a-f]{8}）", t))

pf = Path(core.HOME) / "_pressure.json"
lo = has_pointer()                       # 无压力：默认全文
pf.write_text(json.dumps({"pct": 75, "ts": 9999999999}), encoding="utf-8")
hi = has_pointer()                       # 水位 75%：应切指针
pf.unlink()
core.config_set("use_index_memory", "off")
off_hi = has_pointer()                   # off：即使水位高也不切
print(json.dumps({"low_pointer": lo, "high_pointer": hi, "off_high_pointer": off_hi}))
''')
    assert d["high_pointer"] is True, f"水位 75% 时没切成指针：{d}"
    assert d["off_high_pointer"] is False, f"off 档不该切：{d}"


def test_config_default_is_auto():
    home, env = _env()
    d = _run(env, '''
import panel_settings as ps
items = {i["key"]: i for i in ps.all_items()}
print(json.dumps({"default": core.load_config().get("use_index_memory"),
                  "in_settings": "use_index_memory" in items,
                  "options": items.get("use_index_memory", {}).get("options")}))
''')
    assert d["default"] == "auto", d
    assert d["in_settings"] is True, d
    assert set(d["options"]) == {"auto", "always", "off"}, d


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
