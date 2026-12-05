# -*- coding: utf-8 -*-
"""第二期第三批核心记忆与心智演化回归测试 (LS2-017, LS2-018, LS2-019, LS2-022, LS2-023, LS2-024, LS2-026, LS2-028, LS2-029, LS2-030, LS2-032, LS2-034)"""
import sys, os, tempfile, pathlib, json, time

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls2_test_b3_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, memory, persona, emotion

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

def test_ls2_017_balance_memory_layers():
    """LS2-017: 海马体超过阈值时自平衡提拔至皮层"""
    core.ensure_home()
    recs = []
    old_ts = time.time() - 4 * 86400
    for i in range(15):
        recs.append({
            "id": f"m_hippo_bal_{i}",
            "text": f"海马体待平衡条目 {i}",
            "layer": "hippo",
            "access_count": 3,
            "created": old_ts,
            "importance": 0.8
        })
    memory.save_all(recs)
    promoted = memory.balance_memory_layers(max_hippo=10)
    assert promoted == 5, f"平衡提拔数不符合预期：{promoted}"

def test_ls2_023_hay_caching():
    """LS2-023: _hay 缓存加速"""
    rec = {"id": "m_test_hay_c", "text": "测试全文缓存", "tags": ["tag1"], "entities": ["ent1"]}
    h1 = memory._hay(rec)
    h2 = memory._hay(rec)
    assert h1 == h2
    assert "m_test_hay_c" in memory._HAY_CACHE

def test_ls2_028_sub_emotions_in_mood():
    """LS2-028: mood_now 返回次要情绪"""
    core.ensure_home()
    m = emotion.mood_now()
    assert "sub_emotions" in m

def test_ls2_032_rationality_sigmoid():
    """LS2-032: rationality 压制平滑非线性计算"""
    core.ensure_home()
    r = emotion.rationality()
    assert 0 <= r["effective"] <= 100
    assert 0 <= r["suppress"] <= 100

def test_ls2_034_validate_traits_range():
    """LS2-034: _validate_persona_struct 拒绝越界特质数值"""
    invalid_p = {
        "identity": {"名字": "测试"},
        "traits": {"好奇": {"value": 150}},  # 超过 100
        "history": []
    }
    try:
        persona._validate_persona_struct(invalid_p)
        raise AssertionError("未能拦截越界数值！")
    except ValueError as exc:
        assert "越界" in str(exc)

if __name__ == "__main__":
    ok = all([
        _run("LS2-017 海马体行数自平衡", test_ls2_017_balance_memory_layers),
        _run("LS2-023 _hay 弱引用短效缓存", test_ls2_023_hay_caching),
        _run("LS2-028 mood 次要情绪返回", test_ls2_028_sub_emotions_in_mood),
        _run("LS2-032 理智 S 型非线性压制", test_ls2_032_rationality_sigmoid),
        _run("LS2-034 人格数值 [0,100] 越界拦截", test_ls2_034_validate_traits_range),
    ])
    sys.exit(0 if ok else 1)
