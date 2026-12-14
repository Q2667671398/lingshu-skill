import io, re
s = io.open("scripts/cli.py", encoding="utf-8").read()
lines = s.splitlines()
# 找出所有"备份/恢复"相关顶层函数
names = [m.group(1) for l in lines if (m := re.match(r"^def (\w+)", l))]
backup_like = [n for n in names if any(k in n.lower() for k in
              ("backup", "restore", "snapshot", "zip", "vault", "prune"))]
out = ["备份/恢复相关顶层函数 %d 个:" % len(backup_like)]
for n in backup_like:
    idx = next(i for i, l in enumerate(lines) if l.startswith("def " + n))
    # 长度
    nxt = len(lines)
    for j in range(idx + 1, len(lines)):
        if lines[j].startswith("def "):
            nxt = j; break
    out.append("  %-32s 行 %5d  长度 %4d" % (n, idx + 1, nxt - idx))
io.open(r"E:\<USER>\文档\程序\ls-temp\backup_fns.txt", "w", encoding="utf-8").write("\n".join(out))
