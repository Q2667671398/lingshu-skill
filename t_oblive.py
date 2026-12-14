import io, http.client, json
from pathlib import Path
cfg = json.load(io.open(Path.home()/".brain-memory"/"config.json", encoding="utf-8-sig"))
c = http.client.HTTPConnection("127.0.0.1", 8765, timeout=15)
c.request("GET", "/api/overview?light=1", headers={"Authorization": "Bearer " + cfg["panel_token"]})
r = c.getresponse(); d = json.loads(r.read().decode()); c.close()
ob = d.get("onboarding") or {}
io.open(r"E:\<USER>\文档\程序\ls-temp\ob_live.txt","w",encoding="utf-8").write(
    "status=%s completed=%r stage=%r" % (r.status, ob.get("completed"), ob.get("stage")))
