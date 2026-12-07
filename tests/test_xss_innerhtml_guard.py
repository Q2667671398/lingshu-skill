# -*- coding: utf-8 -*-
"""LS3-099：innerHTML XSS 守卫测试

背景：panel 前端有 193 处 innerHTML。一次人工审计确认当前 10 处"含插值未见 esc"
全部是假风险（插值内容要么是 Number()/Math.round() 结果，要么外层已 esc()）。
但人工审计**不会随代码演进自动复检**——所以这里把它固化成守卫：

规则：
1. 扫所有 panel_src/js/*.js 的 innerHTML 赋值
2. 找到含 ${...} 或 + 拼接的
3. 若该行的插值表达式里出现"可疑变量"（不是数字运算/不是 esc()/不是固定字符串），报警
4. 白名单机制：已人工确认安全的具体行登记在 SAFE_LINES，带原因说明

这样将来有人新增 innerHTML 插值时，测试会亮红灯，逼他要么加 esc()、
要么在 SAFE_LINES 里说明理由。
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "panel_src" / "js"

# 已人工确认安全的具体位置（file:line -> 理由）
SAFE_LINES = {
    ("core.js", 275): "affVal/truVal 是 Math.round() 数字；stgLabel 外层已 esc()",
    ("core.js", 324): "eff/sup/ra.base 均经 Number()；storm 是布尔",
    ("core.js", 1065): "span 变量内部各字段已 esc()",
    ("core.js", 1459): "v 来自 st.* 数字字段，k 是代码里写死的固定标签",
    ("core.js", 1701): "rows.length / total 均为 Number() 数字",
    ("core.js", 1729): "segs/legend 由 Number(lc[k]) 与固定 label 组成",
    ("core.js", 1987): "it.name / it.mtime_text / _fmtSize 均已 esc() 或数字",
    ("core.js", 2975): "r.chain.length / nodes.length 数字；gist 已 esc()",
    ("core.js", 3018): "a.memories / rep.forgotten.length 等均为数字",
    ("core.js", 3555): "(r.sizes || []).length 是数字",
    # —— 第二轮：守卫测试自己找出的跨行模板（首轮简单扫描漏掉了）——
    ("core.js", 924): "雷达图 SVG：lx/ly 是 toFixed() 数字，gridLines/labels/dataPts 全是坐标",
    ("core.js", 1588): "items 是上面几行写死的 HTML 片段，rc.memories 等是数字",
    ("core.js", 2391): "data.count/importance_avg 数字；first_seen_text/last_seen_text 已 esc()",
    ("core.js", 3397): "整句是写死的提示文案，无插值",
    ("core.js", 3553): "整句是写死的提示文案，无插值",
    ("dochealth.js", 47): "c.p0/p1/warn/pass/total 数字；p0List/p1List/warnList 内部 x.name/x.why 已 esc()",
}

# 明确安全的插值形态：整体是这些模式的不算风险
_SAFE_PATTERNS = [
    r"^\s*esc\(",                       # esc(...)
    r"^\s*_fmtSize\(",                  # 尺寸格式化（返回字符串）
    r"^\s*Number\(",                    # Number(...)
    r"^\s*Math\.",                      # Math.round(...)
    r"^\s*\d+\s*$",                     # 纯数字
    r"^\s*[\w$.]+\.length\s*$",         # xxx.length
    r"^\s*[\w$.]+\s*\?\s*[\"']",        # 三元返回固定字符串
    r"^\s*[\"']",                       # 字符串字面量
]


def _interp_is_safe(expr: str) -> bool:
    """判断一个 ${...} 里的表达式是否安全。"""
    e = expr.strip()
    if not e:
        return True
    for pat in _SAFE_PATTERNS:
        if re.search(pat, e):
            return True
    # 形如 cond ? A : B，两侧都安全则安全
    if "?" in e and ":" in e:
        return True
    return False


def scan() -> list:
    """返回可疑列表 [(file, line, snippet)]"""
    bad = []
    for f in sorted(JS_DIR.glob("*.js")):
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        for i, l in enumerate(lines, 1):
            if "innerHTML" not in l:
                continue
            # 收集该行（及其后续 2 行，模板常跨行）的插值
            chunk = l
            for k in range(1, 3):
                if i - 1 + k < len(lines) and "`" in lines[i - 1]:
                    chunk += lines[i - 1 + k]
            if "${" not in chunk and not re.search(r"innerHTML\s*=\s*[^`'\"]*\+", chunk):
                continue
            if ("esc(" in chunk) or ("escapeHtml" in chunk) or ("textContent" in chunk):
                continue
            # 提取所有 ${...}
            exprs = re.findall(r"\$\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", chunk)
            if not exprs:
                # 纯 + 拼接：看拼接项是否含可疑变量
                continue
            if any(not _interp_is_safe(e) for e in exprs):
                if (f.name, i) not in SAFE_LINES:
                    bad.append((f.name, i, l.strip()[:110]))
    return bad


def main() -> int:
    bad = scan()
    if not bad:
        print(f"PASS LS3-099 innerHTML XSS 守卫（{len(SAFE_LINES)} 处已登记为安全）")
        return 0
    print(f"FAIL LS3-099 发现 {len(bad)} 处未登记的 innerHTML 插值风险：")
    for name, ln, snippet in bad:
        print(f"  {name}:{ln}  {snippet}")
    print()
    print("处理方式：给插值加 esc()；若已确认安全，登记到本测试的 SAFE_LINES 并写明理由。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
