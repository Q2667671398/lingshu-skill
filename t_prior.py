import io, json, os, sys, tempfile
home = os.path.join(tempfile.mkdtemp(prefix="ls-pri-"), "home")
os.environ["BRAIN_MEMORY_HOME"] = home
sys.path.insert(0, "scripts")
import brain, mem_lesson, memory

# 写一条"中文描述+英文症状"的教训
mem_lesson.add_lesson(
    "手机连不上面板，浏览器超时；根因是空闲自动退出，排查要先看服务是否还在监听",
    confidence=0.9)
rows = ["写入 1 条教训（正文是中文，症状是英文错误码）"]
les = mem_lesson.load_lessons()[0]
rows.append("自动字段: symptoms=%s category=%s" % (les.get("symptoms"), les.get("category")))

# 关键测试：用**报错文本**去 prior，看能不能命中
for q in ["ERR_CONNECTION_TIMED_OUT", "connection timed out", "手机连不上面板"]:
    r = memory.prior_work(q, k=6)
    n = len(r.get("lessons") or [])
    rows.append("prior(%r) -> lessons 命中 %d 条" % (q, n))
io.open(r"E:\<USER>\文档\程序\ls-temp\prior_test.txt", "w", encoding="utf-8").write("\n".join(rows))
