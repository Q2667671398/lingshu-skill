import io
p = "scripts/mem_bench.py"
s = io.open(p, encoding="utf-8").read()
OLD = '''    r.add_argument("--compare", default=None, help="与基线对比，跌幅 >5pp 返回 1")'''
NEW = '''    r.add_argument("--compare", default=None, help="与基线对比，跌幅 >5pp 返回 1")
    r.add_argument("--require-real-home", action="store_true",
                   help="发现 BRAIN_MEMORY_HOME 被设过就拒绝运行（防止在隔离库上跑出假跌幅）")'''
assert OLD in s
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("参数已加")
