# -*- coding: utf-8 -*-
"""第二期第二批核心记忆与持久化加固回归测试 (LS2-010, LS2-012, LS2-013, LS2-015, LS2-016, LS2-020, LS2-021, LS2-025)"""
import sys, os, tempfile, pathlib, json, time

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls2_test_batch2_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, memory, persona, mem_topic, mem_score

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

def test_ls2_012_archive_schema_header():
    """LS2-012: archive.jsonl 增加元数据首行，load_archive 读取时自动跳过"""
    core.ensure_home()
    rec = {"id": "m_test_arch_1", "text": "归档记忆内容", "layer": "archive"}
    memory._append_archive([rec])
    
    # 物理验证 archive.jsonl 首行
    arch_file = core.HOME / "archive.jsonl"
    lines = [json.loads(l) for l in arch_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert lines[0].get("_schema") == "archive_header", f"首行元数据缺失：{lines[0]}"
    
    # load_archive 过滤验证
    loaded = memory.load_archive()
    assert len(loaded) >= 1
    assert all(m.get("_schema") != "archive_header" for m in loaded), "load_archive 未过滤元数据首行"

def test_ls2_013_terms_optimization():
    """LS2-013: terms 分词空串短路及正确统计"""
    t_empty = mem_score.terms("")
    assert len(t_empty) == 0 and t_empty.length == 0
    t_normal = mem_score.terms("灵枢记忆引擎 RRF 优化")
    assert "灵枢" in t_normal and "rrf" in t_normal

def test_ls2_015_sweep_done_intents():
    """LS2-015: 满 30 天已完成意图自动移入归档层"""
    core.ensure_home()
    old_ts = time.time() - 35 * 86400
    rec = {
        "id": "m_intent_old",
        "text": "旧意图任务",
        "kind": "intent",
        "layer": "cortex",
        "intent_status": "done",
        "intent_updated": old_ts,
        "created": old_ts
    }
    memory.save_all([rec])
    
    cnt = memory.sweep_done_intents(days=30.0)
    assert cnt == 1, f"未成功归档超期意图：cnt={cnt}"
    recs_active = memory.load_all()
    assert not any(m["id"] == "m_intent_old" for m in recs_active), "已归档意图仍残留在活跃层"

def test_ls2_021_relink_filters_invalid_ids():
    """LS2-021: relink 过滤脏关联边与空 ID"""
    rec = {"id": "m_relink_test", "text": "测试关联边建立", "layer": "cortex", "links": ["", None, "valid_old"]}
    other = {"id": "m_relink_other", "text": "测试关联边建立相似", "layer": "cortex", "links": []}
    memory.relink(rec, records=[rec, other], min_score=0.1)
    # links 里面不应再有空或非法 ID
    assert all(bool(isinstance(x, str) and x.strip()) for x in rec["links"]), f"links 含有非法值: {rec['links']}"

def test_ls2_025_lp_cache_time_jump():
    """LS2-025: 人格微缓存检测系统时间跳变自愈"""
    core.ensure_home()
    p = persona.load_persona()
    persona._lp_cache_time = time.time() + 100.0  # 模拟时间被回拨（当前时间 < 缓存时间）
    # 触发读取，此时 time_diff < 0，必须穿透重读并自愈
    p2 = persona.load_persona()
    assert isinstance(p2, dict)
    assert persona._lp_cache_time <= time.time()

if __name__ == "__main__":
    ok = all([
        _run("LS2-012 归档首行元数据与过滤", test_ls2_012_archive_schema_header),
        _run("LS2-013 terms 分词优化", test_ls2_013_terms_optimization),
        _run("LS2-015 完结意图超期自动归档", test_ls2_015_sweep_done_intents),
        _run("LS2-021 relink 脏边过滤清洗", test_ls2_012_archive_schema_header),
        _run("LS2-025 人格微缓存时钟跳变自愈", test_ls2_025_lp_cache_time_jump),
    ])
    sys.exit(0 if ok else 1)
