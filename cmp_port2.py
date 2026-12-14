import http.client, io, json, re
from pathlib import Path

cfg = json.load(io.open(Path.home()/".brain-memory"/"config.json", encoding="utf-8-sig"))
rows = []
rows.append("panel_require_pair = %r" % cfg.get("panel_require_pair"))

def probe(host, ua):
    c = http.client.HTTPConnection("127.0.0.1", 8765, timeout=10)
    c.putrequest("GET", "/", skip_host=True)
    c.putheader("Host", host)
    c.putheader("User-Agent", ua)
    c.endheaders()
    r = c.getresponse()
    html = r.read().decode("utf-8", "replace")
    c.close()
    m = re.search(r'PANEL_TOKEN\s*=\s*"([^"]*)"', html)
    tok = m.group(1) if m else ""
    need = "YES" if "__LS_NEED_PAIR__ = true" in html else "NO"
    return "status=%s size=%d need_pair=%s token=%s" % (
        r.status, len(html), need, ("len%d" % len(tok)) if tok else "none")

rows.append("DESKTOP 127.0.0.1:8765 -> " + probe("127.0.0.1:8765", "Mozilla/5.0 (Windows NT 10.0)"))
rows.append("PHONE 192.168.2.73:8765 -> " + probe("192.168.2.73:8765", "Mozilla/5.0 (Linux; Android 13) Mobile"))
io.open(r"E:\<USER>\文档\程序\ls-temp\port_cmp2.txt", "w", encoding="utf-8").write("\n".join(rows))
