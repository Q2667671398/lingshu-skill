import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("def cmd_backup(")
seg = s[i:].splitlines()
for k in range(205, 250):
    if k < len(seg):
        print("%4d| %s" % (k+1, seg[k]))
