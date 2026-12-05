# -*- coding: utf-8 -*-
"""混合召回与高命中率回归测试 (Query Expansion + RRF + 关联扩散)"""
import sys, os, tempfile, pathlib

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_recall_rrf_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, memory

def test_query_expansion_synonyms():
    """意图同义词扩展：输入口语化词汇应能自动关联到专业/同义技术术语"""
    expanded = memory._expand_query_terms("之前代码发布报错怎么解决", {"之前", "代码", "发布", "报错"})
    assert "publish" in expanded or "release" in expanded or "error" in expanded or "异常" in expanded, \
        f"未成功扩展同义词: {expanded}"

def test_recall_hits_with_synonyms():
    """实测召回：记忆写入'npm publish 失败'，查询'发版报错'应精准命中"""
    core.ensure_home()
    rec1 = {"id": "m_test_pub_err", "text": "npm publish 遇到 E403 forbidden 报错，需要核对版本号", "layer": "cortex", "created": 1000}
    rec2 = {"id": "m_test_unrelated", "text": "今天天气晴朗，适合外出散步", "layer": "cortex", "created": 1001}
    memory.save_all([rec1, rec2])

    hits = memory.recall("发版异常", k=5)
    matched_ids = [m["id"] for m, _, _ in hits]
    assert "m_test_pub_err" in matched_ids, f"同义词召回未命中目标条目！hits: {hits}"
    assert "m_test_unrelated" not in matched_ids, f"无关条目不应命中！"

if __name__ == "__main__":
    test_query_expansion_synonyms()
    print("PASS test_query_expansion_synonyms")
    test_recall_hits_with_synonyms()
    print("PASS test_recall_hits_with_synonyms")
    print("ALL RECALL TESTS PASSED")
