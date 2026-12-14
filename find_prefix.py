import io
from pathlib import Path
# 在全部脚本里找"教训 · "这个前缀的生成处
for p in Path("scripts").glob("*.py"):
    try: s = p.read_text(encoding="utf-8", errors="replace")
    except OSError: continue
    for i, ln in enumerate(s.splitlines(), 1):
        if "教训 ·" in ln or "教训 \u00b7" in ln:
            print("%s:%d  %s" % (p.name, i, ln.strip()[:100]))
