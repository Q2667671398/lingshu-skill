import io
s = io.open("scripts/mem_recall.py", encoding="utf-8").read()
i = s.find("def recall(")
j = s.find("\ndef ", i+10)
seg = s[i:j].splitlines()
# 找候选加载/过滤相关行
for k, ln in enumerate(seg, 1):
    t = ln.strip()
    if any(w in t for w in ("load_all(", "cand", "for m in", "if not m", "continue", "records =", "pool")):
        print("%4d| %s" % (k, t[:100]))
