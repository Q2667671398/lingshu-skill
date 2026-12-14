import io, json
from pathlib import Path
cfg = Path.home() / ".brain-memory" / "config.json"
d = json.load(io.open(cfg, encoding="utf-8-sig"))
lines = [
    "panel_idle_minutes = %r" % d.get("panel_idle_minutes"),
    "panel_port = %r" % d.get("panel_port"),
    "panel_lan = %r" % d.get("panel_lan"),
]
io.open(r"E:\<USER>\文档\程序\ls-temp\idle.txt", "w", encoding="utf-8").write("\n".join(lines))
