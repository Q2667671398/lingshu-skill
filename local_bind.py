import io, re
p = "scripts/cli_backup.py"
s = io.open(p, encoding="utf-8").read()

# 去掉刚才那个无效的模块级 __getattr__（对内不生效，留着误导）
i = s.find("_DEFERRED = (")
j = s.find("def add(", i)
if i > 0:
    # 找到 __getattr__ 之后的下一个空行块结尾
    k = s.find("\n\n\n", i)
    if k > 0:
        s = s[:i] + s[k+3:]
        print("已移除无效的模块级 __getattr__")

# 在用到这些常量的函数开头做局部绑定
def add_local_binding(s, fn_name, names):
    idx = s.find("def %s(" % fn_name)
    if idx < 0:
        return s, False
    # 找到函数体第一行（docstring 之后）
    body = s.find("\n", idx)
    # 跳过 docstring
    rest = s[body:]
    m = re.match(r'\n(\s+)(\"\"\".*?\"\"\"|\'\'\'.*?\'\'\')\n', rest, re.S)
    ins = body + (m.end() if m else 1)
    indent = "    "
    line = "\n" + "".join(f"{indent}{n} = _cli(\"{n}\")\n" for n in names)
    return s[:ins] + line + s[ins:], True

for fn, names in (
    ("cmd_backup", ["_EXCLUDE_DIR_PARTS", "_VAULT_KDF_ROUNDS", "_VAULT_MAGIC",
                    "_is_sensitive_file", "_sanitize_config_json"]),
    ("cmd_restore", ["_VAULT_KDF_ROUNDS", "_VAULT_MAGIC", "_is_sensitive_file"]),
    ("_vault_keys", ["_VAULT_KDF_ROUNDS"]),
    ("_vault_crypt", ["_VAULT_MAGIC"]),
):
    s, ok = add_local_binding(s, fn, names)
    print(("已绑定 " if ok else "未找到 ") + fn)

io.open(p, "w", encoding="utf-8", newline="").write(s)
