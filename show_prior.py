import io
lines = io.open("scripts/memory.py", encoding="utf-8").read().splitlines()
for n in (4503, 4518, 4532):
    start = max(0, n-1)
    print("=== around line %d ===" % n)
    for i in range(max(0,start-3), min(len(lines), start+22)):
        print("%4d| %s" % (i+1, lines[i]))
    print()
