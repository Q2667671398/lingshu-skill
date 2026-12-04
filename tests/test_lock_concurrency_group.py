# -*- coding: utf-8 -*-
"""第五批：锁机制与并发安全组回归单测 (LS-006, LS-007, LS-008, LS-018, LS-022, LS-024)"""
import sys, os, json, shutil, tempfile, pathlib, time
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_b5_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, memory

def _run(name, fn):
    try:
        fn()
    except AssertionError as e:
        print(f"FAIL {name}: {e}")
        return False
    except Exception as e:
        print(f"FAIL {name}: 未预期异常 {type(e).__name__}: {e}")
        return False
    print(f"PASS {name}")
    return True

def test_ls006_remote_lock_not_stolen_by_dead_local_pid():
    """LS-006: 远程主机持有的锁，不能因为该 PID 在本机探活返回死亡而被直接清除。"""
    core.ensure_home()
    test_file = _TEST_HOME / "remote_target.jsonl"
    lock_file = _TEST_HOME / "remote_target.jsonl.lock"
    # 模拟远程主机持有的锁：PID 999999（本机肯定不存在），主机名 remote-host-01
    lock_file.write_text("999999 remote-host-01\n", encoding="utf-8")

    # 验证 _lock_owner_info
    pid, host = core._lock_owner_info(lock_file)
    assert pid == 999999 and host == "remote-host-01"

    # 在本机尝试获取该锁，应该因为远程主机持锁且未超过宽限期而等待超时，绝不能直接删锁
    t0 = time.time()
    try:
        with core._locked(test_file, timeout=0.3):
            raise AssertionError("未能阻止抢占远程锁！")
    except TimeoutError:
        pass
    # 验证远程锁文件绝没有被 unlink 删掉！
    assert lock_file.exists(), "LS-006 失败：远程主机的有效锁被本机当作死进程误删了！"

def test_ls008_remember_rejected_in_readonly():
    """LS-008: 公共 remember() 在只读模式下必须直接抛出 PermissionError 拒绝写盘。"""
    core.ensure_home()
    orig_ro = core.READONLY
    orig_mem_ro = memory.READONLY
    try:
        core.READONLY = True
        memory.READONLY = True
        try:
            memory.remember("some text in readonly mode")
            raise AssertionError("只读模式未能拒绝 remember 写入！")
        except PermissionError as exc:
            assert "只读" in str(exc)
    finally:
        core.READONLY = orig_ro
        memory.READONLY = orig_ro

def test_ls018_broken_jsonl_does_not_eat_following_valid_records():
    """LS-018: 首行若存在非平衡��大括号残缺坏块，绝不能吞噬后续独立的合法 JSON 行。"""
    core.ensure_home()
    test_jsonl = _TEST_HOME / "test_corrupt.jsonl"
    content = (
        '{"corrupt": "half_bracket"\n'  # 缺少闭合括号的坏行
        '{"id": "m_valid_1", "text": "I am valid and independent"}\n'  # 独立合法的下一行
        '{"id": "m_valid_2", "text": "I am also valid"}\n'
    )
    test_jsonl.write_text(content, encoding="utf-8")

    records = core.read_jsonl(test_jsonl)
    ids = [r.get("id") for r in records]
    assert "m_valid_1" in ids, f"LS-018 失败：合法记录 m_valid_1 被残缺上一行吞噬了！{records}"
    assert "m_valid_2" in ids, f"LS-018 失败：合法记录 m_valid_2 未能读出！{records}"

def test_ls022_load_all_deep_copy_prevents_cache_pollution():
    """LS-022: load_all() 返回深拷贝对象，修改嵌套列表/字典绝不污染进程内 _load_cache。"""
    core.ensure_home()
    rec = {"id": "m_cache_test", "text": "cached", "tags": ["tag1", "tag2"], "layer": "hippo", "created": 100}
    memory.save_all([rec])

    # 首次加载
    list1 = memory.load_all()
    # 原地修改嵌套的 tags 列表
    for m in list1:
        if m["id"] == "m_cache_test":
            m["tags"].append("polluted_tag")

    # 二次加载（命中缓存）
    list2 = memory.load_all()
    target_m = next(m for m in list2 if m["id"] == "m_cache_test")
    assert "polluted_tag" not in target_m["tags"], f"LS-022 失败：缓存被外部对 tags 的原地修改污染了！{target_m['tags']}"

def test_ls024_conflict_self_resolution_rejected():
    """LS-024: 禁止记录与自身进行冲突裁决（防止自身取代自身生成死环）。"""
    core.ensure_home()
    rec = {"id": "m_self_conflict", "text": "some info", "layer": "cortex", "created": 100}
    memory.save_all([rec])

    try:
        memory.resolve_conflict_pair("m_self_conflict", "m_self_conflict")
        raise AssertionError("未能拒绝与自身的冲突裁决！")
    except ValueError as exc:
        assert "同一条记录" in str(exc)

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-006 共享盘远程锁防抢占", test_ls006_remote_lock_not_stolen_by_dead_local_pid),
            _run("LS-008 只读模式��绝 remember 写盘", test_ls008_remember_rejected_in_readonly),
            _run("LS-018 残缺行不吞后序合法 JSON", test_ls018_broken_jsonl_does_not_eat_following_valid_records),
            _run("LS-022 load_all 深拷贝防缓存污染", test_ls022_load_all_deep_copy_prevents_cache_pollution),
            _run("LS-024 禁止与自身冲突裁决", test_ls024_conflict_self_resolution_rejected),
        ])
        print("ALL BATCH 5 TESTS PASSED" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
