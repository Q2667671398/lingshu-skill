import io
p = "scripts/cli_backup.py"
s = io.open(p, encoding="utf-8").read()
if "__all__" in s:
    print("已有 __all__"); raise SystemExit(0)
anchor = "from core import *  # noqa: F401,F403\n"
add = anchor + '''
# star-import 不会带下划线名字，必须显式列进 __all__（本项目踩过的坑）
__all__ = [
    "_default_backup_dir", "_vault_keys", "_vault_crypt", "_vault_encrypt",
    "_vault_decrypt", "_open_backup_zip", "_latest_valid_backup", "_backup_drill",
    "cmd_backup", "cmd_restore",
]

'''
assert anchor in s
s = s.replace(anchor, add, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("__all__ 已补")
