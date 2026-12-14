import io, shutil, subprocess, sys, tempfile
from pathlib import Path
# 只测"缺 HEAD 时能否重建"，不动真仓库：造一个最小假仓库
tmp = Path(tempfile.mkdtemp(prefix="ls-gitdoc-"))
repo = tmp / "repo"
(repo / ".git" / "objects").mkdir(parents=True)
(repo / ".git" / "refs" / "heads").mkdir(parents=True)
(repo / ".git" / "refs" / "heads" / "main").write_text("a"*40 + "\n", encoding="utf-8")
(repo / "a.txt").write_text("hi", encoding="utf-8")
# 复制 git_doctor 到假仓库的 scripts/
(repo / "scripts").mkdir()
shutil.copy2("scripts/git_doctor.py", repo / "scripts" / "git_doctor.py")
out = []
# 场景：缺 HEAD/config（index 也缺，但假仓库没有提交对象，reset 会失败——只验证前两个）
r = subprocess.run([sys.executable, str(repo / "scripts" / "git_doctor.py"), "--check"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
out.append("--check: rc=%s %s" % (r.returncode, (r.stdout or "").strip()[:80]))
out.append("HEAD 存在: %s" % (repo / ".git" / "HEAD").exists())
r2 = subprocess.run([sys.executable, str(repo / "scripts" / "git_doctor.py")],
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
out.append("修复: rc=%s" % r2.returncode)
out.append("输出: " + (r2.stdout or "").strip()[:300].replace("\n", " | "))
out.append("HEAD 内容: %s" % ((repo / ".git" / "HEAD").read_text(encoding="utf-8").strip()
                               if (repo / ".git" / "HEAD").exists() else "缺失"))
out.append("config 存在: %s" % (repo / ".git" / "config").exists())
io.open(r"E:\<USER>\文档\程序\ls-temp\gitdoc_test.txt","w",encoding="utf-8").write("\n".join(out))
