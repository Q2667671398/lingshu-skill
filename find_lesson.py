import io
lines = io.open("scripts/cli.py", encoding="utf-8").read().splitlines()
start = None
for i, ln in enumerate(lines):
    if "add_lesson(" in ln and "def " not in ln:
        start = i
        break
if start is not None:
    block = lines[max(0, start-30):start+35]
    io.open(r"E:\<USER>\文档\程序\ls-temp\lesson_cmd.txt", "w", encoding="utf-8").write(
        "\n".join("%4d| %s" % (max(0,start-30)+n+1, l) for n, l in enumerate(block)))
    print("found at line", start+1)
else:
    print("not found")
