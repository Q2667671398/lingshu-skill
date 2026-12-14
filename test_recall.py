import io, subprocess, sys

queries = [
    "手机连不上面板",
    "手机能不能用电脑的端口进面板",
    "灵枢面板 局域网 端口 排查",
]
rows = []
for q in queries:
    r = subprocess.run([sys.executable, "scripts/brain.py", "recall", q, "--k", "3"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    hit = ("8765" in out) or ("局域网" in out)
    rows.append("recall(%s) -> rc=%s hit=%s" % (q, r.returncode, "YES" if hit else "NO"))
    r2 = subprocess.run([sys.executable, "scripts/brain.py", "prior", q],
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
    out2 = (r2.stdout or "").strip()
    hit2 = ("8765" in out2) or ("局域网" in out2)
    rows.append("prior (%s) -> rc=%s hit=%s" % (q, r2.returncode, "YES" if hit2 else "NO"))
io.open(r"E:\<USER>\文档\程序\ls-temp\recall_test.txt", "w", encoding="utf-8").write("\n".join(rows))
