# -*- coding: utf-8 -*-
"""第二批：隐私与鉴权组回归单测 (LS-003, LS-004, LS-005, LS-058/059/060, LS-091)"""
import sys, os, json, shutil, tempfile, pathlib

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_priv_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, memory, core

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

def test_ls004_archive_agent_isolation():
    """LS-004: archive 层召回必须遵守 agent_id 隔离。"""
    core.ensure_home()
    rec_a = {"id": "m_arch_a", "text": "agent A exclusive secret in archive", "agent_id": "agent-A", "layer": "archive", "created": 1000}
    rec_b = {"id": "m_arch_b", "text": "agent B confidential in archive", "agent_id": "agent-B", "layer": "archive", "created": 1001}
    rec_pub = {"id": "m_arch_pub", "text": "public secret in archive", "layer": "archive", "created": 1002}
    core.write_jsonl(_TEST_HOME / "archive.jsonl", [rec_a, rec_b, rec_pub])

    # Agent A 查，必须能召回 A 和公共的，但绝不能召回 Agent B 的
    hits_a = [m.get("id") for m, _, _ in brain.recall("secret", include_archive=True, agent_id="agent-A")]
    assert "m_arch_a" in hits_a, f"Agent A 未能召回自身的归档: {hits_a}"
    assert "m_arch_pub" in hits_a, f"Agent A 未能召回公共的归档: {hits_a}"
    assert "m_arch_b" not in hits_a, f"LS-004 越权泄露：Agent A 竟然召回了 Agent B 的归档记忆: {hits_a}"

def test_ls005_dereference_privacy_inheritance():
    """LS-005: 证据解引用必须继承通道与群组可见性隔离。"""
    core.ensure_home()
    # 设定通道 channel 为 "tg"
    m_priv_ev = {"id": "m_priv_ev", "text": "secret private detail from user U1", "channel": "tg", "user": "U1", "group_id": "", "layer": "cortex", "created": 2000}
    m_summary = {"id": "m_summary", "text": "public summary of task", "channel": "tg", "evidence_ids": ["m_priv_ev"], "group_id": "group-G1", "layer": "cortex", "created": 2001}
    core.write_jsonl(_TEST_HOME / "cortex.jsonl", [m_priv_ev, m_summary])

    # 在 G1 群环境下，第三人 asker=U2 尝试通过解引用读取公开摘要的证据
    # U1 未对 G1 进行 _consented 授权，且证据属于私聊群组("")，因此私聊证据绝不能被带出
    evs = brain.dereference("m_summary", channel="tg", group_id="group-G1", user="U1", target_user="U1", asker="U2")
    assert len(evs) == 0, f"LS-005 越权泄露：公开摘要的解引用竟然泄露了未授权用户的私聊证据！{evs}"

    # 本人查询 (asker=U1) 在私聊通道 (group_id="") 中可以解引用自身证据
    evs_self = brain.dereference("m_summary", channel="tg", group_id="", user="U1", target_user="U1", asker="U1")
    assert len(evs_self) == 1 and evs_self[0]["id"] == "m_priv_ev", f"本人合法解引用失败: {evs_self}"

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-004 archive agent 隔离", test_ls004_archive_agent_isolation),
            _run("LS-005 dereference 隐私继承", test_ls005_dereference_privacy_inheritance),
        ])
        print("2/2 passed" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
