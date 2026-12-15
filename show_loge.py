import io
s = io.open("scripts/core.py", encoding="utf-8").read()
i = s.find("def log_event(")
# 打印完整函数（到下一个顶层 def）
j = s.find("\ndef ", i+10)
print(s[i:j])
