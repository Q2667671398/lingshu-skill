import io, re
s = io.open("scripts/memory.py", encoding="utf-8").read()
lines = s.splitlines()
defs = []
cur = None
for i, ln in enumerate(lines):
    m = re.match(r"^def (\w+)", ln)
    if m:
        if cur: defs.append((cur[0], cur[1], i - cur[1]))
        cur = (m.group(1), i)
if cur: defs.append((cur[0], cur[1], len(lines) - cur[1]))
defs.sort(key=lambda x: -x[2])
out = ["memory.py 顶层函数 %d 个，最大 8 个：" % len(defs)]
for n, st, sz in defs[:8]:
    out.append("  %-36s 行 %5d  长度 %4d" % (n, st + 1, sz))
io.open(r"E:\<USER>\文档\程序\ls-temp\mem_struct.txt", "w", encoding="utf-8").write("\n".join(out))
