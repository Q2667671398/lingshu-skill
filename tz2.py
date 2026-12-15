import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("def cmd_backup(")
j = s.find("def cmd_restore(")
seg = s[i:j]
# 在 cmd_backup 内找 testzip / 完整性
for k, ln in enumerate(seg.splitlines(), 1):
    if any(w in ln for w in ("testzip", "完整性", "校验")):
        print("%4d| %s" % (k, ln.strip()[:110]))
