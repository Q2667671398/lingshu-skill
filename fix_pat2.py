import io
from pathlib import Path
p = Path("scripts/lesson_extract.py")
s = io.open(p, encoding="utf-8").read()

OLD = '''    # 属性/接口缺失（实测漏过：Python 3.13 移除 ZipFile._file 这类）
    re.compile(r"\\b(?:has no attribute|no attribute|is not a function|"
               r"is not callable|was removed|已被移除|已移除)\\b[^\\s，。；;]{0,24}", re.I),
]'''
NEW = '''    # 属性/接口缺失（实测漏过：Python 3.13 移除 ZipFile._file 这类）。
    # 不用 \\b 包中文——中文字符在 \\b 边界上判定不稳，会整条匹配不上。
    re.compile(r"(?:has no attribute|no attribute|is not a function|"
               r"is not callable|was removed)[^.，。；;\\n]{0,30}", re.I),
    re.compile(r"(?:已被移除|已移除|不再支持|废弃)[^，。；;\\n]{0,24}"),
    # 带点号的属性/方法名（ZipFile._file、zf.pwd 这种跨版本易坏的私有接口）
    re.compile(r"\\b[A-Za-z_][A-Za-z0-9_]*\\.[_A-Za-z][A-Za-z0-9_]*\\b"),
]'''
assert OLD in s
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("patterns broadened")
