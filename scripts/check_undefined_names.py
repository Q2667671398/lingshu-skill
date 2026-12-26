# -*- coding: utf-8 -*-
"""FIX-07：轻量「未定义名」静态检查（不依赖 ruff / 第三方库，只用标准库 ast）。

背景：崩溃日志里反复出现 `NameError: p_recall` / `_cfg_num()` 缺 default /
`ROOT` / `load_persona` 未定义 / `brain.exc`、`brain._e` 别名缺失——它们都能在
**不运行代码**的情况下被 AST 抓到。CI 原来只跑 `compileall`（语法），抓不到这类
"名字不存在"的运行时错误。

策略（保守，只报高置信）：
- 收集模块内所有赋值/定义的名字（import、def、class、赋值、for、with、参数、推导式）
- 收集所有 `builtins` 名字
- 对 `Name`(Load) 节点逐个检查：若名字既不在模块作用域、也不在任一外层函数参数/局部，
  且不是 builtins → 报「疑似未定义」
- `__all__`、`globals()` 动态注入等会误报，用 `# noqa: F821` 行内豁免，或加入 allowlist
- 只检查 scripts/*.py，退出码 1 表示发现问题（CI 为必过项）

用法：
    python scripts/check_undefined_names.py           # 检查 scripts/
    python scripts/check_undefined_names.py --json
"""
from __future__ import annotations

import argparse
import ast
import builtins
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

# 已知的「运行期动态注入」白名单（模块名 → 允许的名字），避免误报。
ALLOW = {
    # cli.py 末尾 `from cli_memory import *` 等星号导入，静态无法解析
    "cli.py": {"__all__"},
}

# 运行期由宿主/解释器注入的名字，静态看不到，不能算未定义。
_DYN = {"__file__", "__name__", "__doc__", "__package__", "__spec__",
        "__loader__", "__builtins__", "__dict__", "__class__", "_"}


def _comp_scope(scope: _Scope, node) -> _Scope:
    """推导式有独立作用域（Py3），首个 iter 在外层求值，其余在内层。"""
    sc = _Scope(scope)
    gens = node.generators
    # 外层先求值第一个 iter，把其目标名字加入内层
    for g in gens:
        _collect_target(g.target, sc)
    return sc


class _Scope:
    __slots__ = ("names", "parent")

    def __init__(self, parent=None):
        self.names = set()
        self.parent = parent

    def has(self, name: str) -> bool:
        s = self
        while s is not None:
            if name in s.names:
                return True
            s = s.parent
        return False


def _collect_target(node, scope: _Scope) -> None:
    """把赋值目标 / for 目标 / with as 等的名字收进作用域。"""
    if isinstance(node, ast.Name):
        scope.names.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target(elt, scope)
    elif isinstance(node, ast.Starred):
        _collect_target(node.value, scope)
    # 属性/下标赋值不是新名字


