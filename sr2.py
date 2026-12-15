import io
s = io.open("scripts/mem_recall.py", encoding="utf-8").read()
i = s.find("def recall(")
print(s[i:i+430])
