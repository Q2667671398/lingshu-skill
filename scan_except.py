import io, re
from pathlib import Path
# 找"except 块里调用 log_event"的所有位置，判断哪些可能自递归
hits = []
for p in sorted(Path("scripts").glob("*.py")):
    src = io.open(p, encoding="utf-8", errors="replace").read()
    lines = src.splitlines()
    for i, ln in enumerate(lines):
        if "log_event(" not in ln:
            continue
        # 往前找最近的非空行，看是否在 except 块里
        for j in range(i-1, max(-1, i-8), -1):
            prev = lines[j].strip()
            if not prev:
                continue
            if prev.startswith("except") or prev.endswith(":") and "except" in prev:
                hits.append((p.name, i+1, ln.strip()[:80]))
            break
out = ["except 块内调用 log_event 的位置（%d 处）:" % len(hits)]
for n, ln, t in hits:
    out.append("  %-22s:%-5d %s" % (n, ln, t))
io.open(r"E:\<USER>\文档\程序\ls-temp\except_hits.txt","w",encoding="utf-8").write("\n".join(out))
