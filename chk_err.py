import io, json, time
from pathlib import Path
log = Path(r"C:\Users\Administrator\.brain-memory\lingshu.log")
cut = time.time() - 3*86400
rows = []
for ln in io.open(log, encoding="utf-8", errors="replace"):
    if '"level": "error"' not in ln:
        continue
    try: r = json.loads(ln)
    except ValueError: continue
    if (r.get("ts") or 0) < cut: continue
    rows.append(r)
out = ["近3天 error 共 %d 条" % len(rows)]
for r in rows[-8:]:
    out.append("%s [%s] %s" % (time.strftime("%m-%d %H:%M", time.localtime(r.get("ts") or 0)),
                               r.get("kind"), str(r.get("msg") or "")[:110]))
io.open(r"E:\<USER>\文档\程序\ls-temp\errs.txt","w",encoding="utf-8").write("\n".join(out))
