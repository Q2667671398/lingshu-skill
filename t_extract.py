import io, json, sys
sys.path.insert(0, "scripts")
import lesson_extract as le

cases = [
    "手机连不上面板：ERR_CONNECTION_TIMED_OUT，根因是 panel_idle_minutes 空闲自杀，先查 netstat 再查防火墙",
    "NameError: name actr_base_level is not defined —— memory.py 显式清单漏了 actr_base_level，循环导入导致",
    "Python 3.13 移除 ZipFile._file，每备份刷一条 warn，改用公开 pwd 属性",
    "pnpm 把 node_modules 里的 lingshu-skill 还原成 registry 版本，覆盖了本地修复",
]
rows = []
for c in cases:
    r = le.enrich(c)
    rows.append("输入: " + c[:40])
    rows.append("  symptoms=" + str(r["symptoms"]))
    rows.append("  category=" + r["category"])
    rows.append("  tags=" + str(r["tags"]))
io.open(r"E:\<USER>\文档\程序\ls-temp\extract_test.txt", "w", encoding="utf-8").write("\n".join(rows))