class _Checker(ast.NodeVisitor):
    def __init__(self, modname: str):
        self.modname = modname
        self.problems: list[dict] = []
        self.module = _Scope()
        self.stack: list[_Scope] = [self.module]
        self.allow = set(dir(builtins)) | set(ALLOW.get(modname, set()))

    @property
    def scope(self) -> _Scope:
        return self.stack[-1]

    def _add(self, name: str):
        self.scope.names.add(name)

    # --- 作用域建立 ---
    def visit_Import(self, node):
        for a in node.names:
            self._add((a.asname or a.name).split(".")[0])

    def visit_ImportFrom(self, node):
        for a in node.names:
            if a.name == "*":
                continue
            self._add(a.asname or a.name)

    def _visit_func(self, node):
        # 函数名属于外层作用域
        self._add(node.name)
        sc = _Scope(self.scope)
        args = node.args
        for a in (args.posonlyargs + args.args + args.kwonlyargs):
            sc.names.add(a.arg)
        if args.vararg:
            sc.names.add(args.vararg.arg)
        if args.kwarg:
            sc.names.add(args.kwarg.arg)
        self.stack.append(sc)
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_ClassDef(self, node):
        self._add(node.name)
        sc = _Scope(self.scope)
        self.stack.append(sc)
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    def visit_Lambda(self, node):
        sc = _Scope(self.scope)
        for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs):
            sc.names.add(a.arg)
        if node.args.vararg:
            sc.names.add(node.args.vararg.arg)
        if node.args.kwarg:
            sc.names.add(node.args.kwarg.arg)
        self.stack.append(sc)
        self.visit(node.body)
        self.stack.pop()

    def visit_Assign(self, node):
        for t in node.targets:
            _collect_target(t, self.scope)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        _collect_target(node.target, self.scope)
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        _collect_target(node.target, self.scope)
        self.generic_visit(node)

    def visit_For(self, node):
        _collect_target(node.target, self.scope)
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_With(self, node):
        for item in node.items:
            if item.optional_vars is not None:
                _collect_target(item.optional_vars, self.scope)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_ExceptHandler(self, node):
        if node.name:
            self._add(node.name)
        self.generic_visit(node)

    # 推导式：ListComp / SetComp / DictComp / GeneratorExp 都建独立作用域
    def _visit_comp(self, node):
        sc = _comp_scope(self.scope, node)
        self.stack.append(sc)
        # 逐个生成器：iter 在（推导式）作用域里求值，if 条件也在
        for g in node.generators:
            self.visit(g.iter)
            for cond in g.ifs:
                self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.stack.pop()

    visit_ListComp = _visit_comp
    visit_SetComp = _visit_comp
    visit_DictComp = _visit_comp
    visit_GeneratorExp = _visit_comp

    def visit_Global(self, node):
        for n in node.names:
            self.module.names.add(n)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            nm = node.id
            if nm not in self.allow and nm not in _DYN and not self.scope.has(nm):
                self.problems.append({"line": node.lineno, "name": nm,
                                      "col": node.col_offset})


def _precollect_module(tree, scope: _Scope) -> None:
    """先收集模块顶层的所有名字（def/class/赋值/import/for/with），
    避免「函数 A 调用后面才定义的函数 B」被前向引用误报。"""
    def _walk_target(t):
        if isinstance(t, ast.Name):
            scope.names.add(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                _walk_target(e)
        elif isinstance(t, ast.Starred):
            _walk_target(t.value)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope.names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if a.name != "*":
                    scope.names.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in tgts:
                _walk_target(t)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _walk_target(node.target)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for it in node.items:
                if it.optional_vars is not None:
                    _walk_target(it.optional_vars)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            scope.names.add(node.name)


def check_file(path: Path) -> list[dict]:
    try:
        src = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as exc:
        return [{"line": exc.lineno or 0, "name": "<SyntaxError>",
                 "col": 0, "error": str(exc)}]
    # 星号导入（from x import *）静态无法解析名字来源 → 该模块整体跳过，
    # 不然会满屏误报（cli.py / memory.py 都有）。
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(a.name == "*" for a in node.names):
                return []
    lines = src.splitlines()
    ck = _Checker(path.name)
    _precollect_module(tree, ck.module)
    ck.visit(tree)
    out = []
    for p in ck.problems:
        ln = p["line"]
        raw = lines[ln - 1] if 0 < ln <= len(lines) else ""
        if "noqa" in raw and "F821" in raw:
            continue
        # 跳过类型注解里的前向引用字符串等（Name 节点不会出现在字符串里，安全）
        out.append({"file": str(path.relative_to(ROOT)), "line": ln,
                    "name": p["name"], "code": raw.strip()[:120]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="未定义名静态检查（F821 轻量版）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("path", nargs="?", default=str(SCRIPTS))
    a = ap.parse_args(argv)
    target = Path(a.path)
    _skip_parts = {"astrbot_plugin_lingshu", "_scratch", "__pycache__"}
    files = sorted(p for p in (target.rglob("*.py") if target.is_dir() else [target])
                   if not (set(p.relative_to(ROOT).parts) & _skip_parts)
                   and not p.name.startswith("_tmp")) if target.is_dir() else [target]
    problems = []
    for f in files:
        if f.name.startswith("_tmp") or f.name.startswith("_scratch"):
            continue
        problems.extend(check_file(f))
    if a.json:
        print(json.dumps({"count": len(problems), "problems": problems},
                         ensure_ascii=False, indent=2))
    else:
        if not problems:
            print(f"[undefined] OK：{len(files)} 个文件未发现疑似未定义名")
        else:
            print(f"[undefined] 发现 {len(problems)} 处疑似未定义名：")
            for p in problems[:60]:
                print(f"  {p.get('file')}:{p.get('line')}: {p.get('name')}  | {p.get('code')}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
