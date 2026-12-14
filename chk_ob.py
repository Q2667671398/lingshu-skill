import io, json
from pathlib import Path
p = json.load(io.open(Path.home()/".brain-memory"/"persona.json", encoding="utf-8-sig"))
out = []
out.append("name = %r" % (p.get("name") or (p.get("identity") or {}).get("name")))
out.append("identity keys = %s" % list((p.get("identity") or {}).keys())[:8])
ob = p.get("onboarding") or {}
out.append("onboarding = %s" % json.dumps(ob, ensure_ascii=False)[:300])
out.append("persona 顶层键 = %s" % list(p.keys())[:14])
io.open(r"E:\<USER>\文档\程序\ls-temp\ob.txt","w",encoding="utf-8").write("\n".join(out))
