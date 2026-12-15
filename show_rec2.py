import io
s = io.open("scripts/memory.py", encoding="utf-8").read()
i = s.find("def make_record(")
j = s.find("\n    return rec", i)
seg = s[i:j+60].splitlines()
# 只打印 rec = { ... } 那段
start = next(k for k,l in enumerate(seg) if l.strip().startswith("rec = {"))
for k in range(start, min(start+30, len(seg))):
    print(seg[k])
