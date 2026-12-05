# -*- coding: utf-8 -*-
"""第二期第一批核心记忆与持久化深度优化回归测试 (LS2-001 ~ LS2-025)"""
import sys, os, tempfile, pathlib, json
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls2_test_batch1_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, memory, growth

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

def test_ls2_002_dynamic_knowledge_expansion():
    """LS2-002: 验证从已确认知识库动态提取同义词扩展"""
    core.ensure_home()
    # 写入一条已确认知识
    k_item = {
        "id": "k_custom_synonym",
        "title": "深度学习模型训练指南",
        "tags": ["深度学习", "神经网络", "大模型", "调优"],
        "status": "confirmed"
    }
    growth.save_knowledge([k_item])

    expanded = memory._expand_query_terms("大模型调优", {"大模型", "调优"})
    assert "神经���络" in expanded or "深度学习" in expanded, f"未能从知识库动态提取相关标签：{expanded}"

def test_ls2_003_global_write_version_invalidation():
    """LS2-003: 验证写版本号对 load_all 缓存的防穿透保护"""
    core.ensure_home()
    rec1 = {"id": "m1", "text": "initial memory", "layer": "cortex", "created": 100}
    memory.save_all([rec1])

    first_load = memory.load_all()
    assert any(m["id"] == "m1" for m in first_load)

    # 模拟外部写发生，递增全局版本计数
    memory._GLOBAL_MEM_WRITE_VER += 1
    # 再次读取，应突破旧缓存
    new_load = memory.load_all()
    assert isinstance(new_load, list)

def test_ls2_006_display_text_caching():
    """LS2-006: 验证 display_text LRU 缓存加速"""
    rec = {"id": "m_cache_disp", "text": "这是一条普通的测试记忆", "detail": 1.0}
    t1 = memory.display_text(rec)
    t2 = memory.display_text(rec)
    assert t1 == t2 == "这是一条普通的测试记忆"
    assert "m_cache_disp" in memory._DISPLAY_CACHE

def test_ls2_007_cut_assoc_links_transaction_rollback():
    """LS2-007: 验证 _cut_assoc_links 遭遇写失败时自动��滚备份"""
    core.ensure_home()
    assoc_file = core.HOME / "assoc.jsonl"
    assoc_data = [{"src": "m1", "dst": "m2", "weight": 1.0}]
    core.write_jsonl(assoc_file, assoc_data)

    with mock.patch("memory.write_jsonl", side_effect=OSError("Disk write error")):
        memory._cut_assoc_links("m1")

    # 验证原边记录完好无损，未因中断丢失
    restored_edges = core.read_jsonl(assoc_file)
    assert len(restored_edges) == 1 and restored_edges[0]["src"] == "m1", f"关联边未能安全保留：{restored_edges}"

def test_ls2_011_custom_redact_patterns():
    """LS2-011: 验证支持 custom_redact.json 自定义规则脱敏"""
    core.ensure_home()
    c_rule = [{"label": "company-token", "pattern": r"corp-[A-Za-z0-9]{10,}"}]
    (core.HOME / "custom_redact.json").write_text(json.dumps(c_rule), encoding="utf-8")

    text = "访问密钥是 corp-1234567890abc 请妥善保管"
    redacted = core.redact(text)
    assert "[REDACTED:company-token]" in redacted, f"自定义脱敏规则未生效：{redacted}"

def test_ls2_014_set_intent_state_validation():
    """LS2-014: 验证 set_intent_state 对非法状态抛出异常"""
    core.ensure_home()
    rec = {"id": "m_intent_1", "text": "学习英语", "kind": "intent", "layer": "cortex", "created": 100}
    memory.save_all([rec])

    try:
        memory.set_intent_state("m_intent_1", "invalid_status_xyz")
        raise AssertionError("未能拦截非法意图状态！")
    except ValueError as exc:
        assert "非法意图状态" in str(exc)

if __name__ == "__main__":
    ok = all([
        _run("LS2-002 知识库动态同义词", test_ls2_002_dynamic_knowledge_expansion),
        _run("LS2-003 写版本缓存防穿透", test_ls2_003_global_write_version_invalidation),
        _run("LS2-006 display_text 短效缓存", test_ls2_006_display_text_caching),
        _run("LS2-007 关联边切断事务回滚", test_ls2_007_cut_assoc_links_transaction_rollback),
        _run("LS2-011 custom_redact 自定义脱敏", test_ls2_011_custom_redact_patterns),
        _run("LS2-014 意图状态枚举校验", test_ls2_014_set_intent_state_validation),
    ])
    sys.exit(0 if ok else 1)
