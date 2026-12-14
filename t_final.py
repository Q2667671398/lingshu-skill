import io, sys
sys.path.insert(0, "scripts")
import lesson_extract as le
cases = [
    "手机连不上面板：ERR_CONNECTION_TIMED_OUT，panel_idle_minutes 空闲自杀",
    "手机上输 127.0.0.1 指的是手机自己，永远连不上电脑",
    "NameError: name actr_base_level is not defined",
    "Python 3.13 移除 ZipFile._file，改用 pwd",
    "pnpm 把 node_modules 重置，覆盖了本地修复",
    "GBK 编码乱码 UnicodeDecodeError",
]
rows = []
for c in cases:
    r = le.enrich(c)
    rows.append("IN : " + c[:36])
    rows.append("  cat=%s sym=%s" % (r["category"] or "-", r["symptoms"]))
    rows.append("  tags=%s" % (r["tags"],))
io.open(r"E:\<USER>\文档\程序\ls-temp\ex_final.txt", "w", encoding="utf-8").write("\n".join(rows))
