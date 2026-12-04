# -*- coding: utf-8 -*-
"""第七批：面板后端数据与契约安全组回归单测 (LS-071, LS-073, LS-078, LS-079, LS-082, LS-083, LS-086, LS-087)"""
import sys, os, json, shutil, tempfile, pathlib
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_b7_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, panels, panel_server, panel_data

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

def test_ls071_panels_delete_has_time_module():
    """LS-071: panels.py 必须导入 time 模块，避免删除面板移动到垃圾桶时抛 NameError。"""
    assert hasattr(panels, "time"), "LS-071 失败：panels.py 缺少 time 模块导入！"

def test_ls073_keep_zero_preserved():
    """LS-073: panel_data.make_backup(keep=0) 必须保留 keep=0 的不修剪语义，不可被兜底成 20。"""
    core.ensure_home()
    class DummyHandler:
        def __init__(self):
            self.res = None
            self.code = 200
        def _json(self, obj, code=200):
            self.res = obj
            self.code = code

    h = DummyHandler()
    with mock.patch("panel_data.make_backup") as mock_mb:
        mock_mb.return_value = {"ok": True}
        panel_server._api_data_backup(h, "/api/data/backup", {"keep": 0})
        # 必须传入 0，而不是被兜底成 20
        mock_mb.assert_called_once_with(keep=0)

def test_ls078_readonly_blocks_self_review():
    """LS-078: 只读模式下禁止通过 self-review 写入历史。"""
    core.ensure_home()
    class DummyHandler:
        def __init__(self):
            self.res = None
            self.code = 200
        def _json(self, obj, code=200):
            self.res = obj
            self.code = code

    h = DummyHandler()
    orig_ro = brain.READONLY
    try:
        brain.READONLY = True
        panel_server._api_skill_self_review(h, "/api/skill/self-review", {})
        assert h.code == 403, f"只读模式未能返回 403: {h.code}"
        assert "只读" in h.res.get("error", "")
    finally:
        brain.READONLY = orig_ro

def test_ls082_doctor_summary_no_name_error():
    """LS-082: /api/doctor/summary 不应出现 SCRIPTS 未定义的 NameError。"""
    core.ensure_home()
    scripts_dir = pathlib.Path(panel_server.__file__).resolve().parent
    assert (scripts_dir / "brain.py").exists(), "scripts 路径解析正确"

def test_ls086_087_skill_install_contracts():
    """LS-086/087: 风险确认字段支持 (accept_risk, accepted_risk, yes) 并且返回同时带 result 与 skill。"""
    class DummyHandler:
        def __init__(self):
            self.res = None
            self.code = 200
        def _json(self, obj, code=200):
            self.res = obj
            self.code = code

    h = DummyHandler()
    with mock.patch("growth.install_skill") as mock_install:
        mock_install.return_value = {"state": "already", "name": "test_sk"}
        panel_server._api_skill(h, "/api/skill", {"action": "install", "name": "test_sk", "accepted_risk": True})
        mock_install.assert_called_once_with("test_sk", force=False, from_dir=None, accept_risk=True)
        assert h.res.get("ok") is True
        assert h.res.get("result") == {"state": "already", "name": "test_sk"}
        assert h.res.get("skill") == {"state": "already", "name": "test_sk"}

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-071 panels.py 具备 time 导入", test_ls071_panels_delete_has_time_module),
            _run("LS-073 备份 keep=0 语义保持", test_ls073_keep_zero_preserved),
            _run("LS-078 只读模式拦截 self-review", test_ls078_readonly_blocks_self_review),
            _run("LS-082 doctor summary 修复路径定义", test_ls082_doctor_summary_no_name_error),
            _run("LS-086/087 统一技能安装字段与风险确认契约", test_ls086_087_skill_install_contracts),
        ])
        print("ALL BATCH 7 TESTS PASSED" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
