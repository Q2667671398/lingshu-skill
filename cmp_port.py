import http.client, io, json, re
from pathlib import Path

cfg = json.load(io.open(Path.home()/".brain-memory"/"config.json", encoding="utf-8-sig"))
out = []
out.append("panel_require_pair = %r" % cfg.get("panel_require_pair"))

def probe(host, ua, label):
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
    out.append("%s: status=%s 大小=%d 需配对=%s 注入token=%s"
               % (label, r.status, len(html),
                  "是" if "__LS_NEED_PAIR__ = true" in html else "否",
                  ("有(%d字符)" % len(tok)) if tok else "无"))

probe("127.0.0.1:8765", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120", "电脑 127.0.0.1:8765")
probe("192.168.2.73:8765", "Mozilla/5.0 (Linux; Android 13) Chrome/120 Mobile", "手机 192.168.2.73:8765")
io.open(r"E:\<USER>\文档\程序\ls-temp\port_cmp.txt", "w", encoding="utf-8").write("\n".join(out))
