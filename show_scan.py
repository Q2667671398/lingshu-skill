import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("def cmd_backup(")
seg = s[i:i+5200]
# 找扫描逻辑
import re
for m in re.finditer(r".*(rglob|_bk_total|for f in|is_dir\(\)|EXCLUDE).*", seg):
    print(m.group(0).strip()[:110])
