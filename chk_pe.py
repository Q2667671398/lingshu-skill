import io, json
from pathlib import Path
log = Path(r"C:\Users\Administrator\.brain-memory\lingshu.log")
out = []
for ln in io.open(log, encoding="utf-8", errors="replace"):
    if "GET 接口内部错误" not in ln and "GET 接口" not in ln:
        continue
    try: r = json.loads(ln)
    except ValueError: continue
    out.append(json.dumps(r, ensure_ascii=False)[:900])
io.open(r"E:\<USER>\文档\程序\ls-temp\panel_err2.txt","w",encoding="utf-8").write("\n".join(out[-3:]))
