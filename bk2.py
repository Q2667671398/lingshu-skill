import io, re
s = io.open("scripts/cli.py", encoding="utf-8").read()
lines = s.splitlines()
# 收集这 10 个函数的完整文本
targets = ["_default_backup_dir","_vault_keys","_vault_crypt","_vault_encrypt",
           "_vault_decrypt","_open_backup_zip","_latest_valid_backup","_backup_drill",
           "cmd_backup","cmd_restore"]
blocks = {}
for t in targets:
    idx = next((i for i, l in enumerate(lines) if l.startswith("def " + t)), None)
    if idx is None: continue
    nxt = len(lines)
    for j in range(idx + 1, len(lines)):
        if lines[j].startswith("def ") or lines[j].startswith("class "):
            nxt = j; break
    blocks[t] = "\n".join(lines[idx:nxt])
total = sum(len(b.splitlines()) for b in blocks.values())
out = ["提取 %d 个函数，合计 %d 行" % (len(blocks), total)]
# 检查它们引用了哪些模块级名字（粗略：找大写常量和未定义函数调用）
import re as r2
names = set()
for b in blocks.values():
    for m in r2.finditer(r"\b([A-Z][A-Z0-9_]{2,})\b", b):
        names.add(m.group(1))
out.append("引用的大写常量: " + ", ".join(sorted(names))[:400])
io.open(r"E:\<USER>\文档\程序\ls-temp\backup_deps.txt", "w", encoding="utf-8").write("\n".join(out))
# 同时写出待搬内容备用
io.open(r"E:\<USER>\文档\程序\ls-temp\backup_block.py", "w", encoding="utf-8").write(
    "\n\n\n".join(blocks[t] for t in targets if t in blocks))
