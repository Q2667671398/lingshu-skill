import io
lines = io.open("scripts/lesson_extract.py", encoding="utf-8").read().splitlines()
for i in range(44, 62):
    if i < len(lines):
        print("%3d| %s" % (i+1, lines[i]))
