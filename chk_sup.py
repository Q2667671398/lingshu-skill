import io, sys
sys.path.insert(0, "scripts")
import memory
rows = memory.load_all() + memory.load_archive()
n = sum(1 for r in rows if r.get("superseded_by"))
print("带 superseded_by 的记录: %d / %d" % (n, len(rows)))
