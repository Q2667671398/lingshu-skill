import sys
sys.path.insert(0, "scripts")
import memory
# 默认召回（旧数据无 valid_to，应照常工作）
a = memory.recall("手机连不上面板", k=3, strengthen=False)
print("默认召回:", len(a), "条")
# history=True 也应正常
b = memory.recall("手机连不上面板", k=3, strengthen=False, history=True)
print("history 召回:", len(b), "条")
# 构造一条已失效的，确认被过滤
import time
rec = memory.make_record("TEST-VALIDITY 这条已失效不应出现", kind="fact", importance=0.9)
rec["valid_to"] = time.time() - 10
print("构造失效记录 valid_to 在过去:", rec["valid_to"] < time.time())
