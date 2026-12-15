import io
p = "scripts/cli.py"
s = io.open(p, encoding="utf-8").read()
OLD = '''    p_rec.add_argument("--project", default="",
                       help="项目上下文（第四轮#3）：同项目记忆加分排前（不硬过滤）")'''
NEW = '''    p_rec.add_argument("--project", default="",
                       help="项目上下文（第四轮#3）：同项目记忆加分排前（不硬过滤）")
    p_rec.add_argument("--history", action="store_true",
                       help="翻旧账：连**已失效**（valid_to 已过）的记忆一起找。"
                            "默认只返回当前还算数的事实——问「他上个月叫什么」时用这个")'''
assert OLD in s, "未找到锚点"
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("CLI --history 已加")
