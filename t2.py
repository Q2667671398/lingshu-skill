import io, sys
sys.path.insert(0, "scripts")
import importlib, lesson_extract as le
importlib.reload(le)
r = le.enrich("Python 3.13 移除 ZipFile._file，每备份刷一条 warn，改用公开 pwd 属性")
io.open(r"E:\<USER>\文档\程序\ls-temp\ex2.txt", "w", encoding="utf-8").write(
    "symptoms=" + str(r["symptoms"]) + "\ncategory=" + r["category"] + "\ntags=" + str(r["tags"]))
