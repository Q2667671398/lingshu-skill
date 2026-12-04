# -*- coding: utf-8 -*-
"""LS-033 回归：manifest 损坏/为空必须 fail-closed（不得降级为"无校验全量部署"）。

背景：旧实现把 manifest 解析异常吞成 src_manifest=None，而 None 会让
「清单即发布范围」过滤与 SHA256 门禁整段跳过 → 损坏清单反而变成无校验部署。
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


def test_corrupt_manifest_rejected():
    """清单 JSON 语法损坏 → 必须抛错且目标目录不被改动。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls033_a_'))
    try:
        src = _mk_src(base / 'src')
        (src / 'manifest.json').write_text('{ not valid json ', encoding='utf-8')
        dst = base / 'dst'
        dst.mkdir()
        (dst / 'SKILL.md').write_text('# old\n', encoding='utf-8')
        old_bytes = (dst / 'SKILL.md').read_bytes()
        try:
            growth.apply_update(src, dst)
        except ValueError as e:
            assert 'manifest' in str(e).lower(), f'错误信息该提到 manifest：{e}'
        else:
            raise AssertionError('损坏的 manifest 未被拒绝（fail-open！）')
        assert (dst / 'SKILL.md').read_bytes() == old_bytes, '目标目录被改动了'
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_empty_files_manifest_rejected():
    """清单合法但没有 files / files 为空 → 必须拒绝（否则放行任意文件）。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls033_b_'))
    try:
        for doc in ({'version': '1.0'}, {'version': '1.0', 'files': {}}):
            src = _mk_src(base / ('src_' + ('nofiles' if 'files' not in doc else 'emptyfiles')))
            (src / 'manifest.json').write_text(json.dumps(doc), encoding='utf-8')
            dst = base / ('dst_' + ('nofiles' if 'files' not in doc else 'emptyfiles'))
            dst.mkdir()
            (dst / 'SKILL.md').write_text('# old\n', encoding='utf-8')
            try:
                growth.apply_update(src, dst)
            except ValueError as e:
                assert 'files' in str(e), f'错误信息该提到 files：{e}'
            else:
                raise AssertionError(f'空清单未被拒绝：{doc}')
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_manifest_not_object_rejected():
    """清单顶层是数组/字符串 → 必须拒绝。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls033_c_'))
    try:
        src = _mk_src(base / 'src')
        (src / 'manifest.json').write_text('[1,2,3]', encoding='utf-8')
        dst = base / 'dst'
        dst.mkdir()
        try:
            growth.apply_update(src, dst)
        except ValueError:
            pass
        else:
            raise AssertionError('非对象清单未被拒绝')
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_valid_manifest_still_works():
    """正常清单仍能通过（防止修过头把正常更新也拦了）。"""
    base = pathlib.Path(tempfile.mkdtemp(prefix='ls033_d_'))
    try:
        src = _mk_src(base / 'src')
        # 用真实哈希构造合法清单
        files = {}
        for rel in ('SKILL.md', 'scripts/a.py'):
            p = src / rel
            files[rel] = {'sha256': growth._sha256_file(p)}
        (src / 'manifest.json').write_text(
            json.dumps({'version': 'x', 'files': files}), encoding='utf-8')
        dst = base / 'dst'
        dst.mkdir()
        (dst / 'SKILL.md').write_text('# old\n', encoding='utf-8')
        growth.apply_update(src, dst)
        assert (dst / 'SKILL.md').read_text(encoding='utf-8') == '# skill\n', '未部署新内容'
        assert (dst / 'scripts' / 'a.py').is_file(), '未部署 scripts/a.py'
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == '__main__':
    ok = all([
        _run('损坏 manifest 被拒绝', test_corrupt_manifest_rejected),
        _run('空/缺 files 清单被拒绝', test_empty_files_manifest_rejected),
        _run('非对象清单被拒绝', test_manifest_not_object_rejected),
        _run('合法清单正常通过', test_valid_manifest_still_works),
    ])
    print(('4/4 passed' if ok else 'FAILED'))
    sys.exit(0 if ok else 1)
