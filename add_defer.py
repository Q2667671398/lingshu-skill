import io, re
p = "scripts/cli_backup.py"
s = io.open(p, encoding="utf-8").read()
if "_cli_const" in s:
    print("已有"); raise SystemExit(0)

# 在 _cli 之后加一个常量/函数延迟绑定块
anchor = '''def _cli(name):
    """从 cli 模块取它自己的模块级常量/辅助（调用期解析，避免导入成环）。"""
    import sys as _s
    return getattr(_s.modules["cli"], name)
'''
add = anchor + '''

# v6.40.0：本文件搬出来的函数仍依赖 cli.py 的模块级常量/辅助。
# 用模块级 __getattr__ 做延迟解析（PEP 562），这样代码里能继续写 _EXCLUDE_DIR_PARTS，
# 而不必把每处引用都改成 _cli("...").
_DEFERRED = ("_EXCLUDE_DIR_PARTS", "_VAULT_KDF_ROUNDS", "_VAULT_MAGIC",
             "_is_sensitive_file", "_sanitize_config_json")


def __getattr__(name):
    """模块级延迟属性：搬出来的函数照旧按原名引用 cli 的常量/辅助。"""
    if name in _DEFERRED:
        return _cli(name)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
'''
assert anchor in s
s = s.replace(anchor, add, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("延迟绑定已加")
