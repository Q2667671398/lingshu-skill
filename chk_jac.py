import io, sys
sys.path.insert(0, "scripts")
import memory
# 实测 jaccard：名字变更场景
for a, b in [("我叫 Alice", "我叫 Bob"),
             ("我叫砚", "我叫小明"),
             ("我的职业是程序员", "我的职业是设计师"),
             ("我住在北京", "我住在上海")]:
    ja = memory.jaccard(memory.terms(a), memory.terms(b))
    print("%-12s vs %-12s jaccard=%.3f  terms_a=%s terms_b=%s"
          % (a, b, ja, sorted(memory.terms(a))[:6], sorted(memory.terms(b))[:6]))
