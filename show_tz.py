import io
s = io.open("scripts/cli_backup.py", encoding="utf-8").read()
i = s.find("testzip")
print(s[max(0,i-2200):i+900])
