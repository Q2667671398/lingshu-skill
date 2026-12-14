import io
from pathlib import Path
p = Path("scripts/lesson_extract.py")
lines = io.open(p, encoding="utf-8").read().splitlines(keepends=True)
hit = None
for i, ln in enumerate(lines):
    if ln.strip().startswith('("network"'):
        hit = i
        break
if hit is None:
    print("not found")
else:
    # 替换整条 network 规则
    lines[hit] = (
        '    ("network", ("err_connection", "connection refused", "connection reset",\n'
        '                 "timed out", "timeout", "econnrefused", "econnreset",\n'
        '                 "unreachable", "127.0.0.1", "localhost", "192.168.",\n'
        '                 "\u9632\u706b\u5899", "\u5c40\u57df\u7f51", "\u7aef\u53e3",\n'
        '                 "\u8fde\u4e0d\u4e0a", "\u8bbf\u95ee\u4e0d\u4e86")),\n'
    )
    io.open(p, "w", encoding="utf-8", newline="").write("".join(lines))
    print("network rule replaced at line", hit + 1)
