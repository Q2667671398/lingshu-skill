import io, re, ast
# 找出 cli_backup.py 里引用的、但没在此文件定义的模块级大写常量
backup_src = io.open("scripts/cli_backup.py", encoding="utf-8").read()
cli_src = io.open("scripts/cli.py", encoding="utf-8").read()

# cli_backup 里引用的大写名
used = set(re.findall(r"\b([A-Z][A-Z0-9_]{2,})\b", backup_src))
# cli_backup 自己定义的
own = set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", backup_src, re.M))
# core 提供的（保守：从 core.py 找）
core_src = io.open("scripts/core.py", encoding="utf-8").read()
core_names = set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", core_src, re.M))
# cli.py 定义的
cli_names = set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", cli_src, re.M))

need_from_cli = sorted(used - own - core_names - {"TRUE", "FALSE", "NONE"})
real = [n for n in need_from_cli if n in cli_names]
out = ["cli_backup 需要从 cli 取的大写常量:"]
for n in real: out.append("  " + n)
out.append("")
out.append("其余(可能是注释里的词): " + ", ".join(n for n in need_from_cli if n not in cli_names)[:300])
io.open(r"E:\<USER>\文档\程序\ls-temp\missing_consts.txt", "w", encoding="utf-8").write("\n".join(out))
