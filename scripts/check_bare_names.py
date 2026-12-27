# -*- coding: utf-8 -*-
"""check_bare_names.py — 扫描 Python 源码中的「裸名未导入 / 未定义名」隐患。

灵枢 LS3-248。背景：模块只 ``import core``，却在代码里裸调 ``now_ts()`` / ``log_event()``
等 core 顶层函数 → 运行时 NameError → 常被外层 ``except`` 吞掉 → 功能静默失效。

原理（AST，不用正则）：
  1. ``ast.parse`` 每个 .py 文件；
  2. 按作用域（模块 / 函数 / 类 / 推导式 / lambda）收集「绑定」：import、赋值、形参、
     for/with/except 目标、def/class、walrus、match 模式、global/nonlocal、del 等；
  3. 对每个 ``ast.Name(ctx=Load)`` 沿作用域链向上解析（类作用域对嵌套函数不可见，
     遵循 Python 规则；容器推导式首迭代器在外层作用域求值）；
  4. 解析不到且不是内置名 → 记一条隐患；
  5. 额外判定：所在节点是否处于 ``except`` 处理器体内、该 handler 是否吞异常
     （裸 except / except Exception / except BaseException）、名字是否属于 core
     的顶层导出（``scripts/core.py`` 与 ``lingshu_core``）；
  6. 严重性分级：
       🔴 high   在吞异常的 except 块内引用未定义名（会被静默吞掉）
       🟡 medium 在其他位置（会直接抛错，反而容易发现）
       🟢 low    疑似/需人工确认（模块含 ``from x import *``、动态 globals/exec、
                 函数内 ``global`` 引用、或名字恰为常见 core 导出但无法确定来源）

用法::

    python scripts/check_bare_names.py                 # 默认扫 scripts/（跳过镜像/临时）
    python scripts/check_bare_names.py scripts/ tests/
    python scripts/check_bare_names.py --json          # 机器可读输出
    python scripts/check_bare_names.py --json out.json --md report.md
    python scripts/check_bare_names.py --include-mirror --include-scratch
    python scripts/check_bare_names.py --min-level low

退出码：0 = 无 🔴；1 = 有 🔴（便于 CI 卡门禁）；2 = 用法/解析错误。
"""
from __future__ import annotations

import argparse
import ast
import builtins
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Set, Tuple

BUILTIN_NAMES: Set[str] = set(dir(builtins)) | {
    "__builtins__", "__file__", "__name__", "__doc__", "__spec__",
    "__loader__", "__package__", "__cached__", "__annotations__", "__debug__",
}

# 默认跳过的路径片段（相对路径包含即跳过）
SKIP_PARTS_DEFAULT = ("__pycache__", "/垃圾桶/", "/备份/", "/_scratch/", "/node_modules/",
                      "/.git/", "/dist/", "/build/", "/.screenshots/")
MIRROR_PART = "/astrbot_plugin_lingshu/engine/scripts/"
TRASH_PART = "/垃圾桶/"

LEVEL_HIGH, LEVEL_MEDIUM, LEVEL_LOW = "high", "medium", "low"
# 待办 #13：新增最低档 info——「仅由 brain.py 命名空间合并桥提供」的名字长期被标 🟢 low，
# 168 条低危噪音把真高危全淹了、报告没人看。这类经 brain.py 入口运行**确实可用**，
# 只有独立 import 本模块才 NameError；归到 info（不计入门禁、默认不输出），
# 🔴/🟡 门禁保持（历史真抓到过 bug）。
LEVEL_INFO = "info"
LEVEL_ICON = {LEVEL_HIGH: "🔴", LEVEL_MEDIUM: "🟡", LEVEL_LOW: "🟢", LEVEL_INFO: "⚪"}
LEVEL_LABEL = {LEVEL_HIGH: "高", LEVEL_MEDIUM: "中", LEVEL_LOW: "低", LEVEL_INFO: "提示"}

# 吞异常的 except 类型名（裸 except 的 type 为 None）
_CATCH_ALL_NAMES = {"Exception", "BaseException", "所有异常"}


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    file: str            # 相对仓库根（或原样）路径
    line: int            # 行号（1-based）
    col: int             # 列号（0-based）
    name: str            # 未定义名
    context: str         # 所在源码行（strip 后截断 160 字符）
    func: str            # 所属函数/类路径，如 "Foo.bar" 或 "<module>"
    in_except: bool      # 是否位于 except 处理器体内
    except_type: str     # except 类型文本，如 "Exception" / "裸 except" / ""
    swallowed: bool      # 是否位于「吞异常」的 except 块内
    level: str           # high / medium / low
    is_core_name: bool   # 名字是否为 core 顶层导出
    reason: str          # 判级理由
    used_as_call: bool   # 是否作为被调用对象（name(...)）
    in_try_swallow: bool = False   # 是否位于「会被吞异常」的 try 体内
    swallow_note: str = ""         # 吞异常来源描述（except 块内 / try 体内）
    suggestion: str = ""  # 修复建议


@dataclass
class FileResult:
    file: str
    findings: List[Finding] = field(default_factory=list)
    error: Optional[str] = None
    has_star_import: bool = False
    dynamic: bool = False
    skipped: bool = False


# ---------------------------------------------------------------------------
# core 顶层导出名
# ---------------------------------------------------------------------------

