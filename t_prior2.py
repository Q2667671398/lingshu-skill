import io, os, sys, tempfile
home = os.path.join(tempfile.mkdtemp(prefix="ls-pri2-"), "home")
os.environ["BRAIN_MEMORY_HOME"] = home
sys.path.insert(0, "scripts")
import brain, mem_lesson, memory

mem_lesson.add_lesson(
    "手机连不上面板：ERR_CONNECTION_TIMED_OUT，根因是 panel_idle_minutes 空闲自杀。要先 netstat 看服务活着没。",
    confidence=0.9)
les = mem_lesson.load_lessons()[0]
rows = ["symptoms=%s" % (les.get("symptoms"),), "category=%s" % les.get("category"),
        "tags=%s" % (les.get("tags"),)]
# 用各种措辞检索
for q in ["ERR_CONNECTION_TIMED_OUT", "手机连不上面板", "面板 空闲自杀",
          "netstat 服务", "connection timed out"]:
    r = memory.prior_work(q, k=6)
    n = len(r.get("lessons") or [])
    rows.append("prior(%r) -> %d 条" % (q, n))
io.open(r"E:\<USER>\文档\程序\ls-temp\prior2.txt", "w", encoding="utf-8").write("\n".join(rows))
