import io
from pathlib import Path
p = Path("scripts/lesson_extract.py")
s = io.open(p, encoding="utf-8").read()

OLD = '''    # 常见运维错误短语
    re.compile(r"\\b(?:connection refused|connection reset|timed? ?out|timeout|"
               r"not defined|not found|permission denied|access is denied|"
               r"bad file descriptor|broken pipe|no such file)\\b", re.I),
]'''
NEW = '''    # 常见运维错误短语
    re.compile(r"\\b(?:connection refused|connection reset|timed? ?out|timeout|"
               r"not defined|not found|permission denied|access is denied|"
               r"bad file descriptor|broken pipe|no such file)\\b", re.I),
    # 属性/接口缺失（实测漏过：Python 3.13 移除 ZipFile._file 这类）
    re.compile(r"\\b(?:has no attribute|no attribute|is not a function|"
               r"is not callable|was removed|已被移除|已移除)\\b[^\\s，。；;]{0,24}", re.I),
]'''
assert OLD in s
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("attribute pattern added")
