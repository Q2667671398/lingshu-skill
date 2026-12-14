import io
from pathlib import Path
NEW = "6.35.6"
for rel in ("package.json", "manifest.json"):
    p = Path(rel); s = io.open(p, encoding="utf-8").read()
    s2 = s.replace('"version": "6.35.5"', '"version": "%s"' % NEW, 1)
    if s2 != s: io.open(p, "w", encoding="utf-8", newline="").write(s2); print(rel, "->", NEW)
for rel in ("SKILL.md", "SKILL-lite.md", "SKILL-tiny.md"):
    p = Path(rel); s = io.open(p, encoding="utf-8").read()
    s2 = s.replace("version: 6.35.5", "version: %s" % NEW, 1)
    if s2 != s: io.open(p, "w", encoding="utf-8", newline="").write(s2); print(rel, "->", NEW)
p = Path("README.md"); s = io.open(p, encoding="utf-8").read()
s2 = s.replace("当前版本 **v6.35.5**", "当前版本 **v%s**" % NEW, 1)
if s2 != s: io.open(p, "w", encoding="utf-8", newline="").write(s2); print("README ->", NEW)
