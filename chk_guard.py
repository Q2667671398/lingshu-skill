import io, json, time
from pathlib import Path
log = Path(r"C:\Users\Administrator\.brain-memory\lingshu.log")
stats = {}
for ln in io.open(log, encoding="utf-8", errors="replace"):
    if "死保险拦截空态" not in ln and "拦截空态并已自愈" not in ln:
        continue
    try: r = json.loads(ln)
    except ValueError: continue
    key = "WARN写回失败" if "死保险拦截空态" in ln else "INFO自愈成功"
    d = stats.setdefault(key, {"n": 0, "first": 0, "last": 0})
    d["n"] += 1
    ts = r.get("ts") or 0
    d["first"] = min(d["first"] or ts, ts) if d["first"] else ts
    d["last"] = max(d["last"], ts)
out = []
for k, v in stats.items():
    out.append("%s: %d 条  首 %s  尾 %s" % (
        k, v["n"],
        time.strftime("%m-%d %H:%M", time.localtime(v["first"])),
        time.strftime("%m-%d %H:%M", time.localtime(v["last"]))))
out.append("日志文件大小 = %.1f MB" % (log.stat().st_size / 1048576))
io.open(r"E:\<USER>\文档\程序\ls-temp\guard_log.txt","w",encoding="utf-8").write("\n".join(out))
