import os, sys, tempfile
home = tempfile.mkdtemp(prefix="ls-slot-")
os.environ["BRAIN_MEMORY_HOME"] = home
sys.path.insert(0, "scripts")
import brain, memory

# 用户先说自己叫 Alice，再说叫 Bob
r1, h1 = memory.remember("我叫 Alice", "fact", 0.9, [], [], "user")
print("第1条:", r1["id"], h1)
r2, h2 = memory.remember("我叫 Bob", "fact", 0.9, [], [], "user")
print("第2条:", r2["id"], h2, "slot_change:", r2.get("slot_change"))

rows = memory.load_all()
for m in rows:
    print("  %s superseded_by=%s valid_to=%s" % (
        m["id"], m.get("superseded_by"), m.get("valid_to")))
