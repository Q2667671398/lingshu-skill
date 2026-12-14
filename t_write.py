import io, json, os, sys, tempfile
home = os.path.join(tempfile.mkdtemp(prefix="ls-lesson-"), "home")
os.environ["BRAIN_MEMORY_HOME"] = home
sys.path.insert(0, "scripts")
import brain, mem_lesson

l1 = mem_lesson.add_lesson(
    "手机连不上面板：ERR_CONNECTION_TIMED_OUT，根因是 panel_idle_minutes 空闲自杀。"
    "排查顺序要先 netstat 查服务是否还活着，再查防火墙。",
    confidence=0.9)
l2 = mem_lesson.add_lesson(
    "Python 3.13 移除了 ZipFile._file 私有属性，改用公开 pwd。不要碰标准库私有属性。",
    confidence=0.8)
rows = ["新条目1: " + json.dumps({k: l1[k] for k in ("id","symptoms","category","tags")}, ensure_ascii=False),
        "新条目2: " + json.dumps({k: l2[k] for k in ("id","symptoms","category","tags")}, ensure_ascii=False)]
# 老条目兼容性：没有新字段的也能 load
old = {"id":"les_old","text":"老教训无新字段","kind":"lesson","status":"active",
       "confidence":0.5,"times_validated":0,"evidence":[],"created":1,"updated":1}
mem_lesson.save_lessons(mem_lesson.load_lessons() + [old])
loaded = mem_lesson.load_lessons()
rows.append("load 后条数=%d，老条目无 symptoms 字段也能读：%s"
            % (len(loaded), all("text" in x for x in loaded)))
io.open(r"E:\<USER>\文档\程序\ls-temp\lesson_write.txt", "w", encoding="utf-8").write("\n".join(rows))
