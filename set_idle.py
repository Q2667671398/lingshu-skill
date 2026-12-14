import io, json, shutil, time
from pathlib import Path
cfg = Path.home() / ".brain-memory" / "config.json"
bak = cfg.with_name(cfg.name + ".bak-%s" % time.strftime("%Y%m%d-%H%M%S"))
shutil.copy2(cfg, bak)
d = json.load(io.open(cfg, encoding="utf-8-sig"))
old = d.get("panel_idle_minutes")
d["panel_idle_minutes"] = 0            # 0 = 永不因空闲退出，手机随时能连
tmp = cfg.with_suffix(".json.tmp")
tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
tmp.replace(cfg)
print("panel_idle_minutes: %r -> 0 (永不空闲退出)" % old)
print("备份:", bak.name)
