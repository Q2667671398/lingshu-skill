import sys
sys.path.insert(0, "scripts")
import memory
# 新记录应带 valid_from/valid_to
r = memory.make_record("测试用：结构检查", kind="fact")
print("新记录 valid_from:", r.get("valid_from"), " valid_to:", r.get("valid_to"))
# 旧记录兼容
rows = memory.load_all()
old = [x for x in rows if "valid_from" not in x]
print("旧记录缺 valid_from 的: %d / %d（需兼容）" % (len(old), len(rows)))
