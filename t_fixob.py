import io, sys
sys.path.insert(0, "scripts")
import brain, panel_server
d = panel_server.overview(light=True)
ob = d.get("onboarding") or {}
out = ["light.onboarding 存在 = %r" % ("onboarding" in d),
       "completed = %r" % ob.get("completed"),
       "name = %r" % ob.get("name"),
       "stage = %r" % ob.get("stage")]
io.open(r"E:\<USER>\文档\程序\ls-temp\fix_ob.txt","w",encoding="utf-8").write("\n".join(out))
