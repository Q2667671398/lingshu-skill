import io, re
from collections import Counter
s = io.open("scripts/cli.py", encoding="utf-8").read()
lines = s.splitlines()
start = next(i for i, l in enumerate(lines) if l.startswith("def _main"))
seg = lines[start:start+3538]
cmds = re.findall(r'args\.cmd\s*==\s*"([^"]+)"', "\n".join(seg))
groups = Counter()
for c in cmds:
    groups[c.split("_")[0] if "_" in c else c] += 1
out = ["_main 内 args.cmd 分支数: %d" % len(cmds),
       "去重后命令数: %d" % len(set(cmds)),
       "",
       "按前缀分组（前 20）:"]
for k, v in groups.most_common(20):
    out.append("  %-14s %d" % (k, v))
out.append("")
out.append("全部命令: " + ", ".join(sorted(set(cmds))))
io.open(r"E:\<USER>\文档\程序\ls-temp\main_cmds.txt", "w", encoding="utf-8").write("\n".join(out))
