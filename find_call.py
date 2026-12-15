import io, re
s = io.open("scripts/cli.py", encoding="utf-8").read()
i = s.find('if args.cmd == "recall"')
seg = s[i:i+2000]
# 找 recall( 调用
for m in re.finditer(r"recall\(", seg):
    st = max(0, m.start()-200)
    print(seg[st:m.start()+400])
    break
