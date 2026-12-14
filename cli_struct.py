import io, re
from collections import Counter
s = io.open("scripts/cli.py", encoding="utf-8").read()
lines = s.splitlines()
# 统计顶层 def 及其行数
defs = []
cur = None
for i, ln in enumerate(lines):
    m = re.match(r"^def (\w+)", ln)
    if m:
        if cur: defs.append((cur[0], cur[1], i - cur[1]))
        cur = (m.group(1), i)
if cur: defs.append((cur[0], cur[1], len(lines) - cur[1]))
defs.sort(key=lambda x: -x[2])
out = ["cli.py 顶层函数 %d 个，最大 10 个：" % len(defs)]
for n, start, size in defs[:10]:
    out.append("  %-38s 行 %5d  长度 %4d" % (n, start + 1, size))
out.append("")
out.append("总行数 %d" % len(lines))
io.open(r"E:\<USER>\文档\程序\ls-temp\cli_struct.txt", "w", encoding="utf-8").write("\n".join(out))
