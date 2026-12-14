import io, sys
sys.path.insert(0, "scripts")
import shape_audit
rep = shape_audit.audit()
tr = rep.get("trend") or {}
rows = ["window_days=%s total_now=%s total_before=%s new=%s"
        % (tr.get("window_days"), tr.get("total_now"), tr.get("total_before"), tr.get("new_in_window")),
        "alerts=%d" % len(tr.get("alerts") or [])]
for g in (tr.get("grown") or [])[:5]:
    rows.append("  cell %s [%s] +%d  %s%%->%s%%" % (g["cell"], g["bits"], g["delta"],
                round(g["share_before"]*100), round(g["share_now"]*100)))
io.open(r"E:\<USER>\文档\程序\ls-temp\trend2.txt", "w", encoding="utf-8").write("\n".join(rows))
