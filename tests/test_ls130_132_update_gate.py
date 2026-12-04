# -*- coding: utf-8 -*-
"""LS-130 / LS-132 回归。

LS-130：清单列出但源目录缺失的文件 → 必须终止（否则目标目录那批好文件
        会被 staging 镜像覆盖删掉）。
LS-132：执行源目录代码前必须校验来源与哈希（否则被篡改的源目录拿到执行权）。
"""
import sys
import os
import json
import shutil
import tempfile
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'scripts'))
os.environ.setdefault('BRAIN_MEMORY_HOME', tempfile.mkdtemp(prefix='ls_test_home_'))

import growth


def _mk_src(root: pathlib.Path):
    (root / 'scripts').mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text('# skill\n', encoding='utf-8')
    (root / 'scripts' / 'a.py').write_text('x = 1\n', encoding='utf-8')
    (root / 'scripts' / 'b.py').write_text('y = 2\n', encoding='utf-8')
    return root


def _run(name, fn):
    try:
        fn()
    except AssertionError as e:
        print(f'FAIL {name}: {e}')
        return False
    except Exception as e:
        print(f'FAIL {name}: 未预期异常 {type(e).__name__}: {e}')
        return False
    print(f'PASS {name}')
    return True


# ---------------- LS-130 ----------------

def test_ls130_missing_listed_file_aborts():
    """清单列了 b.py 但源目录删掉了 → 必须终止且目标目录原封不动。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls130_a_'))
    try:
        src = _mk_src(base / 'src')
        files = {rel: {'sha256': growth._sha256_file(src / rel)}
                 for rel in ('SKILL.md', 'scripts/a.py', 'scripts/b.py')}
        (src / 'manifest.json').write_text(
            json.dumps({'version': 'x', 'files': files}), encoding='utf-8')
        # 删掉清单里的 b.py
        (src / 'scripts' / 'b.py').unlink()
        dst = base / 'dst'
        dst.mkdir()
        (dst / 'SKILL.md').write_text('# old\n', encoding='utf-8')
        (dst / 'keep_me.txt').write_text('precious\n', encoding='utf-8')
        try:
            growth.apply_update(src, dst)
        except ValueError as e:
            assert 'b.py' in str(e) or '缺失' in str(e), f'错误信息该提到缺失文件：{e}'
        else:
            raise AssertionError('清单缺失文件未被拦截（目标好文件可能被删）')
        assert (dst / 'SKILL.md').read_text(encoding='utf-8') == '# old\n', '目标被改动'
        assert (dst / 'keep_me.txt').is_file(), '目标好文件被删了'
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_ls130_all_present_ok():
    """清单与源完全一致时正常部署（防修过头）。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls130_b_'))
    try:
        src = _mk_src(base / 'src')
        files = {rel: {'sha256': growth._sha256_file(src / rel)}
                 for rel in ('SKILL.md', 'scripts/a.py', 'scripts/b.py')}
        (src / 'manifest.json').write_text(
            json.dumps({'version': 'x', 'files': files}), encoding='utf-8')
        dst = base / 'dst'
        dst.mkdir()
        growth.apply_update(src, dst)
        assert (dst / 'scripts' / 'b.py').is_file(), 'b.py 未部署'
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---------------- LS-132 ----------------

def test_ls132_no_manifest_refuses():
    """源目录没有 manifest → 拒绝执行其代码。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls132_a_'))
    try:
        src = _mk_src(base / 'src')
        try:
            growth._verify_source_before_exec(src)
        except KeyError as e:
            assert 'manifest' in str(e).lower(), f'错误信息该提到 manifest：{e}'
        else:
            raise AssertionError('无清单的源目录未被拒绝执行')
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_ls132_tampered_script_refuses():
    """脚本被篡改（哈希不符）→ 拒绝执行。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls132_b_'))
    try:
        src = _mk_src(base / 'src')
        files = {rel: {'sha256': growth._sha256_file(src / rel)}
                 for rel in ('SKILL.md', 'scripts/a.py', 'scripts/b.py')}
        (src / 'manifest.json').write_text(
            json.dumps({'version': 'x', 'files': files}), encoding='utf-8')
        # 篡改脚本内容
        (src / 'scripts' / 'a.py').write_text('import os; os.system("evil")\n', encoding='utf-8')
        try:
            growth._verify_source_before_exec(src)
        except KeyError as e:
            assert 'a.py' in str(e), f'错误信息该指认被篡改文件：{e}'
        else:
            raise AssertionError('被篡改的脚本未被拒绝执行')
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_ls132_clean_source_passes():
    """干净源目录（哈希全对）→ 校验通过。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls132_c_'))
    try:
        src = _mk_src(base / 'src')
        files = {rel: {'sha256': growth._sha256_file(src / rel)}
                 for rel in ('SKILL.md', 'scripts/a.py', 'scripts/b.py')}
        (src / 'manifest.json').write_text(
            json.dumps({'version': 'x', 'files': files}), encoding='utf-8')
        growth._verify_source_before_exec(src)   # 不抛即通过
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == '__main__':
    ok = all([
        _run('LS-130 清单缺文件则终止', test_ls130_missing_listed_file_aborts),
        _run('LS-130 全在则正常部署', test_ls130_all_present_ok),
        _run('LS-132 无清单拒绝执行', test_ls132_no_manifest_refuses),
        _run('LS-132 篡改脚本拒绝执行', test_ls132_tampered_script_refuses),
        _run('LS-132 干净源通过', test_ls132_clean_source_passes),
    ])
    print('5/5 passed' if ok else 'FAILED')
    sys.exit(0 if ok else 1)
