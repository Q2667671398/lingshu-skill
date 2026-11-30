# -*- coding: utf-8 -*-
"「垃圾桶」规矩回归：只移不删、来源记录、防手滑（本地不入库）。"
from __future__ import annotations
import json, os, pathlib, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
# 测试必须隔离垃圾桶：否则每跑一次就往用户真实 垃圾桶/ 里丢测试文件
os.environ["BRAIN_TRASH_DIR"] = tempfile.mkdtemp(prefix="ls-trash-test-")
import trash as tr

def test_move_not_delete():
    td = pathlib.Path(tempfile.mkdtemp())
    f = td / "待删.txt"
    f.write_text("x", encoding="utf-8")
    res = tr.move_to_trash([str(f)], why="测试")
    assert res["ok"] and res["moved"], res
    assert not f.exists(), "原文件应已移走"
    assert pathlib.Path(res["moved"][0]["to"]).is_file(), "垃圾桶里应有它"

def test_source_note_written():
    td = pathlib.Path(tempfile.mkdtemp())
    f = td / "a.bin"
    f.write_bytes(b"123")
    tr.move_to_trash([str(f)], why="因为测试")
    notes = list(tr.trash_root().glob("*.来源.txt"))
    assert notes, "应写来源记录"
    txt = notes[-1].read_text(encoding="utf-8")
    assert "a.bin" in txt and "因为测试" in txt, txt

def test_refuse_program_dir():
    """拒绝把程序目录整体搬进垃圾桶（契约：收进 failed，不抛异常、不动文件）。"""
    res = tr.move_to_trash([str(ROOT)])
    assert res["ok"] is False, res
    assert res["failed"], res
    assert not res["moved"], res
    assert ROOT.is_dir(), "程序目录必须原封不动"

def test_refuse_missing():
    res = tr.move_to_trash([str(pathlib.Path(tempfile.gettempdir()) / "绝不存在_xyz")])
    assert res["ok"] is False and res["failed"]

def test_list_trash_shape():
    info = tr.list_trash()
    assert "dir" in info and "items" in info

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    bad = 0
    for fn in fns:
        try:
            fn(); print(f"PASS {fn.__name__}")
        except Exception as exc:
            bad += 1; print(f"FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"{len(fns) - bad}/{len(fns)} passed")
    sys.exit(1 if bad else 0)
