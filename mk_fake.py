import io, json
# 造一个高基线（50%），当前 16.7% 应该被拦下
p = "E:/<USER>/文档/程序/灵枢-skill/测试/bench/fake_high.json"
io.open(p, "w", encoding="utf-8").write(json.dumps(
    {"ts": "fake", "k": 8, "total": 30, "passed": 15, "rate": 0.5}, ensure_ascii=False))
print("已造假基线 50%")
