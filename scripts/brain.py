#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 类脑记忆引擎入口。

v2.22 起实现按领域拆到同目录的 core/memory/emotion/persona/dream/cli：
本文件只做命名空间合并与 re-export，保证 `python scripts/brain.py <子命令>`
以及外部 `import brain` 的全部旧名字照旧可用。
"""

from __future__ import annotations

import sys

import core
import memory
import emotion
import persona
import dream
import cli

_MODULES = (core, memory, emotion, persona, dream, cli)

# 拆分出去的 mem_* 子模块用 `from core import *` 拿 READONLY/HOME——那是
# **import 时的副本**，core 后来改（--ro、schema 降级、--home）它们看不到。
# 后果实测过：`--ro lessons add` 退出码 0 且真把记录写进 lessons.jsonl，
# 而主链路 remember 被正确拒绝——只读闸在教训库上形同不存在。
# 登记进 _SYNC_TARGETS，让 _sync_state() 把状态同步过去（注意只登记进同步表，
# 不进 _MODULES：它们的命名空间不该参与双向合并）。
_EXTRA_SYNC = []
for _name in ("mem_lesson", "mem_score", "mem_topic", "mem_dialogue",
              # v6.41.25（LS3-257）：mem_inject / mem_recall 也 `from core import *`，
              # 却一直不在同步表里。当前侥幸没出错——两处使用点都在函数内用
              # `_g("HOME")` 重取（AST 核过 4 处全在重取作用域内）；
              # 但只要将来有人写一句模块级 `HOME / ...`，就会静默读写**旧目录**。
              # 与其等它坏，不如现在登记一行。
              "mem_inject", "mem_recall",
              # LS3-245：cli.py 末尾 star-import 的四个 cli_* 子模块同样
              # `from core import *` 拿了一份 HOME/READONLY 的快照，之前没进同步表——
              # 测试/宿主改 core.HOME 后（core._sync_state()）它们仍指向旧目录，
              # 实测 `cmd_backup` 在临时 HOME 里只备份到 1 个文件（cli_backup.HOME
              # 还是旧值）→ 备份演练失败、restore/ro 闸落空。
              "cli_backup", "cli_memory", "cli_persona", "cli_tools"):
    _m = sys.modules.get(_name)
    if _m is not None:
        _EXTRA_SYNC.append(_m)

# 拆分前所有函数共用同一个模块命名空间，靠名字互相调用。拆分后先把各模块命名空间
# 合并进本模块，再原样回灌给每个子模块——跨模块调用仍按名字解析（过渡桥，
# 以后可以逐步改成显式 import，但不影响命令行兼容）。
for _m in _MODULES:
    globals().update({k: v for k, v in _m.__dict__.items() if not k.startswith("__")})

for _m in _MODULES:
    _m.__dict__.update({k: v for k, v in globals().items() if not k.startswith("__")})

# --home / --ro 会改 core 里的 HOME/READONLY；登记同步目标后，派生路径与只读状态
# 都会在切换时同步到所有子模块（原先单文件时天然共享，拆分后不会）。
# brain 模块自身也要登记：panels 等扩展模块 import 的是 brain.HOME，
# 漏掉自己会让 --home 切换后 brain.HOME 仍是旧目录（core 已换、brain 没换）。
core._SYNC_TARGETS = [sys.modules[__name__], *list(_MODULES)]
# mem_* 拆分模块只同步状态名（HOME/READONLY/派生路径），不整份覆盖命名空间
core._SYNC_STATE_ONLY = list(_EXTRA_SYNC)
core._sync_state()
core._recompute_paths()


def _git_selfheal() -> None:
    """v6.41.8：启动时静默自愈 .git 三件套（HEAD/config/index 反复丢）。

    实测这个仓库一天能丢 10 次——表现是 `git ls-files` 返回空、
    `make_manifest` 的发布清单从 143 个文件变成 199 个（把临时文件全收进去），
    最惨的一次还丢了 6.41.4 的 release commit。
    自愈只用人能在本地推导的信息重建（objects/|refs/|从不丢），
    失败也静默——**不能因为 git 坏了让所有命令都跑不了**。
    """
    try:
        import git_doctor
        if git_doctor.missing():
            git_doctor.repair()
    except Exception:
        pass


def main(argv=None) -> int:
    _git_selfheal()
    return cli.main(argv)


if __name__ == "__main__":
    sys.exit(main())
