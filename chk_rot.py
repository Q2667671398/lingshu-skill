import io, sys
sys.path.insert(0, "scripts")
import core
rs = core._rotated_logs()
io.open(r"E:\<USER>\文档\程序\ls-temp\rot.txt","w",encoding="utf-8").write(
    "轮转文件: %s" % [p.name for p in rs])
