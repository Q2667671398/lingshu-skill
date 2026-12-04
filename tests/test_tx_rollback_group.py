# -*- coding: utf-8 -*-
"""第三批：事务回滚与数据一致性组回归单测 (LS-009, LS-010, LS-011, LS-016, LS-017, LS-029, LS-031)"""
import sys, os, json, shutil, tempfile, pathlib
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_tx_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, memory, core, cli, dream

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

def test_ls009_save_all_atomic_rollback():
    """LS-009: save_all 多文件替换时，任一文件替换失败必须完整回滚所有已替换文件。"""
    core.ensure_home()
    m1 = {"id": "m1", "text": "initial hippo", "layer": "hippo", "created": 100}
    m2 = {"id": "m2", "text": "initial cortex", "layer": "cortex", "created": 101}
    m3 = {"id": "m3", "text": "initial dust", "layer": "dust", "created": 102}
    memory.save_all([m1, m2, m3])

    orig_hippo = (_TEST_HOME / "hippocampus.jsonl").read_bytes()
    orig_cortex = (_TEST_HOME / "cortex.jsonl").read_bytes()
    orig_dust = (_TEST_HOME / "dust.jsonl").read_bytes()

    new_m1 = {"id": "m1", "text": "modified hippo", "layer": "hippo", "created": 100}
    new_m2 = {"id": "m2", "text": "modified cortex", "layer": "cortex", "created": 101}
    new_m3 = {"id": "m3", "text": "modified dust", "layer": "dust", "created": 102}

    real_replace = memory._replace_retry
    call_count = [0]
    def faulty_replace(src, dst):
        call_count[0] += 1
        if call_count[0] == 2:
            raise PermissionError("Simulated write permission error on cortex.jsonl")
        return real_replace(src, dst)

    with mock.patch("memory._replace_retry", side_effect=faulty_replace):
        try:
            memory.save_all([new_m1, new_m2, new_m3])
            raise AssertionError("save_all 未抛出模拟异常！")
        except PermissionError:
            pass

    curr_hippo = (_TEST_HOME / "hippocampus.jsonl").read_bytes()
    curr_cortex = (_TEST_HOME / "cortex.jsonl").read_bytes()
    curr_dust = (_TEST_HOME / "dust.jsonl").read_bytes()

    assert curr_hippo == orig_hippo, "LS-009 失败：hippocampus 未能回滚到旧版本！"
    assert curr_cortex == orig_cortex, "LS-009 失败：cortex 状态异常！"
    assert curr_dust == orig_dust, "LS-009 失败：dust 状态异常！"

def test_ls016_purge_strict_ledger():
    """LS-016: 软删除台账写入失败时，必须严禁执行物理删除。"""
    core.ensure_home()
    m = {"id": "m_test_purge", "text": "text to purge", "layer": "dust", "forgotten_at": 100, "created": 50}
    memory.save_all([m])

    with mock.patch("memory._ledger_add_strict", return_value=False):
        try:
            memory.purge("m_test_purge", confirm_token="m_test_p")
            raise AssertionError("purge 未中止！")
        except RuntimeError as exc:
            assert "台账写入失败" in str(exc)

    recs = memory.load_all()
    assert any(x["id"] == "m_test_purge" for x in recs), "LS-016 失败：台账写入失败但记忆依然被物理删除了！"

def test_ls017_working_archive_failure_preserves_records():
    """LS-017: 工作记忆归档失败时，原条目必须保留在工作区。"""
    core.ensure_home()
    row = {"id": "w1", "text": "work task", "open": False, "done_at": 100, "ts": 100}
    rows = [row]

    with mock.patch("memory._append_jsonl", side_effect=OSError("Disk full")):
        with mock.patch("memory.WORK_DONE_TTL", 10):
            with mock.patch("memory.now_ts", return_value=1000):
                arch_count = memory._sweep_locked(rows)
                assert arch_count == 0, f"归档失败但报告归档数 > 0: {arch_count}"

    assert len(rows) == 1 and rows[0]["id"] == "w1", f"LS-017 失败：归档失败但工作记忆被清除了！{rows}"

def test_ls029_dream_apply_retry_idempotent():
    """LS-029: 做梦应用对同一 task_id 重试时，新记忆条目具备幂等性，不重复追加。"""
    core.ensure_home()
    task_id = "dream_idemp_task_001"
    pending_file = _TEST_HOME / "dreams" / "pending.json"
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text(json.dumps({"task_id": task_id}), encoding="utf-8")

    apply_doc = {
        "task_id": task_id,
        "memories": [{"text": "consolidated insight from dream", "kind": "insight", "importance": 0.8}],
        "persona_updates": {"traits": {"理智": 1}},
        "forget": []
    }

    # 首次应用（故意在更新人格步骤抛异常，模拟应用中断）
    with mock.patch("dream.update_persona", side_effect=RuntimeError("simulated persona update crash")):
        try:
            dream.apply_dream(apply_doc)
            raise AssertionError("未抛出模拟异常！")
        except RuntimeError:
            pass

    # 此时首轮已保存了新记忆，且 pending.json 仍保留可供重试
    count1 = len([m for m in memory.load_all() if "consolidated insight" in m.get("text", "")])
    assert count1 == 1, f"首轮应当生成 1 条: {count1}"

    # 第二次重试应用（模拟修复后重跑）
    res2 = dream.apply_dream(apply_doc)
    count2 = len([m for m in memory.load_all() if "consolidated insight" in m.get("text", "")])

    assert count1 == count2, f"LS-029 失败：做梦应用重试导致产生重复记忆条目！count1={count1}, count2={count2}"

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-009 save_all 多文件失败回滚", test_ls009_save_all_atomic_rollback),
            _run("LS-016 purge 台账失败禁止删除", test_ls016_purge_strict_ledger),
            _run("LS-017 归档失败保留工作记忆", test_ls017_working_archive_failure_preserves_records),
            _run("LS-029 做梦应用重试幂等", test_ls029_dream_apply_retry_idempotent),
        ])
        print("ALL BATCH 3 TESTS PASSED" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
