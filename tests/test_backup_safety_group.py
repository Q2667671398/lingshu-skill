# -*- coding: utf-8 -*-
"""第四批：备份安全与持久化健壮性组回归单测 (LS-002, LS-012, LS-013, LS-014, LS-015, LS-025)"""
import sys, os, json, shutil, tempfile, pathlib, zipfile
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_b4_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import brain, core, cli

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

def test_ls002_safe_home_guard_on_backup_and_restore():
    """LS-002: 备份和恢复必须拒绝系统盘根目录等危险 HOME。"""
    # 模拟 HOME 指向根目录
    danger_home = pathlib.Path("C:/") if os.name == "nt" else pathlib.Path("/")
    with mock.patch("cli.HOME", danger_home):
        rc_b = cli.cmd_backup(assume_yes=True)
        assert rc_b == 1, f"备份未拒绝危险根目录！rc={rc_b}"

        rc_r = cli.cmd_restore("some_backup.zip")
        assert rc_r == 1, f"恢复未拒绝危险根目录！rc={rc_r}"

def test_ls012_clean_plain_zip_on_encrypt_fail():
    """LS-012: 加密备份若在加密阶段失败，绝不遗留明文 zip 文件。"""
    core.ensure_home()
    (core.HOME / "hippocampus.jsonl").write_text('{"id":"m1","text":"test"}\n', encoding="utf-8")
    out_dir = _TEST_HOME / "backups_test"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 模拟加密异常
    with mock.patch("cli._vault_encrypt", side_effect=RuntimeError("Simulated encryption failure")):
        rc = cli.cmd_backup(target=str(out_dir), password="dummy_pass", assume_yes=True)
        assert rc == 2, f"加密失败未返回 2！rc={rc}"

    # 检查 out_dir 中绝不存在遗留的未加密明文 .zip
    plain_zips = [p for p in out_dir.glob("*.zip") if not p.name.endswith(".enc")]
    assert len(plain_zips) == 0, f"LS-012 失败：加密异常时残留了明文 zip！{plain_zips}"

def test_ls013_prevent_recursive_zip_enc_inclusion():
    """LS-013: 备份时必须跳过 backups 目录内的历史 .zip 与 .zip.enc 文件。"""
    core.ensure_home()
    backups_sub = core.HOME / "backups"
    backups_sub.mkdir(parents=True, exist_ok=True)
    (backups_sub / "old_backup.zip").write_text("old_zip", encoding="utf-8")
    (backups_sub / "old_enc.zip.enc").write_text("old_enc", encoding="utf-8")

    out_dir = _TEST_HOME / "backups_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    rc = cli.cmd_backup(target=str(out_dir), assume_yes=True)
    assert rc == 0, f"备份未成功 rc={rc}"

    latest_zip = sorted(out_dir.glob("brain-memory_*.zip"))[-1]
    with zipfile.ZipFile(latest_zip, "r") as zf:
        names = zf.namelist()
        assert not any("old_enc.zip.enc" in x for x in names), f"LS-013 失败：备份递归包含了历史 .zip.enc: {names}"
        assert not any("old_backup.zip" in x for x in names), f"LS-013 失败：备份递归包含了历史 .zip: {names}"

def test_ls015_critical_file_failure_aborts_backup():
    """LS-015: 核心记忆文件发生权限/读取错误时，必须中止备���，绝不生成缺少核心数据的残缺包。"""
    core.ensure_home()
    cortex_file = core.HOME / "cortex.jsonl"
    cortex_file.write_text('{"id":"c1","text":"important cortex memory"}\n', encoding="utf-8")

    out_dir = _TEST_HOME / "backups_critical"
    out_dir.mkdir(parents=True, exist_ok=True)

    # 模拟写入 zip 过程中对 cortex.jsonl 读取报错 PermissionError
    orig_write = zipfile.ZipFile.write
    def faulty_write(self, filename, arcname=None, *args, **kwargs):
        if "cortex.jsonl" in str(arcname):
            raise PermissionError("Access denied reading cortex.jsonl")
        return orig_write(self, filename, arcname, *args, **kwargs)

    with mock.patch("zipfile.ZipFile.write", faulty_write):
        rc = cli.cmd_backup(target=str(out_dir), assume_yes=True)
        assert rc == 2, f"核心文件读取错误未导致备份返回 2！rc={rc}"

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-002 HOME 危险路径安全护栏", test_ls002_safe_home_guard_on_backup_and_restore),
            _run("LS-012 加密失败清理明文 ZIP", test_ls012_clean_plain_zip_on_encrypt_fail),
            _run("LS-013 阻止递归打包 .zip.enc", test_ls013_prevent_recursive_zip_enc_inclusion),
            _run("LS-015 核心文件读取错误阻断备份", test_ls015_critical_file_failure_aborts_backup),
        ])
        print("ALL BATCH 4 TESTS PASSED" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
