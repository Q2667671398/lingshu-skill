import io
s = io.open("scripts/panel_server.py", encoding="utf-8").read()
# 找 full 分支的 return dict（在 light 分支之后）
i = s.find('records = brain.load_all() + brain.load_archive()')
seg = s[i:i+9000]
print("full 段含 onboarding:", '"onboarding"' in seg)
print("full 段含 persona:", '"persona"' in seg)
# 找 full 的 return 起点
j = seg.find("return {")
print("--- full return 前 700 字符 ---")
print(seg[j:j+700] if j>=0 else "未找到 return {")
