import io, sys
sys.path.insert(0, "scripts")
import core
before = len(core.read_logs(9999))
n = core.clear_logs()
after = len(core.read_logs(9999))
io.open(r"E:\<USER>\文档\程序\ls-temp\real_clear.txt","w",encoding="utf-8").write(
    "清前 %d 条 / 清掉 %d 条 / 清后 %d 条" % (before, n, after))
