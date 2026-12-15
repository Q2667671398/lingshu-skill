import io
s = io.open("scripts/memory.py", encoding="utf-8").read()
i = s.find("def recall(")
print(s[i:i+520])
print("---")
# 返回记录的关键字段
j = s.find("return ", i)
print(s[j:j+260])