def _collect_top_names_from_module(path: str) -> Set[str]:
    """读取单个 .py 的顶层定义/导入名（静态）。"""
    names: Set[str] = set()
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
        tree = ast.parse(src, filename=path)
    except (OSError, SyntaxError):
        return names
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.Assign):
            for tg in node.targets:
                for x in ast.walk(tg):
                    if isinstance(x, ast.Name):
                        names.add(x.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            if isinstance(node.target, ast.Name):
                names.add(node.target.id)
        elif isinstance(node, ast.If):
            # if __name__ == "__main__": 里的 def 也视作 core 导出
            for sub in ast.walk(node):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(sub.name)
    return names


def load_core_names(extra_core_paths: Optional[List[str]] = None) -> Set[str]:
    """加载 core 顶层导出名：默认 ``scripts/core.py``（递归展开其星号导入）。

    注意：不要遍历 ``lingshu_core/**``——那只是 scripts 的打包副本，会把几乎
    所有名字都算进 core 导出，建议文案就失真了。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    names: Set[str] = set()
    for c in (os.path.join(here, "core.py"), os.path.join(root, "scripts", "core.py"),
              os.path.join(root, "core.py")):
        if os.path.isfile(c):
            top = _module_top_names(c)
            if top:
                names |= top
    for p in (extra_core_paths or []):
        if os.path.isfile(p):
            top = _module_top_names(p)
            if top:
                names |= top
    return names


# ---------------------------------------------------------------------------
# 「合并桥」识别：本仓库 brain.py 会把 _MODULES 里几个模块（core/memory/
# emotion/persona/dream/cli）的命名空间**互相** globals().update 合并（过渡桥），
# 所以经 `brain.py` 入口运行时，这几个模块里的裸名能由兄弟模块提供；但独立运行
# /直接 import 会 NameError。这里静态算出桥能提供的名字集合 + 参与合并的文件，
# 用于把这类发现判 🟢（而不是误报成硬缺陷）。
# ---------------------------------------------------------------------------

def load_bridge(scripts_dir: str) -> Tuple[Set[str], Set[str]]:
    """返回 (桥提供的名字集合, 参与命名空间合并的模块文件绝对路径集合)。"""
    bridge: Set[str] = set()
    merged_files: Set[str] = set()
    brain_py = os.path.join(scripts_dir, "brain.py")
    if not os.path.isfile(brain_py):
        return bridge, merged_files
    try:
        src = open(brain_py, encoding="utf-8", errors="replace").read()
        tree = ast.parse(src, filename=brain_py)
    except (OSError, SyntaxError):
        return bridge, merged_files

    known = {"core", "memory", "emotion", "persona", "dream", "cli"}
    mod_names: Set[str] = set()
    has_merge = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "update":
            has_merge = True
        if isinstance(node, (ast.Tuple, ast.List)) and node.elts:
            if all(isinstance(e, ast.Name) for e in node.elts):
                ids = {e.id for e in node.elts}
                if ids & known:
                    mod_names |= ids
    if not has_merge:
        return bridge, merged_files

    merged_files.add(os.path.abspath(brain_py))
    for m in sorted(mod_names):
        p = os.path.join(scripts_dir, m + ".py")
        if os.path.isfile(p):
            merged_files.add(os.path.abspath(p))
            top = _module_top_names(p)
            if top:
                bridge |= top
    bridge |= _collect_top_names_from_module(brain_py)
    return bridge, merged_files


# ---------------------------------------------------------------------------
# 作用域分析
# ---------------------------------------------------------------------------

class Scope:
    def __init__(self, kind: str, name: str, parent: Optional["Scope"]):
        self.kind = kind            # module / function / class / comprehension / lambda
        self.name = name
        self.parent = parent
        self.bound: Set[str] = set()
        self.globals: Set[str] = set()
        self.nonlocals: Set[str] = set()


class Resolver(ast.NodeVisitor):
    """单文件 AST 访问器：边收集绑定、边解析读取。"""

    def __init__(self, file: str, lines: List[str], core_names: Set[str],
                 star_names: Set[str], unresolved_star: bool, dynamic: bool = False,
                 bridge_names: Optional[Set[str]] = None,
                 globals_targets: Optional[Set[str]] = None,
                 standalone: bool = False,
                 future_annotations: bool = False):
        self.file = file
        self.lines = lines
        self.core_names = core_names
        self.star_names = star_names          # 星号导入提供的名字（算已定义）
        self.unresolved_star = unresolved_star  # 星号导入来源无法定位 → 判 🟢
        self.dynamic = dynamic
        self.bridge_names = bridge_names or set()   # brain.py 命名空间合并桥
        self.globals_targets = globals_targets or set()  # globals()["X"]=... 注入的名字
        self.standalone = standalone          # 本文件有 __main__ 入口（可独立运行）
        self.future_annotations = future_annotations  # 文件有 `from __future__ import annotations`
        self.nameerror_depth = 0              # 位于 try 体内且该 try 有 except NameError
        self.swallow_stack: List[Tuple[str, bool]] = []  # try 体：(handler 文本, 是否吞异常)
        self.findings: List[Finding] = []

        self.module = Scope("module", "<module>", None)
        self.scope: Scope = self.module
        self.scope_stack: List[Scope] = []   # 类名/函数名路径
        self.except_stack: List[Tuple[str, bool]] = []  # (type_text, swallowed)

    # -- 作用域辅助 ---------------------------------------------------------
    def _push(self, sc: Scope) -> None:
        self.scope_stack.append(self.scope)
        self.scope = sc

    def _pop(self) -> None:
        self.scope = self.scope_stack.pop()

    def _qual(self) -> str:
        parts = [s.name for s in self._scope_chain() if s.kind in ("function", "class") or (s.kind == "lambda" and s.name == "<lambda>")]
        return ".".join(parts) if parts else "<module>"

    def _scope_chain(self) -> List[Scope]:
        out = []
        s: Optional[Scope] = self.scope
        while s is not None:
            out.append(s)
            s = s.parent
        return out

    def _prebind(self, stmts: List[ast.AST], scope: Scope) -> Set[str]:
        """把一组语句里「本作用域」的绑定全部预收集进 scope.bound（顺序无关）。

        不进入嵌套 FunctionDef/ClassDef/Lambda/推导式的体（那是它们自己的作用域）；
        但 for/with/if/try/while/match 的复合结构要递归，因为其中的赋值属于本作用域。
        这能避免函数内「先用后赋值」的误报（Python 语义上局部变量覆盖全函数）。
        """
        out: Set[str] = set()
        stack: List[ast.AST] = list(stmts)
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.add(n.name)
                # 默认值/装饰器/注解在外层求值 → 递归其表达式（只收集 walrus 之类，忽略）
                for d in list(n.args.defaults) + [x for x in n.args.kw_defaults if x is not None]:
                    stack.append(d)
                for dec in n.decorator_list:
                    stack.append(dec)
                continue
            if isinstance(n, ast.ClassDef):
                out.add(n.name)
                for dec in n.decorator_list:
                    stack.append(dec)
                for b in n.bases:
                    stack.append(b)
                continue
            if isinstance(n, ast.Lambda):
                continue
            if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                continue
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    if a.name != "*":
                        out.add((a.asname or a.name).split(".")[0])
                continue
            if isinstance(n, ast.Assign):
                for tg in n.targets:
                    out |= self._names_in_target(tg)
                stack.append(n.value)
                continue
            if isinstance(n, (ast.AnnAssign, ast.AugAssign)):
                out |= self._names_in_target(n.target)
                if getattr(n, "value", None) is not None:
                    stack.append(n.value)
                continue
            if isinstance(n, (ast.For, ast.AsyncFor)):
                out |= self._names_in_target(n.target)
                stack.append(n.iter)
                stack.extend(n.body)
                stack.extend(n.orelse)
                continue
            if isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    if item.optional_vars is not None:
                        out |= self._names_in_target(item.optional_vars)
                    stack.append(item.context_expr)
                stack.extend(n.body)
                continue
            if isinstance(n, ast.ExceptHandler):
                if n.name:
                    out.add(n.name)
                if n.type is not None:
                    stack.append(n.type)
                stack.extend(n.body)
                continue
            if isinstance(n, ast.Global):
                scope.globals |= set(n.names)
                continue
            if isinstance(n, ast.Nonlocal):
                scope.nonlocals |= set(n.names)
                continue
            if isinstance(n, ast.match_case):
                out |= self._pattern_names(n.pattern)
                if n.guard:
                    stack.append(n.guard)
                stack.extend(n.body)
                continue
            if isinstance(n, ast.NamedExpr):
                out.add(n.target.id)
                stack.append(n.value)
                continue
            # 其他语句：把子语句/表达式压栈
            for _fld in ("body", "orelse", "finalbody", "handlers", "cases"):
                sub = getattr(n, _fld, None)
                if isinstance(sub, list):
                    stack.extend(sub)
            for child in ast.iter_child_nodes(n):
                if isinstance(child, ast.stmt):
                    stack.append(child)
        # 去掉 global/nonlocal 声明的名字（它们属于外层/模块）
        out -= scope.nonlocals
        for g in list(scope.globals):
            self.module.bound.add(g)
            out.discard(g)
        scope.bound |= out
        return out

    @staticmethod
    def _names_in_target(tg: ast.AST) -> Set[str]:
        out: Set[str] = set()
        for x in ast.walk(tg):
            if isinstance(x, ast.Name):
                out.add(x.id)
        return out

    @staticmethod
    def _pattern_names(pat: ast.AST) -> Set[str]:
        out: Set[str] = set()
        for x in ast.walk(pat):
            if isinstance(x, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
                nm = getattr(x, "name", None) or getattr(x, "rest", None)
                if nm:
                    out.add(nm)
        return out

    # -- 绑定收集：模块级一遍，其余随访问 -------------------------------------
    def _bind(self, names: Set[str]) -> None:
        for n in names:
            if n in self.scope.globals:
                self.module.bound.add(n)
            else:
                self.scope.bound.add(n)

    def _lines_ctx(self, lineno: int) -> str:
        try:
            raw = self.lines[lineno - 1].strip()
        except IndexError:
            return ""
        return raw[:160]

    # -- 解析一个读取 ---------------------------------------------------------
    def _resolve(self, name: str) -> Tuple[bool, str]:
        """返回 (是否可解析, 备注)。"""
        chain = self._scope_chain()
        i = 0
        while i < len(chain):
            cur = chain[i]
            if name in cur.bound:
                return True, "local"
            if cur.kind == "class":
                # 类作用域对嵌套函数不可见，但类体自身可见
                if i == 0 and name in cur.bound:
                    return True, "class"
                # 类体作者引用外层：继续
            if name in cur.globals:
                return True, "global"
            i += 1
        if name in self.module.bound:
            return True, "module"
        if name in BUILTIN_NAMES:
            return True, "builtin"
        # 星号导入（如 `from core import *`）提供的名字：算已定义
        if name in self.star_names:
            return True, "star"
        # globals()["X"] = ... 动态注入的名字
        if name in self.globals_targets:
            return True, "globals-injected"
        return False, ""

    def _in_dead_ifexp_branch(self, node: ast.Name) -> bool:
        """节点是否位于 `X if <常量> else Y` 的恒不执行分支里（运行时不会求值）。"""
        cur: ast.AST = node
        parent = getattr(cur, "_parent", None)
        while parent is not None:
            if isinstance(parent, ast.IfExp):
                test = parent.test
                const = None
                if isinstance(test, ast.Constant):
                    const = bool(test.value)
                if cur is parent.body and const is False:
                    return True
                if cur is parent.orelse and const is True:
                    return True
            cur = parent
            parent = getattr(cur, "_parent", None)
        return False

    @staticmethod
    def _is_name_presence_guard(test: ast.AST, name: str) -> bool:
        """判断 `test` 是否是 `"name" in dir() / globals() / locals() / vars()` 这类自检护栏。"""
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return False
        if not isinstance(test.ops[0], ast.In):
            return False
        left, right = test.left, test.comparators[0]
        if not (isinstance(left, ast.Constant) and left.value == name):
            return False
        if isinstance(right, ast.Call) and isinstance(right.func, ast.Name) and \
                right.func.id in ("dir", "globals", "locals", "vars"):
            return True
        if isinstance(right, ast.Call) and isinstance(right.func, ast.Name) and \
                right.func.id in ("list", "dict", "set") and right.args:
            inner = right.args[0]
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and \
                    inner.func.id in ("dir", "globals", "locals", "vars"):
                return True
        return False

    def _is_guarded(self, node: ast.Name) -> bool:
        """`X if "X" in dir() else ...` / `if "X" in globals(): X(...)` 这类护栏引用。"""
        cur: ast.AST = node
        parent = getattr(cur, "_parent", None)
        while parent is not None:
            if isinstance(parent, ast.IfExp):
                if cur is parent.body:
                    if self._is_name_presence_guard(parent.test, node.id):
                        return True
                    # 常量的相反分支已由 _in_dead_ifexp_branch 处理
                elif cur is parent.orelse:
                    if self._is_name_presence_guard(parent.test, node.id):
                        return True
            elif isinstance(parent, ast.If):
                in_body = any(c is cur for c in parent.body)
                in_else = any(c is cur for c in parent.orelse)
                if (in_body or in_else) and self._is_name_presence_guard(parent.test, node.id):
                    return True
            cur = parent
            parent = getattr(cur, "_parent", None)
        return False

    def _record(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return
        name = node.id
        ok, _ = self._resolve(name)
        if ok:
            return
        # `X if "X" in dir() else ...` 这类自检护栏：只有当 X 真的在命名空间里才会求值 → 不会 NameError
        if self._is_guarded(node):
            return
        # 名字未解析 → 记录隐患
        in_except = bool(self.except_stack)
        exc_type = ""
        swallowed = False
        if in_except:
            exc_type, swallowed = self.except_stack[-1]
        is_core = name in self.core_names
        used_as_call = isinstance(getattr(node, "_parent", None), ast.Call) and node._parent.func is node
        in_bridge = name in self.bridge_names
        in_try_swallow = bool(self.swallow_stack)
        try_etype = self.swallow_stack[-1][0] if in_try_swallow else ""
        dead_branch = self._in_dead_ifexp_branch(node)
        # 判级（自顶向下：先看是否「有来源」的疑似，再按是否被静默吞掉定高/中）
        if dead_branch:
            level, reason = LEVEL_LOW, "位于 `A if True/False else B` 的恒不执行分支，运行时不会求值（疑似无害）"
        elif self.nameerror_depth > 0:
            level, reason = LEVEL_LOW, "位于 try 体内且该 try 有 `except NameError`——属于有意容忍的可选引用（需确认是否真有意）"
        elif in_bridge and not (self.unresolved_star or self.dynamic):
            # 待办 #13：合并桥提供的名字降为 info（见 LEVEL_INFO 注释）。
            # 例外：本文件有 __main__ 入口时，独立运行必崩，仍算 low（该修）。
            level = LEVEL_LOW if self.standalone else LEVEL_INFO
            reason = (
                "仅由 brain.py 的命名空间合并桥（globals().update）提供；"
                "经 brain.py 入口运行可用，但独立运行/直接 import 本模块会 NameError")
            if self.standalone:
                reason += "；⚠ 本文件有 __main__ 入口，独立运行必崩"
        elif self.unresolved_star or self.dynamic:
            level, reason = LEVEL_LOW, (
                "本文件有无法定位来源的 `from x import *` 或动态 exec/exec_module 注入，"
                "名字可能由此提供，需人工确认")
        elif swallowed:
            level, reason = LEVEL_HIGH, f"在吞异常的 except({exc_type or '裸 except'}) 块内，运行时 NameError 被吞掉"
        elif in_try_swallow:
            level, reason = LEVEL_HIGH, (
                f"在 try 体内，而同层 handler 是 {try_etype or '裸 except'}——"
                "NameError 会被静默吞掉，后续逻辑按异常分支走，功能静默失效")
        else:
            level, reason = LEVEL_MEDIUM, "普通位置引用，运行时会直接 NameError（不在吞异常块内）"
            if in_except:
                reason = f"在 except({exc_type or '裸 except'}) 块内但 handler 类型较具体，NameError 会逃出（大概率被外层再吞）"
        # 若名字是 core 顶层导出 → 说明根因极可能是「只 import core 没导入名字」
        suggest = ""
        if is_core:
            suggest = "core 顶层导出名——检查是否只需 `from core import %s`（当前只 `import core`）" % name
        f = Finding(
            file=self.file, line=node.lineno, col=node.col_offset, name=name,
            context=self._lines_ctx(node.lineno), func=self._qual(),
            in_except=in_except, except_type=exc_type, swallowed=swallowed,
            level=level, is_core_name=is_core, reason=reason,
            used_as_call=used_as_call, suggestion=suggest,
            in_try_swallow=in_try_swallow and (not in_except),
            swallow_note=(try_etype if in_try_swallow and not in_except else ""),
        )
        self.findings.append(f)

    # -- visitor -------------------------------------------------------------
    def visit_Module(self, node: ast.Module) -> None:
        # 预收集模块级全部绑定（顺序无关，避免前向引用误报）
        self._prebind(node.body, self.module)
        self.generic_visit(node)

    def _visit_function(self, node) -> None:
        # 装饰器/默认值/注解按 Python 语义在外层作用域求值
        for dec in getattr(node, "decorator_list", []):
            self.visit(dec)
        args = node.args
        for d in list(args.defaults) + [x for x in args.kw_defaults if x is not None]:
            self.visit(d)
        if not self.future_annotations:
            for a in list(getattr(args, "posonlyargs", [])) + list(args.args) + list(args.kwonlyargs):
                if a.annotation:
                    self.visit(a.annotation)
            if getattr(args, "vararg", None) and args.vararg.annotation:
                self.visit(args.vararg.annotation)
            if getattr(args, "kwarg", None) and args.kwarg.annotation:
                self.visit(args.kwarg.annotation)
            if node.returns:
                self.visit(node.returns)
        # 新作用域
        sc = Scope("function", node.name, self.scope)
        for a in (list(getattr(args, "posonlyargs", [])) + list(args.args) +
                  list(args.kwonlyargs) + ([args.vararg] if args.vararg else []) +
                  ([args.kwarg] if args.kwarg else [])):
            sc.bound.add(a.arg)
        # 注意：装饰器/默认值/注解按 Python 语义在外层作用域求值，已在上面 visit；
        # 这里仅预绑定函数体（含嵌套作用域可见的局部名）
        self._push(sc)
        self._prebind(node.body, sc)
        for stmt in node.body:
            self.visit(stmt)
        self._pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        args = node.args
        sc = Scope("lambda", "<lambda>", self.scope)
        for a in (list(getattr(args, "posonlyargs", [])) + list(args.args) +
                  list(args.kwonlyargs) + ([args.vararg] if args.vararg else []) +
                  ([args.kwarg] if args.kwarg else [])):
            sc.bound.add(a.arg)
        for d in list(args.defaults) + [x for x in args.kw_defaults if x is not None]:
            self.visit(d)
        self._push(sc)
        self.visit(node.body)
        self._pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for b in node.bases:
            self.visit(b)
        for kw in node.keywords:
            self.visit(kw.value)
        sc = Scope("class", node.name, self.scope)
        self._push(sc)
        self._prebind(node.body, sc)
        for stmt in node.body:
            self.visit(stmt)
        self._pop()

    def visit_Import(self, node: ast.Import) -> None:
        # 已由 _collect_module_bindings / 调用方 _bind 处理；此处不 yield，但局部 import 需绑定
        for a in node.names:
            self._bind({(a.asname or a.name).split(".")[0]})

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for a in node.names:
            if a.name == "*":
                # 星号导入：之前已记在 star_import
                continue
            self._bind({(a.asname or a.name).split(".")[0]})

    def _visit_store_target(self, tg: ast.AST) -> None:
        # 仅访问下标 / 属性目标的子表达式（如 a[i] = 1 的 i），不把纯 Name 当读取
        if isinstance(tg, ast.Starred):
            self._visit_store_target(tg.value)
        elif isinstance(tg, (ast.Tuple, ast.List)):
            for e in tg.elts:
                self._visit_store_target(e)
        elif isinstance(tg, ast.Name):
            pass
        elif isinstance(tg, (ast.Subscript, ast.Attribute)):
            self.visit(tg.value)
            if isinstance(tg, ast.Subscript):
                self.visit(tg.slice)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for tg in node.targets:
            self._bind(self._names_in_target(tg))
            self._visit_store_target(tg)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.visit(node.value)
        self._bind(self._names_in_target(node.target))
        self._visit_store_target(node.target)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        # a += 1 既读又写；变量必须先已定义
        if isinstance(node.target, ast.Name):
            self.visit(ast.Name(id=node.target.id, ctx=ast.Load(), lineno=node.target.lineno,
                                col_offset=node.target.col_offset))
        else:
            self._visit_store_target(node.target)
        self.visit(node.value)
        self._bind(self._names_in_target(node.target))

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        self._bind(self._names_in_target(node.target))
        self._visit_store_target(node.target)
        for s in node.body:
            self.visit(s)
        for s in node.orelse:
            self.visit(s)

    visit_AsyncFor = visit_For

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._bind(self._names_in_target(item.optional_vars))
                self._visit_store_target(item.optional_vars)
        for s in node.body:
            self.visit(s)

    visit_AsyncWith = visit_With

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
            etype = ast.unparse(node.type) if hasattr(ast, "unparse") else ""
        else:
            etype = "裸 except"
        swallowed = node.type is None or etype in _CATCH_ALL_NAMES
        if node.name:
            self._bind({node.name})
        self.except_stack.append((etype, swallowed))
        for s in node.body:
            self.visit(s)
        self.except_stack.pop()

    def visit_Try(self, node: ast.Try) -> None:
        # 该 try 的处理器里是否显式写 `except NameError`（含 except (NameError, ...)）
        tolerates_nameerror = False
        swallow_etype = ""
        for h in node.handlers:
            if h.type is None:
                swallow_etype = swallow_etype or "裸 except"
                continue
            et = ast.unparse(h.type) if hasattr(ast, "unparse") else ""
            if et in _CATCH_ALL_NAMES:
                swallow_etype = swallow_etype or et
            for t in ast.walk(h.type):
                if isinstance(t, ast.Name) and t.id == "NameError":
                    tolerates_nameerror = True
        if tolerates_nameerror:
            self.nameerror_depth += 1
        # try 体内的 NameError 会被同 try 的吞异常 handler 静默吞掉——与「在 except 块内」等价危险
        if swallow_etype:
            self.swallow_stack.append((swallow_etype, True))
        for s in node.body:
            self.visit(s)
        if swallow_etype:
            self.swallow_stack.pop()
        if tolerates_nameerror:
            self.nameerror_depth -= 1
        for h in node.handlers:
            self.visit(h)
        for s in node.orelse:
            self.visit(s)
        for s in node.finalbody:
            self.visit(s)

    visit_TryStar = visit_Try

    def visit_Global(self, node: ast.Global) -> None:
        self.scope.globals |= set(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.scope.nonlocals |= set(node.names)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        # 海象运算符：绑定到外层（非推导式则当前）作用域
        target_scope = self.scope
        for s in self._scope_chain():
            if s.kind in ("comprehension", "lambda"):
                continue
            target_scope = s
            break
        if node.target.id in target_scope.globals:
            self.module.bound.add(node.target.id)
        else:
            target_scope.bound.add(node.target.id)
        self.visit(node.value)

    def visit_Delete(self, node: ast.Delete) -> None:
        for tg in node.targets:
            self._visit_store_target(tg)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self.visit(node.iter)
        self._bind(self._names_in_target(node.target))
        self._visit_store_target(node.target)
        for cond in node.ifs:
            self.visit(cond)

    def _visit_comp(self, node) -> None:
        sc = Scope("comprehension", "<comp>", self.scope)
        self._push(sc)
        # 首个生成器的 iter 在外层求值
        gens = node.generators
        if gens:
            self.visit(gens[0].iter)
            self._bind(self._names_in_target(gens[0].target))
            self._visit_store_target(gens[0].target)
            for cond in gens[0].ifs:
                self.visit(cond)
            for g in gens[1:]:
                self.visit(g.iter)
                self._bind(self._names_in_target(g.target))
                self._visit_store_target(g.target)
                for cond in g.ifs:
                    self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self._pop()

    visit_ListComp = _visit_comp
    visit_SetComp = _visit_comp
    visit_GeneratorExp = _visit_comp
    visit_DictComp = _visit_comp

    def visit_Match(self, node) -> None:
        self.visit(node.subject)
        for case in node.cases:
            self._bind(self._pattern_names(case.pattern))
            # 模式内的 value 表达式（MatchValue 等）也要访问
            for x in ast.walk(case.pattern):
                if isinstance(x, ast.expr):
                    self.visit(x)
            if case.guard:
                self.visit(case.guard)
            for s in case.body:
                self.visit(s)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        for s in node.body:
            self.visit(s)
        for s in node.orelse:
            self.visit(s)

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        for s in node.body:
            self.visit(s)
        for s in node.orelse:
            self.visit(s)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._record(node)
        else:
            # Store/Del：已在赋值/for 等事件里绑定；这里不重复
            pass


# ---------------------------------------------------------------------------
# 文件分析
# ---------------------------------------------------------------------------

def _module_top_names(path: str, _seen: Optional[Set[str]] = None) -> Optional[Set[str]]:
    """加载本地模块的顶层导出名；若定义 ``__all__`` 则用它。

    会递归展开模块内的 ``from X import *``（例如 core.py 末尾的
    ``from mem_embed import *`` → 带出 embed_texts/_embed_cfg）。
    找不到文件返回 None。
    """
    if not os.path.isfile(path):
        return None
    path = os.path.abspath(path)
    _seen = _seen if _seen is not None else set()
    if path in _seen:
        return set()
    _seen = _seen | {path}
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
        tree = ast.parse(src, filename=path)
    except (OSError, SyntaxError):
        return None
    # __all__ 优先（静态字面量）
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tg in node.targets:
                if isinstance(tg, ast.Name) and tg.id == "__all__":
                    try:
                        val = ast.literal_eval(node.value)
                    except Exception:
                        val = None
                    if isinstance(val, (list, tuple)) and all(isinstance(x, str) for x in val):
                        return set(val)
    names = _collect_top_names_from_module(path)
    # 递归展开本模块的 star import
    fd = os.path.dirname(path)
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names):
            found = _resolve_star_target(n.module, fd)
            if found:
                sub = _module_top_names(found[0], _seen)
                if sub:
                    names |= sub
    return names


def _resolve_star_target(module: Optional[str], file_dir: str) -> List[str]:
    """把 ``from X import *`` 的 X 映射到本地 .py 文件候选路径。"""
    if not module:
        return []
    parts = module.split(".")
    cands: List[str] = []
    # 1) 当前文件同目录
    base = os.path.join(file_dir, *parts)
    cands.append(base + ".py")
    cands.append(os.path.join(base, "__init__.py"))
    # 2) 仓库根 scripts/ 与 package 根
    this_dir = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(this_dir)
    for d in (this_dir, root, os.path.join(root, "zong")):
        p = os.path.join(d, *parts)
        cands.append(p + ".py")
        cands.append(os.path.join(p, "__init__.py"))
    # 3) 仓库根直接目录（lingshu_core.X / 包）
    p = os.path.join(root, *parts)
    cands.append(p + ".py")
    cands.append(os.path.join(p, "__init__.py"))
    return [c for c in cands if os.path.isfile(c)]


def compute_star_exports(tree: ast.AST, file_dir: str) -> Tuple[Set[str], bool]:
    """计算本文件 ``from X import *`` 提供的名字。

    返回 (名字集合, 是否存在无法解析来源的星号导入)。
    """
    names: Set[str] = set()
    unknown = False
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names):
            mod = n.module
            # 相对导入
            if n.level:
                base = file_dir
                for _ in range(n.level - 1):
                    base = os.path.dirname(base)
                if mod:
                    base = os.path.join(base, *mod.split("."))
                if mod:
                    cands = [base + ".py", os.path.join(base, "__init__.py")]
                else:
                    cands = [os.path.join(base, "__init__.py")]
                found = [c for c in cands if os.path.isfile(c)]
            else:
                found = _resolve_star_target(mod, file_dir)
            if found:
                top = _module_top_names(found[0])
                if top is None:
                    unknown = True
                else:
                    names |= top
            else:
                # 无法定位来源（如第三方库 / core 由外部路径注入）
                unknown = True
    return names, unknown


def _globals_targets(tree: ast.AST) -> Set[str]:
    """收集 ``globals()["X"] = ...`` / ``globals().update(...)`` 动态注入的名字。"""
    out: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for tg in targets:
                if isinstance(tg, ast.Subscript) and isinstance(tg.value, ast.Call):
                    f = tg.value.func
                    if isinstance(f, ast.Name) and f.id == "globals":
                        sl = tg.slice
                        if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                            out.add(sl.value)
        # globals().update({"X": ...}) / globals().update(X=...)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "update" and isinstance(node.func.value, ast.Call):
            f = node.func.value.func
            if isinstance(f, ast.Name) and f.id == "globals":
                for a in node.args:
                    if isinstance(a, ast.Dict):
                        for k in a.keys:
                            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                                out.add(k.value)
                for kw in node.keywords:
                    if kw.arg:
                        out.add(kw.arg)
    return out


def _is_standalone(tree: ast.AST) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and isinstance(n.test, ast.Compare):
            left = n.test.left
            if isinstance(left, ast.Name) and left.id == "__name__" and \
                    any(isinstance(c, ast.Constant) and c.value == "__main__" for c in n.test.comparators):
                return True
    return False


def analyze_source(path: str, display: str, core_names: Set[str],
                   bridge_names: Optional[Set[str]] = None,
                   merged_files: Optional[Set[str]] = None) -> FileResult:
    res = FileResult(file=display)
    try:
        src = open(path, encoding="utf-8", errors="replace").read()
        lines = src.splitlines()
        tree = ast.parse(src, filename=path)
    except SyntaxError as e:
        res.error = f"SyntaxError: {e}"
        return res
    except OSError as e:
        res.error = f"OSError: {e}"
        return res

    # 星号导入：解析其真实导出的名字（来自本地模块），这些名字算「已定义」。
    file_dir = os.path.dirname(os.path.abspath(path))
    star_names, star_unknown = compute_star_exports(tree, file_dir)
    has_star = star_unknown or bool(star_names)
    # 动态注入：只有真正会把名字写进命名空间的用法才降级。
    # 注意 `__import__("time")` / `locals().get()` / `eval()` 只是取值，不会注入名字，不能算。
    dynamic = bool(
        re.search(r"(?<![\w.])(?:builtins\.)?exec\s*\(", src)
        or "exec_module" in src
        or "run_module" in src
    )
    res.has_star_import = has_star
    res.dynamic = dynamic
    gtargets = _globals_targets(tree)
    standalone = _is_standalone(tree)
    future_ann = "from __future__ import annotations" in src

    # 预拼父子链，用于判定 name(...) 调用
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            child._parent = parent

    # 只有参与 brain.py 命名空间合并的文件才享受「合并桥」豁免
    is_merged = bool(merged_files) and os.path.abspath(path) in merged_files
    r = Resolver(display, lines, core_names, star_names,
                 unresolved_star=star_unknown, dynamic=dynamic,
                 bridge_names=(bridge_names if is_merged else None),
                 globals_targets=gtargets,
                 standalone=standalone,
                 future_annotations=future_ann)
    r.visit(tree)
    # 去重（同一 name 节点只应出现一次，但不同分支可能重复访问）
    seen = set()
    for f in r.findings:
        key = (f.line, f.col, f.name)
        if key in seen:
            continue
        seen.add(key)
        res.findings.append(f)
    res.findings.sort(key=lambda f: (f.level != LEVEL_HIGH, f.line, f.name))
    return res



def collect_files(targets: List[str], include_mirror: bool, include_scratch: bool) -> List[str]:
    files: List[str] = []
    for t in targets:
        p = os.path.abspath(t)
        if os.path.isfile(p) and p.endswith(".py"):
            files.append(p)
            continue
        for base, dirs, fns in os.walk(p):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in fns:
                if not fn.endswith(".py"):
                    continue
                full = os.path.join(base, fn)
                rel = "/" + full.replace("\\", "/") + "/"
                if not include_mirror and MIRROR_PART.replace("/", "").strip("/") and "astrbot_plugin_lingshu" in rel:
                    # 镜像目录整目录跳过
                    if MIRROR_PART in rel:
                        continue
                if "/垃圾桶/" in rel:
                    continue
                if "/备份/" in rel:
                    continue
                if not include_scratch and "/_scratch/" in rel:
                    continue
                files.append(full)
    return sorted(set(files))


def rel_display(path: str) -> str:
    try:
        cwd = os.getcwd()
        return os.path.relpath(path, cwd).replace("\\", "/")
    except ValueError:
        return path.replace("\\", "/")


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------

def group_by_module(results: List[FileResult]) -> List[Tuple[str, List[Finding]]]:
    groups = []
    for r in results:
        if r.findings:
            groups.append((r.file, r.findings))
    groups.sort(key=lambda kv: (-sum(1 for f in kv[1] if f.level == LEVEL_HIGH),
                                -len(kv[1]), kv[0]))
    return groups


def to_json(results: List[FileResult], core_names: Set[str]) -> dict:
    all_f = [f for r in results for f in r.findings]
    return {
        "generated_by": "scripts/check_bare_names.py",
        "summary": {
            "total": len(all_f),
            "modules": len({f.file for f in all_f}),
            "high": sum(1 for f in all_f if f.level == LEVEL_HIGH),
            "medium": sum(1 for f in all_f if f.level == LEVEL_MEDIUM),
            "low": sum(1 for f in all_f if f.level == LEVEL_LOW),
            "core_name_findings": sum(1 for f in all_f if f.is_core_name),
            "files_scanned": len(results),
            "files_with_error": sum(1 for r in results if r.error),
        },
        "findings": [asdict(f) for f in all_f],
        "errors": [{"file": r.file, "error": r.error} for r in results if r.error],
    }


def render_md(results: List[FileResult], core_names: Set[str], now_str: str) -> str:
    all_f = [f for r in results for f in r.findings]
    high = [f for f in all_f if f.level == LEVEL_HIGH]
    med = [f for f in all_f if f.level == LEVEL_MEDIUM]
    low = [f for f in all_f if f.level == LEVEL_LOW]
    modules = len({f.file for f in all_f})
    low_mods = len({f.file for f in low})
    out: List[str] = []
    out.append("# 裸名隐患扫描报告（LS3-248）")
    out.append("")
    out.append(f"> 生成时间：{now_str}　|　工具：`scripts/check_bare_names.py`（AST undefined-name 分析）")
    out.append("")
    out.append("## 统计汇总")
    out.append("")
    out.append("| 指标 | 数值 |")
    out.append("|---|---|")
    out.append(f"| 扫描文件数 | {len(results)} |")
    out.append(f"| 隐患总数 | {len(all_f)} |")
    out.append(f"| 涉及模块数 | {modules} |")
    out.append(f"| 🔴 高危（except 吞异常块内未定义名） | {len(high)} |")
    out.append(f"| 🟡 中危（其他位置直接抛错） | {len(med)} |")
    out.append(f"| 🟢 低危（疑似/需人工确认） | {len(low)} |")
    out.append(f"| 名字属 core 顶层导出 | {sum(1 for f in all_f if f.is_core_name)} |")
    out.append(f"| 解析出错文件 | {sum(1 for r in results if r.error)} |")
    out.append("")
    out.append("判级规则：")
    out.append("- 🔴 在 `except` 处理器体内引用未定义名，且该 handler 为裸 `except` / `except Exception` / `except BaseException` → 运行时 `NameError` 被吞，功能静默失效。")
    out.append("- 🟡 其他位置引用未定义名 → 运行时会直接抛 `NameError`（更容易暴露），或 except handler 类型较具体、`NameError` 会逃出。")
    out.append("- 🟢 本文件含 `from x import *` 或动态 `globals()/exec()` 注入，名字可能由此提供，需人工确认。")
    out.append("")
    out.append("## 🔴 高危清单（前 20 条）")
    out.append("")
    out.append("| # | 文件:行 | 名字 | 上下文 | except 类型 |")
    out.append("|---|---|---|---|---|")
    for i, f in enumerate(high[:20], 1):
        ctx = f.context.replace("|", "\\|")
        out.append(f"| {i} | {f.file}:{f.line} | `{f.name}` | `{ctx}` | {f.except_type or '—'} |")
    out.append("")
    out.append("## 按模块分组")
    out.append("")
    for file, fs in group_by_module(results):
        hs = sum(1 for f in fs if f.level == LEVEL_HIGH)
        ms = sum(1 for f in fs if f.level == LEVEL_MEDIUM)
        ls = sum(1 for f in fs if f.level == LEVEL_LOW)
        out.append(f"### {file}（🔴{hs} / 🟡{ms} / 🟢{ls}）")
        out.append("")
        out.append("| 级别 | 行 | 名字 | 上下文 | 所属 | except 类型 | 在 except 内 | 属 core 导出 | 说明/建议 |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for f in fs:
            ctx = f.context.replace("|", "\\|")
            note = f.reason
            if f.suggestion:
                note += "；" + f.suggestion
            out.append(
                f"| {LEVEL_ICON[f.level]} | {f.line} | `{f.name}` | `{ctx}` | {f.func} | "
                f"{f.except_type or '—'} | {'是' if f.in_except else '否'} | "
                f"{'是' if f.is_core_name else '否'} | {note} |")
        out.append("")
    errs = [r for r in results if r.error]
    if errs:
        out.append("## 解析出错文件")
        out.append("")
        out.append("| 文件 | 错误 |")
        out.append("|---|---|")
        for r in errs:
            out.append(f"| {r.file} | {r.error} |")
        out.append("")
    out.append(f"## 低危/疑似模块（{low_mods} 个，占比 {low_mods}/{modules}）")
    out.append("")
    out.append("这些文件的未定义名可能来自 `from x import *` 或动态注入，需人工确认；已计入总数但判为 🟢。")
    out.append("")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="扫描 Python 源码中的裸名未定义（AST）")
    ap.add_argument("targets", nargs="*", default=["scripts"],
                    help="要扫描的目录/文件，默认 scripts")
    ap.add_argument("--json", nargs="?", const="-", default=None,
                    help="输出 JSON；可跟文件名（省略则打印到 stdout）")
    ap.add_argument("--md", default=None, help="把 Markdown 报告写到指定文件")
    ap.add_argument("--include-mirror", action="store_true", help="包含 astrbot_plugin_lingshu 镜像目录")
    ap.add_argument("--include-scratch", action="store_true", help="包含 _scratch 目录")
    ap.add_argument("--min-level", default="low", choices=["high", "medium", "low", "info"],
                    help="只输出不低于该级别的条目（默认 low=🔴🟡🟢；info 才含 ⚪ 合并桥提示）")
    ap.add_argument("--core", default=None, help="额外指定 core 模块路径（用于判定 core 导出名）")
    ap.add_argument("--no-bridge", action="store_true",
                    help="关闭 brain.py 命名空间合并桥识别（把所有经合并桥提供的名字也算未定义）")
    ap.add_argument("--quiet", action="store_true", help="不打印汇总到 stderr")
    args = ap.parse_args(argv)

    targets = args.targets or ["scripts"]
    core_paths = [args.core] if args.core else None
    core_names = load_core_names(core_paths)

    # brain.py 命名空间合并桥（过渡桥）：core/memory/emotion/persona/dream/cli 互相 globals().update
    here_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(here_dir)
    bridge_names: Set[str] = set()
    merged_files: Set[str] = set()
    if not args.no_bridge:
        for d in {here_dir, os.path.join(root_dir, "scripts")}:
            b, m = load_bridge(d)
            bridge_names |= b
            merged_files |= m

    files = collect_files(targets, args.include_mirror, args.include_scratch)
    results = [analyze_source(f, rel_display(f), core_names, bridge_names, merged_files)
               for f in files]

    # 级别过滤（待办 #13：默认 low 不再含 info 的合并桥提示，🔴/🟡 门禁不变）
    keep = {"high": {LEVEL_HIGH}, "medium": {LEVEL_HIGH, LEVEL_MEDIUM},
            "low": {LEVEL_HIGH, LEVEL_MEDIUM, LEVEL_LOW},
            "info": {LEVEL_HIGH, LEVEL_MEDIUM, LEVEL_LOW, LEVEL_INFO}}[args.min_level]
    for r in results:
        r.findings = [f for f in r.findings if f.level in keep]

    all_f = [f for r in results for f in r.findings]
    high = [f for f in all_f if f.level == LEVEL_HIGH]

    if args.json is not None:
        payload = json.dumps(to_json(results, core_names), ensure_ascii=False, indent=2)
        if args.json == "-":
            print(payload)
        else:
            with open(args.json, "w", encoding="utf-8") as fp:
                fp.write(payload)
            print(f"JSON 已写入 {args.json}", file=sys.stderr)

    now = None
    try:
        from datetime import datetime
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
    except Exception:
        now = ""
    if args.md:
        with open(args.md, "w", encoding="utf-8") as fp:
            fp.write(render_md(results, core_names, now))
        print(f"Markdown 报告已写入 {args.md}", file=sys.stderr)

    if not args.quiet:
        print(f"扫描 {len(results)} 个文件，发现 {len(all_f)} 处未定义名，"
              f"涉及 {len({f.file for f in all_f})} 个模块；🔴 {len(high)}，"
              f"🟡 {sum(1 for f in all_f if f.level == LEVEL_MEDIUM)}，"
              f"🟢 {sum(1 for f in all_f if f.level == LEVEL_LOW)}", file=sys.stderr)
        for f in high[:10]:
            print(f"  🔴 {f.file}:{f.line}  {f.name}  |  {f.context[:80]}", file=sys.stderr)

    return 1 if high else 0


if __name__ == "__main__":
    sys.exit(main())
