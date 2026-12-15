import io
s = io.open("scripts/mem_recall.py", encoding="utf-8").read()
i = s.find("    records = [m for m in records if not m.get(\"superseded_by\")]")
print("找到 superseded 过滤行:", i > 0)
if i > 0:
    for k in range(max(0, i-700), i+240):
        pass
    print(s[max(0,i-620):i+240])
