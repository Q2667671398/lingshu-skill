import io
p = "scripts/cli_backup.py"
s = io.open(p, encoding="utf-8").read()
out = []
for fn in ("_vault_encrypt", "_vault_decrypt"):
    marker = "def %s(" % fn
    i = s.find(marker)
    if i < 0:
        out.append("未找到 " + fn); continue
    # 找函数签名结束 + docstring 之后
    j = s.find('"""', i)
    if j < 0:
        out.append(fn + " 无 docstring"); continue
    k = s.find('"""', j + 3)
    if k < 0:
        out.append(fn + " docstring 未闭合"); continue
    nl = s.find("\n", k)
    ins = nl + 1
    if '_VAULT_MAGIC = _cli("_VAULT_MAGIC")' in s[i:ins]:
        out.append(fn + " 已绑定"); continue
    s = s[:ins] + '    _VAULT_MAGIC = _cli("_VAULT_MAGIC")\n' + s[ins:]
    out.append(fn + " 已补 _VAULT_MAGIC 绑定")
io.open(p, "w", encoding="utf-8", newline="").write(s)
io.open(r"E:\<USER>\文档\程序\ls-temp\bind2.txt","w",encoding="utf-8").write("\n".join(out))
