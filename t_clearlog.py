import io, json, os, sys, tempfile
from pathlib import Path
home = Path(tempfile.mkdtemp(prefix="ls-logtest-")) / "home"
home.mkdir(parents=True, exist_ok=True)
os.environ["BRAIN_MEMORY_HOME"] = str(home)
sys.path.insert(0, "scripts")
import core

# 造数据：主文件 2 条 + 轮转文件 3 条（其中 2 条是那条 warn）
(home / "lingshu.log").write_text(
    json.dumps({"ts": 1, "kind": "a", "level": "info", "msg": "main1"}) + "\n" +
    json.dumps({"ts": 2, "kind": "a", "level": "info", "msg": "main2"}) + "\n", encoding="utf-8")
(home / "lingshu.log.1").write_text(
    json.dumps({"ts": 3, "kind": "persona", "level": "warn", "msg": "死保险拦截空态写盘 X"}) + "\n" +
    json.dumps({"ts": 4, "kind": "persona", "level": "warn", "msg": "死保险拦截空态写盘 Y"}) + "\n" +
    json.dumps({"ts": 5, "kind": "b", "level": "info", "msg": "old3"}) + "\n", encoding="utf-8")

before = len(core.read_logs(500))
n = core.clear_logs()                       # 全清
after = len(core.read_logs(500))
main_sz = (home / "lingshu.log").stat().st_size
rot_sz = (home / "lingshu.log.1").stat().st_size
io.open(r"E:\<USER>\文档\程序\ls-temp\clearlog.txt","w",encoding="utf-8").write(
    "清前 %d 条 / 清掉 %d 条 / 清后 %d 条\n主文件 %dB  轮转 .1 %dB" % (before, n, after, main_sz, rot_sz))
