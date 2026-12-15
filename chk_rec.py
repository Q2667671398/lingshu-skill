import io, sys, json
sys.path.insert(0, "scripts")
import memory
rows = memory.load_all()
print("记录数:", len(rows))
r = rows[0]
print("字段:", sorted(r.keys()))
print()
print("示例:", json.dumps({k: r[k] for k in list(r)[:10]}, ensure_ascii=False)[:300])
