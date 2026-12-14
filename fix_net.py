import io
from pathlib import Path
p = Path("scripts/lesson_extract.py")
s = io.open(p, encoding="utf-8").read()
OLD = '''    ("network", ("err_connection", "connection refused", "connection reset",
                 "timed out", "timeout", "econnrefused", "econnreset",
                 "unreachable", "\u9632\u706b\u5899", "\u5c40\u57df\u7f51", "\u7aef\u53e3")),'''
NEW = '''    ("network", ("err_connection", "connection refused", "connection reset",
                 "timed out", "timeout", "econnrefused", "econnreset",
                 "unreachable", "127.0.0.1", "localhost", "192.168.",
                 "\u9632\u706b\u5899", "\u5c40\u57df\u7f51", "\u7aef\u53e3", "\u8fde\u4e0d\u4e0a", "\u8bbf\u95ee\u4e0d\u4e86")),'''
assert OLD in s, "network 规则未匹配"
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("network keys extended")
