import io, json
from pathlib import Path
p = Path(r"C:\Users\Administrator\.brain-memory\knowledge.jsonl")
ids = {"k_ecaab09d97","k_7c5c12f88a","k_70dfdb0b28","k_ae258e041f"}
out = []
for ln in io.open(p, encoding="utf-8", errors="replace"):
    try: r = json.loads(ln)
    except ValueError: continue
    if r.get("id") in ids:
        out.append("=== %s [%s] ===" % (r.get("id"), r.get("status")))
        out.append("title: " + str(r.get("title") or "")[:90])
        out.append("body : " + str(r.get("body") or "")[:150])
        out.append("src  : %s  confidence=%s  source_ids=%s" % (
            r.get("source"), r.get("confidence"), (r.get("source_ids") or [])[:2]))
io.open(r"E:\<USER>\文档\程序\ls-temp\review4.txt","w",encoding="utf-8").write("\n".join(out))
