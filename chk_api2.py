import io, http.client, json
from pathlib import Path
cfg = json.load(io.open(Path.home()/".brain-memory"/"config.json", encoding="utf-8-sig"))
paths = ["/api/config", "/api/overview?light=1", "/api/insights?light=1"]
out = []
for p in paths:
    try:
        c = http.client.HTTPConnection("127.0.0.1", 8765, timeout=20)
        c.request("GET", p, headers={"Authorization": "Bearer " + cfg["panel_token"]})
        r = c.getresponse(); body = r.read().decode("utf-8", "replace")[:90]
        c.close()
        out.append("%s -> %s %s" % (p, r.status, body.replace("\n", " ")))
    except Exception as e:
        out.append("%s -> EXC %s" % (p, e))
io.open(r"E:\<USER>\文档\程序\ls-temp\api_now2.txt","w",encoding="utf-8").write("\n".join(out))
