# -*- coding: utf-8 -*-
"""v3.58 三层记忆元数据回归：FRAS / 源指纹 + STALE / 负空间（借自 AOCI-CODE）。

为什么加这三层（见 CHANGELOG v3.58）：
  1. **FRAS 四段**——原来记忆只有 text/gist/tags，**记得事情但不记得坑**。
     F 职责 / R 关系 / A 接口 / S 不明显约束，其中 S 信息密度最高，注入时挂行尾。
  2. **源指纹 + STALE**——现有 h/p_h 哈希链是"防篡改"，不是"这条记忆还成不成立"。
     绑定源文件后存 sha256，文件变了就标「源已变，可能过期」。
  3. **负空间 avoid**——"决定不做的事"需要独立语义，否则注入时它和普通事实混在一起，
     AI 会反复建议用户已经否掉的路。单独成块「已经排除的方向（别再提）」。

锁住的约定：
  · 三个新参数**全部可选**，不传时行为与旧版逐字一致（这是不破坏既有数据的前提）；
  · S 段与 STALE 标记在「最近的记忆」和「刚刚发生」两段都要带（不能有信息盲区）；
  · avoid 条目**不进**普通记忆段（否则同一条出现两次，白占预算）；
  · 源文件被删也要标（等于"源没了"，不能当作没问题）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

if not os.environ.get("BRAIN_MEMORY_HOME"):
    os.environ["BRAIN_MEMORY_HOME"] = tempfile.mkdtemp(prefix="ls-p4-")

import brain  # noqa: E402,F401
import core  # noqa: E402
import memory  # noqa: E402

_TMPDIRS: list[Path] = []


def _fresh() -> None:
    d = Path(tempfile.mkdtemp(prefix="ls-meta-"))
    _TMPDIRS.append(d)
    core.HOME = d
    core._sync_state()
    brain.ensure_home()


def _inj(query: str = "") -> str:
    return memory.build_injection(query)


# ---------------------------------------------------------------- FRAS


def test_fras_optional_and_backward_compatible():
    """不传 fras 时不该多出任何字段——旧数据/旧调用必须完全不受影响。"""
    _fresh()
    rec, _ = memory.remember("普通记忆没有 FRAS", kind="fact", importance=0.5)
    assert "fras" not in rec, rec.keys()


def test_fras_stored_and_s_shown_in_injection():
    _fresh()
    rec, _ = memory.remember(
        "改注入排序要小心并列", kind="fact", importance=0.7,
        fras={"f": "注入排序", "r": "build_injection", "a": "mems sort key",
              "s": "并列会因哈希随机化漂移，必须给 text tie-break"})
    assert rec.get("fras", {}).get("f") == "注入排序", rec.get("fras")
    assert set(rec["fras"]) == {"f", "r", "a", "s"}, rec["fras"]
    text = _inj()
    assert "约束：" in text, "S 段必须进注入（信息密度最高）"
    assert "必须给 text tie-break" in text, text[:400]


def test_fras_blank_fields_are_dropped():
    _fresh()
    rec, _ = memory.remember("只有 F 和 S", kind="fact", importance=0.5,
                             fras={"f": "职责", "r": "", "a": "   ", "s": "坑"})
    assert set(rec["fras"]) == {"f", "s"}, rec["fras"]


# ---------------------------------------------------------------- 源指纹 / STALE


def test_source_file_records_sha256():
    _fresh()
    f = core.HOME / "dep.txt"
    f.write_text("v1", encoding="utf-8")
    rec, _ = memory.remember("这个文件描述部署流程", kind="fact", importance=0.5,
                             source_file=str(f))
    assert rec.get("source_file", "").endswith("dep.txt"), rec.get("source_file")
    assert len(rec.get("source_sha256") or "") == 64, rec.get("source_sha256")


def test_stale_marker_appears_after_file_changes():
    _fresh()
    f = core.HOME / "dep2.txt"
    f.write_text("v1", encoding="utf-8")
    memory.remember("源未变时不该有标记", kind="fact", importance=0.5, source_file=str(f))
    assert "源已变" not in _inj(), "文件没变却标了 stale，会产生噪声"
    f.write_text("v2 changed", encoding="utf-8")
    assert "源已变，可能过期" in _inj(), "文件变了必须标过期"


def test_missing_source_file_is_flagged():
    _fresh()
    f = core.HOME / "gone.txt"
    f.write_text("v1", encoding="utf-8")
    memory.remember("源文件会消失", kind="fact", importance=0.5, source_file=str(f))
    f.unlink()
    assert "源文件已不在" in _inj(), "文件被删也应当标出来"


# ---------------------------------------------------------------- 负空间


def test_avoid_flag_and_dedicated_block():
    _fresh()
    rec, _ = memory.remember("不做 DiskGenius 文件恢复，别再建议这一步",
                             kind="preference", importance=0.5, avoid=True)
    assert rec.get("avoid") is True, rec.get("avoid")
    text = _inj()
    assert "已经排除的方向" in text, "负空间必须有独立块"
    # 同一条不能在普通记忆段重复出现（否则白占预算）
    assert text.count("不做 DiskGenius 文件恢复") == 1, "avoid 条目被重复注入了"


def test_avoid_not_in_recent_section():
    _fresh()
    memory.remember("已经否掉的方案 X", kind="preference", importance=0.5, avoid=True)
    for m, _s, _p in [x for x in []]:
        pass
    text = _inj()
    # 「最近的记忆」段不应包含它
    if "## 最近的记忆" in text:
        seg = text.split("## 最近的记忆", 1)[1].split("\n##", 1)[0]
        assert "已经否掉的方案 X" not in seg, seg[:200]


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
    failed = 0
    try:
        for fn in fns:
            try:
                fn()
                print(f"PASS {fn.__name__}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {fn.__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
    finally:
        for d in _TMPDIRS:
            shutil.rmtree(d, ignore_errors=True)
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
