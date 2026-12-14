import io, subprocess
from pathlib import Path
GIT = Path(".git")
out = []
if not (GIT / "HEAD").exists():
    (GIT / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    out.append("重建 HEAD")
if not (GIT / "config").exists():
    (GIT / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tfilemode = false\n\tbare = false\n"
        "\tlogallrefupdates = true\n\tsymlinks = false\n\tignorecase = true\n"
        "[remote \"gitee\"]\n"
        "\turl = https://htmcwy_0:346093dc9dc7ce2b129d09eef7fa2618@gitee.com/htmcwy_0/lingshu-skill.git\n"
        "\tfetch = +refs/heads/*:refs/remotes/gitee/*\n"
        "[branch \"main\"]\n\tremote = gitee\n\tmerge = refs/heads/main\n"
        "[user]\n\tname = \u6e85\u7b1b\n\temail = 2667671398@qq.com\n", encoding="utf-8")
    out.append("重建 config（含 remote+user）")
r = subprocess.run(["git", "reset", "-q"], capture_output=True, text=True, encoding="utf-8", errors="replace")
out.append("git reset rc=%s" % r.returncode)
r2 = subprocess.run(["git", "ls-files"], capture_output=True, text=True, encoding="utf-8", errors="replace")
n = len((r2.stdout or "").strip().splitlines())
out.append("git ls-files 文件数=%d" % n)
io.open(r"E:\丁厚同\文档\程序\ls-temp\gitfix3.txt", "w", encoding="utf-8").write("\n".join(out))
