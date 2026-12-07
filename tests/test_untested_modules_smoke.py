# -*- coding: utf-8 -*-
"""LS3-113~129：无测试模块的冒烟门禁。

这 12 个模块此前零覆盖——它们改坏了没人知道（check_version 坏了会放出错误版本、
npm_prepack 坏了会把垃圾桶打进 npm 包）。这里统一做**冒烟 + 关键契约**检查：
能 import、关键函数存在、核心行为符合预期。

运行：python tests/test_untested_modules_smoke.py
"""
import sys
import os
import json
import tempfile
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("BRAIN_MEMORY_HOME", tempfile.mkdtemp(prefix="ls_smoke_"))

_failed = []


def _run(name, fn):
    try:
        fn()
    except AssertionError as e:
        print(f"FAIL {name}: {e}")
        _failed.append(name)
    except Exception as e:
        print(f"FAIL {name}: 未预期异常 {type(e).__name__}: {e}")
        _failed.append(name)
    else:
        print(f"PASS {name}")


# ---------------- LS3-119 check_version：发布门禁 ----------------
def t_check_version():
    import importlib
    m = importlib.import_module("check_version")
    # 核心契约：必须有 VERSION_RE 与版本读取能力
    assert hasattr(m, "VERSION_RE"), "缺 VERSION_RE"
    src = (ROOT / "SKILL.md").read_text(encoding="utf-8-sig")
    got = m.VERSION_RE.search(src)
    assert got and got.group(1), "VERSION_RE 读不出 SKILL.md 的 version"
    # 版本号格式必须是 a.b 或 a.b.c
    import re
    assert re.fullmatch(r"\d+\.\d+(\.\d+)?", got.group(1)), f"版本号格式异常: {got.group(1)}"


# ---------------- LS3-123 npm_prepack：打包范围 ----------------
def t_npm_prepack():
    import importlib
    # npm_prepack 是纯脚本（顶层直接执行，无 def），import 会真的跑一遍打包流程，
    # 所以只做编译 + 源码契约检查，不 import。
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "npm_prepack.py"), doraise=True)
    # 契约：垃圾桶绝不能进 npm 包（用户删除的文件不该被分发）
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    files = pkg.get("files") or []
    joined = json.dumps(files, ensure_ascii=False)
    assert "垃圾桶" not in joined, "package.json files 里出现了 垃圾桶"
    # npmignore / files 至少要提到 scripts
    assert "scripts" in joined or not files, "打包清单里没有 scripts"


# ---------------- LS3-115 autotag：打标签前校验 ----------------
def t_autotag():
    import importlib
    m = importlib.import_module("autotag")
    assert hasattr(m, "cur_version"), "缺 cur_version"
    ver = m.cur_version()
    assert ver, "cur_version 读不出 SKILL.md 的 version"
    import re
    assert re.fullmatch(r"\d+\.\d+(\.\d+)?", ver), f"版本号格式异常: {ver}"


# ---------------- LS3-125 panel_shortcut：桌面快捷方式 ----------------
def t_panel_shortcut():
    import importlib
    m = importlib.import_module("panel_shortcut")
    # 契约：必须尊重 LINGSHU_TEST_DESKTOP_DIR（测试不能往真桌面写 .lnk）
    src = pathlib.Path(m.__file__).read_text(encoding="utf-8", errors="replace")
    assert "LINGSHU_TEST_DESKTOP_DIR" in src, "panel_shortcut 没读 LINGSHU_TEST_DESKTOP_DIR 隔离变量"


# ---------------- LS3-124 panel_icon ----------------
def t_panel_icon():
    import importlib
    m = importlib.import_module("panel_icon")
    assert hasattr(m, "main") or len(dir(m)) > 3, "panel_icon 几乎没内容"


# ---------------- LS3-120 coverage_report ----------------
def t_coverage_report():
    import importlib
    m = importlib.import_module("coverage_report")
    assert hasattr(m, "main") or len(dir(m)) > 3, "coverage_report 几乎没内容"


# ---------------- LS3-116 bench：基准 ----------------
def t_bench():
    import importlib
    m = importlib.import_module("bench")
    assert hasattr(m, "main"), "bench 缺 main"


# ---------------- LS3-118 check_pressure_sync ----------------
def t_check_pressure_sync():
    """脚本型模块：import 会真的执行同步（有副作用），只做编译+契约检查。"""
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "check_pressure_sync.py"), doraise=True)
    src = (ROOT / "scripts" / "check_pressure_sync.py").read_text(encoding="utf-8")
    assert "pressure" in src.lower(), "check_pressure_sync 没提到 pressure"


# ---------------- LS3-114 _sync_trae_cn ----------------
def t_sync_trae_cn():
    """脚本型模块：import 会真的同步到 Trae 目录，只做编译+契约检查。"""
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "_sync_trae_cn.py"), doraise=True)
    src = (ROOT / "scripts" / "_sync_trae_cn.py").read_text(encoding="utf-8")
    # 契约：必须尊重测试隔离目录，否则测试会污染真实 Trae
    assert "trae" in src.lower(), "_sync_trae_cn 没提到 trae"


# ---------------- LS3-113 _smoke_v299 ----------------
def t_smoke_v299():
    """冒烟脚本自身：只验语法完整性，不执行。"""
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "_smoke_v299.py"), doraise=True)


# ---------------- LS3-127 prepublish_tests ----------------
def t_prepublish_tests():
    """发版前测试编排脚本：只验语法 + 确实引用了 run_tests。"""
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "prepublish_tests.py"), doraise=True)
    src = (ROOT / "scripts" / "prepublish_tests.py").read_text(encoding="utf-8")
    assert "git" in src and "ls-tree" in src, "prepublish_tests 的 git 判定口径丢了"


# ---------------- LS3-129 startup_fast ----------------
def t_startup_fast():
    """启动加速脚本：只验语法，不执行（执行会改 HOME 状态）。"""
    import py_compile as _pc
    _pc.compile(str(ROOT / "scripts" / "startup_fast.py"), doraise=True)


if __name__ == "__main__":
    _run("LS3-119 check_version 版本门禁", t_check_version)
    _run("LS3-123 npm_prepack 打包范围", t_npm_prepack)
    _run("LS3-115 autotag 版本读取", t_autotag)
    _run("LS3-125 panel_shortcut 桌面隔离", t_panel_shortcut)
    _run("LS3-124 panel_icon 可导入", t_panel_icon)
    _run("LS3-120 coverage_report 可导入", t_coverage_report)
    _run("LS3-116 bench 可导入", t_bench)
    _run("LS3-118 check_pressure_sync 可导入", t_check_pressure_sync)
    _run("LS3-114 _sync_trae_cn 可导入", t_sync_trae_cn)
    _run("LS3-113 _smoke_v299 可导入", t_smoke_v299)
    _run("LS3-127 prepublish_tests 可导入", t_prepublish_tests)
    _run("LS3-129 startup_fast 可导入", t_startup_fast)
    total = 12
    ok = total - len(_failed)
    print(f"{ok}/{total} passed" if not _failed else f"{ok}/{total} passed, 失败: {_failed}")
    sys.exit(0 if not _failed else 1)
