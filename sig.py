import io
s = io.open("scripts/mem_recall.py", encoding="utf-8").read()
i = s.find("def recall(")
# 只打印签名部分（到闭合括号）
depth = 0
for k in range(i, i+1200):
    c = s[k]
    if c == "(": depth += 1
    elif c == ")":
        depth -= 1
        if depth == 0:
            print(s[i:k+2]); break
