import io
from pathlib import Path
p = Path("panel_src/styles/base.css")
s = io.open(p, encoding="utf-8").read()
if "reco-arrow" in s:
    print("already"); raise SystemExit(0)
add = '''
  /* v6.39.0：推荐卡片折叠箭头（默认收起，点开旋 90°） */
  .reco-card > summary::-webkit-details-marker{display:none}
  .reco-card > summary{outline-offset:4px}
  .reco-arrow{display:inline-block;transition:transform .18s ease;color:var(--faint);font-size:11px}
  .reco-card[open] .reco-arrow{transform:rotate(90deg)}
'''
anchor = "  body.nav-open aside{transform:translateX(0)}"
assert anchor in s
s = s.replace(anchor, add + anchor, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("reco arrow css added")
