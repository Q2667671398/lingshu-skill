# -*- coding: utf-8 -*-
"""LS3-209：把引擎模块暂存进 lingshu_core/_mods/ 并构建 sdist + wheel。

为什么需要暂存：引擎仍是扁平模块（`import memory` 风格），SDK 包装层在导入时把
_mods/ 插进 sys.path。构建时必须把 scripts/*.py 物理复制进去，wheel 才自包含。

用法：
    python build_core.py            # 暂存 + 构建
    python build_core.py --stage    # 只暂存，不构建
    python build_core.py --clean    # 清掉暂存目录
"""
import argparse
import pathlib
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent
SCRIPTS = REPO / "scripts"
MODS = REPO / "lingshu_core" / "_mods"

# 只复制引擎必需模块，跳过仅 CLI / 面板 / 仓库内部工具用的件
SKIP = {
    "panel_server.py",       # 面板服务，SDK 不需要
    "bench.py",              # 基准测试
    "sync_engine.py",        # 仓库内部工具
    "make_manifest.py",
    "make_checksums.py",
    "check_version.py",
    "build_core.py",
    "run_tests.py",
}


def clean():
    if MODS.exists():
        shutil.rmtree(MODS)
        print("[clean] 已删除 %s" % MODS)
    else:
        print("[clean] 暂存目录不存在，无需清理")


def stage():
    clean()
    MODS.mkdir(parents=True, exist_ok=True)
    copied, skipped = [], []
    for f in sorted(SCRIPTS.glob("*.py")):
        if f.name in SKIP or f.name.startswith("_"):
            skipped.append(f.name)
            continue
        shutil.copy2(f, MODS / f.name)
        copied.append(f.name)

    # growth_parts 是 growth.py 的拆分产物目录（若存在则一并带上）
    gp = SCRIPTS / "growth_parts"
    if gp.is_dir():
        shutil.copytree(gp, MODS / "growth_parts")
        copied.append("growth_parts/")

    print("[stage] 已复制 %d 个模块 -> %s" % (len(copied), MODS))
    if skipped:
        print("[stage] 跳过 %d 个：%s" % (len(skipped), "、".join(skipped)))

    # 立刻自检：brain.py 必须在，否则包装层注定跑不起来
    if not (MODS / "brain.py").is_file():
        print("[XX] _mods/brain.py 不存在，暂存失败")
        return 0
    return len(copied)


def build():
    print("[build] python -m build ...")
    r = subprocess.run([sys.executable, "-m", "build"], cwd=str(REPO))
    if r.returncode != 0:
        print("[build] 失败。可能缺 build 模块：pip install build")
        return r.returncode
    dist = REPO / "dist"
    if dist.is_dir():
        print("[build] 产物：")
        for f in sorted(dist.iterdir()):
            print("   %-46s %8.1f KB" % (f.name, f.stat().st_size / 1024))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", action="store_true", help="只暂存不构建")
    ap.add_argument("--clean", action="store_true", help="只清理暂存目录")
    a = ap.parse_args()

    if a.clean:
        clean()
        return 0
    n = stage()
    if n == 0:
        print("[XX] 没复制到模块，检查 scripts/ 是否存在")
        return 1
    if a.stage:
        return 0
    return build()


if __name__ == "__main__":
    sys.exit(main())
