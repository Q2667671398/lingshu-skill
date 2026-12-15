import io
s = io.open("scripts/memory.py", encoding="utf-8").read()
i = s.find("def make_record(")
print(s[i:i+1500])
