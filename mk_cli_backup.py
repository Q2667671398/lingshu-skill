import io
from pathlib import Path

HEADER = '''# -*- coding: utf-8 -*-
"""灵枢 CLI · 备份/恢复子命令实现（v6.40.0 从 cli.py 拆出，LS3-190 续步）。

搬移来源：cli.py 的 10 个函数（_default_backup_dir / vault 加解密 / zip 校验 /
备份演练 / cmd_backup / cmd_restore）。函数体**一字未改**——只搬位置。
cli.py 末尾 `from cli_backup import *` 回灌，_main 的分发调用面完全不变。

为什么先搬这一组：备份/恢复是**内聚最完整**的一块（只用 vault 加解密 + zip +
文件系统），不碰记忆库的读写路径，也不在 _main 的巨型分支链里。风险最低。

依赖约定（与 cli_memory.py 一致）：
  · 主体依赖走 `from core import *`（含 HOME/atomic_json/now_ts 等）；
  · cli.py 自己的模块级常量/辅助通过 `_cli(name)` 延迟取——禁止导入期 import cli（会成环）。
"""
from __future__ import annotations

import argparse
import hashlib
import io as _io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from core import *  # noqa: F401,F403


def _cli(name):
    """从 cli 模块取它自己的模块级常量/辅助（调用期解析，避免导入成环）。"""
    import sys as _s
    return getattr(_s.modules["cli"], name)


'''

block = io.open(r"E:\<USER>\文档\程序\ls-temp\backup_block.py", encoding="utf-8").read()
# 函数顶格，无需缩进调整
out = HEADER + block.rstrip() + "\n"
io.open("scripts/cli_backup.py", "w", encoding="utf-8", newline="").write(out)
print("cli_backup.py 已生成，行数:", len(out.splitlines()))
