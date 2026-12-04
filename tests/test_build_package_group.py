# -*- coding: utf-8 -*-
"""第六批：构建、打包与部署过滤组回归单测 (LS-116, LS-117, LS-118, LS-119, LS-120, LS-121, LS-123)"""
import sys, os, json, shutil, tempfile, pathlib, zipfile
from unittest import mock

_TEST_HOME = pathlib.Path(tempfile.mkdtemp(prefix="ls_test_b6_"))
os.environ["BRAIN_MEMORY_HOME"] = str(_TEST_HOME)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import make_manifest, make_plugin_zip, make_dsh_tgz, panel_build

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

def test_ls117_manifest_included_in_package_json():
    """LS-117: package.json 的 files 数组必须包含 manifest.json。"""
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    files = pkg.get("files", [])
    assert "manifest.json" in files, f"LS-117 失败：package.json 的 files 漏掉了 manifest.json: {files}"

def test_ls118_plugin_zip_excludes_probes():
    """LS-118: make_plugin_zip 收集文件时必须排除 _tmp* 与 _ci_env_probe 等开发探针。"""
    files = make_plugin_zip.collect()
    names = [p.name for p in files]
    for n in names:
        assert not n.startswith("_tmp"), f"LS-118 失败：未排除临时脚本 {n}"
        assert not n.startswith("_ci_env_probe"), f"LS-118 失败：未排除 CI 探针 {n}"
        assert not n.startswith("_panel_smoke"), f"LS-118 失败：未排除冒烟探针 {n}"

def test_ls119_dsh_tgz_fails_on_missing_manifest_file():
    """LS-119: make_dsh_tgz 收集文件时，若清单列出的文件在本地不存在，必须终止并抛错。"""
    fake_manifest = {
        "version": "1.0",
        "files": {
            "SKILL.md": {"sha256": "123"},
            "scripts/non_existent_fake_file_xyz.py": {"sha256": "456"}
        }
    }
    with mock.patch("pathlib.Path.read_text", return_value=json.dumps(fake_manifest)):
        try:
            make_dsh_tgz.collect()
            raise AssertionError("未能拦截清单缺失文件！")
        except SystemExit as exc:
            assert "缺失" in str(exc) or "manifest" in str(exc)

def test_ls121_binary_sha256_exact_bytes():
    """LS-121: 二进制文件（如 PNG, ICO）按原始字节计算 SHA256，不经过换行归一化。"""
    # 构造一个包含 \r\n 字节序列的伪二进制数据
    bin_data = b"\x89PNG\r\n\x1a\n\x00\r\n\xff"
    tmp_bin = _TEST_HOME / "test_img.png"
    tmp_bin.write_bytes(bin_data)

    sha, sz = make_manifest.sha256_file(tmp_bin)
    import hashlib
    expected_sha = hashlib.sha256(bin_data).hexdigest()
    assert sha == expected_sha, f"LS-121 失败：二进制文件哈希被换行符替换篡改了！sha={sha}, expected={expected_sha}"
    assert sz == len(bin_data), f"LS-121 失败：大小不一致！sz={sz}, expected={len(bin_data)}"

def test_ls123_panel_build_rejects_unconsumed_block():
    """LS-123: 面板构建若有残留或缺失块占位符，必须抛出 ValueError。"""
    with tempfile.TemporaryDirectory() as td:
        tdp = pathlib.Path(td)
        (tdp / "index.html").write_text("<html><!--@@BLOCK:0@@--><!--@@BLOCK:999@@--></html>", encoding="utf-8")
        (tdp / "blocks.json").write_text(json.dumps([{"file": "b.js", "kind": "script", "open": "<script>"}]), encoding="utf-8")
        (tdp / "b.js").write_text("console.log(1)", encoding="utf-8")
        try:
            panel_build.build(src=tdp, out=None)
            raise AssertionError("未能拦截未消费的占位符！")
        except ValueError as exc:
            assert "LS-123" in str(exc)

if __name__ == "__main__":
    try:
        ok = all([
            _run("LS-117 package.json 纳入 manifest.json", test_ls117_manifest_included_in_package_json),
            _run("LS-118 AstrBot zip 排除开发探针", test_ls118_plugin_zip_excludes_probes),
            _run("LS-119 DSH tgz 遇到清单缺文件立即失败", test_ls119_dsh_tgz_fails_on_missing_manifest_file),
            _run("LS-121 二进制按原始字节计算哈希", test_ls121_binary_sha256_exact_bytes),
            _run("LS-123 面板构建强校验占位符消费", test_ls123_panel_build_rejects_unconsumed_block),
        ])
        print("ALL BATCH 6 TESTS PASSED" if ok else "FAILED")
        sys.exit(0 if ok else 1)
    finally:
        shutil.rmtree(_TEST_HOME, ignore_errors=True)
