import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("def cmd_backup(")
j = s.find("def cmd_restore(")
seg = s[i:j].splitlines()
for k in range(100, 150):
    if k < len(seg):
        print("%4d| %s" % (k+1, seg[k]))
