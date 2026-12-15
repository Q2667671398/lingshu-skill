import io, sys
sys.path.insert(0, "scripts")
import memory
rows = memory.recall("手机连不上面板", k=3, strengthen=False)
print("类型:", type(rows), "长度:", len(rows))
if rows:
    r0 = rows[0]
    print("元素类型:", type(r0))
    if isinstance(r0, tuple):
        print("tuple 长度:", len(r0))
        for i, x in enumerate(r0):
            print("  [%d] %s: %s" % (i, type(x).__name__, str(x)[:80]))
    else:
        print("keys:", list(r0.keys())[:12])
