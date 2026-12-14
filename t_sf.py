import io, sys
sys.path.insert(0, "scripts")
import shape_audit
rep = shape_audit.audit()
txt = shape_audit.render(rep)
io.open(r"E:\<USER>\文档\程序\ls-temp\shape_final.txt", "w", encoding="utf-8").write(txt)
