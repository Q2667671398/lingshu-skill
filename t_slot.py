import sys
sys.path.insert(0, "scripts")
import mem_slot
cases = [
    ("我叫 Alice", "我叫 Bob"),
    ("我叫砚", "我叫小明"),
    ("我的职业是程序员", "我的职业是设计师"),
    ("我住在北京", "我住在上海"),
    ("我的年龄是 30", "我的年龄是 31"),
    # 反例：不该判为改口
    ("我喜欢猫", "我喜欢狗"),
    ("我叫 Alice", "我叫 Alice"),
    ("今天天气不错", "明天要下雨"),
]
for a, b in cases:
    r = mem_slot.same_slot_change(a, b)
    print("%-18s vs %-18s -> %s" % (a, b, r if r else "（不算改口）"))
