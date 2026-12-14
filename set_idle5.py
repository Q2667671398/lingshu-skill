import io, json
from pathlib import Path
cfg = Path.home() / ".brain-memory" / "config.json"
d = json.load(io.open(cfg, encoding="utf-8-sig"))
old = d.get("panel_idle_minutes")
d["panel_idle_minutes"] = 5
tmp = cfg.with_suffix(".json.tmp")
tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
tmp.replace(cfg)
print("panel_idle_minutes: %r -> 5" % old)
