import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("def cmd_backup(")
j = s.find("def cmd_restore(")
seg = s[i:j].splitlines()
# 找 writestr 和 with zipfile 的收尾
for k, ln in enumerate(seg, 1):
    t = ln.strip()
    if "writestr" in t or "zipfile.ZipFile" in t or "os.replace" in t or "_bk_i" in t:
        print("%4d| %s" % (k, t[:105]))
