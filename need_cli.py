import io, re, ast

backup_path = "scripts/cli_backup.py"
src = io.open(backup_path, encoding="utf-8").read()
tree = ast.parse(src)

# 本文件定义的名字
own = set()
for node in tree.body:
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        own.add(node.name)
    elif isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name): own.add(t.id)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        for a in node.names:
            own.add(a.asname or a.name.split(".")[0])

# 收集所有 Name 引用（简化：regex）
used = set(re.findall(r"(?<![.\w])([A-Za-z_]\w*)", src))
import builtins
py_builtin = set(dir(builtins))

# core 提供
core_src = io.open("scripts/core.py", encoding="utf-8").read()
core_tree = ast.parse(core_src)
core_names = set()
for node in core_tree.body:
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)): core_names.add(node.name)
    elif isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name): core_names.add(t.id)

# cli 定义
cli_src = io.open("scripts/cli.py", encoding="utf-8").read()
cli_tree = ast.parse(cli_src)
cli_names = set()
for node in cli_tree.body:
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)): cli_names.add(node.name)
    elif isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name): cli_names.add(t.id)

suspect = sorted((used - own - py_builtin - core_names) & cli_names)
out = ["cli_backup 用到、且定义在 cli.py 的名字 %d 个:" % len(suspect)]
for n in suspect: out.append("  " + n)
io.open(r"E:\<USER>\文档\程序\ls-temp\need_from_cli.txt", "w", encoding="utf-8").write("\n".join(out))
