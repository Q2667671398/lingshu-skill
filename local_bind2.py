import io, re
p = "scripts/cli_backup.py"
s = io.open(p, encoding="utf-8").read()

# 1) 先把错位插入的 5 行移除
bad = '''    _EXCLUDE_DIR_PARTS = _cli("_EXCLUDE_DIR_PARTS")
    _VAULT_KDF_ROUNDS = _cli("_VAULT_KDF_ROUNDS")
    _VAULT_MAGIC = _cli("_VAULT_MAGIC")
    _is_sensitive_file = _cli("_is_sensitive_file")
    _sanitize_config_json = _cli("_sanitize_config_json")
'''
s = s.replace(bad, "", 1)
# 其余三个函数的错位绑定也要清
for n in ("_VAULT_KDF_ROUNDS", "_VAULT_MAGIC", "_is_sensitive_file"):
    s = s.replace('    %s = _cli("%s")\n' % (n, n), "")

# 2) 用可靠的定位插到 docstring 结束之后
def insert_after_docstring(src, fn_name, binds):
    m = re.search(r"^def %s\(" % re.escape(fn_name), src, re.M)
    if not m:
        return src, False
    # 从 def 起，跳过参数续行到冒号结尾
    i = m.start()
    depth = 0
    while i < len(src):
        c = src[i]
        if c == "(": depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    # i 指向参数右括号，找行尾
    nl = src.find("\n", i)
    if nl < 0: return src, False
    # 下一行应是 docstring 起始（可能缩进）
    j = nl + 1
    dm = re.match(r'(\s+)("""|\'\'\')', src[j:])
    if dm:
        quote = dm.group(2)
        end = src.find(quote, j + len(dm.group(1)) + 3)
        if end < 0: return src, False
        endnl = src.find("\n", end)
        ins = endnl + 1
    else:
        ins = j
    block = "".join('    %s = _cli("%s")\n' % (n, n) for n in binds)
    return src[:ins] + block + src[ins:], True

for fn, binds in (
    ("cmd_backup", ["_EXCLUDE_DIR_PARTS", "_VAULT_KDF_ROUNDS", "_VAULT_MAGIC",
                    "_is_sensitive_file", "_sanitize_config_json"]),
    ("cmd_restore", ["_VAULT_KDF_ROUNDS", "_VAULT_MAGIC", "_is_sensitive_file"]),
    ("_vault_keys", ["_VAULT_KDF_ROUNDS"]),
    ("_vault_crypt", ["_VAULT_MAGIC"]),
):
    s, ok = insert_after_docstring(s, fn, binds)
    print(("绑定 " if ok else "未找到 ") + fn)

io.open(p, "w", encoding="utf-8", newline="").write(s)
