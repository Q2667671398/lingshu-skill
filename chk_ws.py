import io, http.client, json
from pathlib import Path
cfg = json.load(io.open(Path.home()/".brain-memory"/"config.json", encoding="utf-8-sig"))
c = http.client.HTTPConnection("127.0.0.1", 8765, timeout=15)
c.request("GET", "/api/workspace", headers={"Authorization": "Bearer " + cfg["panel_token"]})
r = c.getresponse(); d = json.loads(r.read().decode()); c.close()
ob = d.get("onboarding") or {}
out = ["status=%s" % r.status,
       "onboarding.completed = %r" % ob.get("completed"),
       "onboarding.stage = %r" % ob.get("stage"),
       "onboarding.name = %r" % ob.get("name"),
       "workspace 顶层键 = %s" % list(d.keys())[:12]]
io.open(r"E:\<USER>\文档\程序\ls-temp\ws.txt","w",encoding="utf-8").write("\n".join(out))
