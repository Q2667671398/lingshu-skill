# -*- coding: utf-8 -*-
"""测试：鸡生蛋防线——install_skill 从不同目录的源装灵枢走子进程，且成功"""
import sys, json
from pathlib import Path
sys.path.insert(0, r'e:\<USER>\文档\程序\灵枢-skill\scripts')
import growth

src = Path(r'e:\<USER>\文档\程序\灵枢-skill')
installed = growth._find_installed('lingshu')
print('installed:', installed)
print('source==installed?', src.resolve() == installed.resolve())

r = growth.install_skill('lingshu', from_dir=str(src), force=True, accept_risk=True)
print('state:', r.get('state'))
print('path:', r.get('path'))

# 校验装好的副本哈希与 dev manifest 一致
import hashlib
mf = json.loads((src/'manifest.json').read_text(encoding='utf-8-sig'))
dst = Path(r['path']).parent
def norm(b):
    if b.startswith(b'\xef\xbb\xbf'): b = b[3:]
    return b.replace(b'\r\n', b'\n')
bad = []
for rel, info in mf['files'].items():
    p = dst/rel
    if not p.is_file():
        bad.append((rel, 'missing')); continue
    if hashlib.sha256(norm(p.read_bytes())).hexdigest() != info['sha256'].lower():
        bad.append((rel, 'hash'))
print('mismatches:', bad or 'NONE')
