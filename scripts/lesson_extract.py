# -*- coding: utf-8 -*-
"""教训的自动字段抽取（v6.35.6）。

设计依据（2026-12-14 调研）：
  ① Mem0 的抽取管线：查已有 → 抽事实 → 去重+向量 → **抽实体**。
     关键洞察：主流方案不存"抽象主题标签"，而存**结构化字段**——
     实体、类别、促成因素，因为它们可检索、可聚合。
  ② 可检索的事故复盘库（devopsaitoolkit）：
     "A postmortem you can't search is a postmortem you wrote for nobody."
     它强调两种失败模式——检索失败（事故时没空翻 40 份文档）与趋势盲区
     （单看是孤例，横看才发现 6/11 起同源）。
     解法：每份复盘带**一致的、可搜索的元数据**（影响服务/故障类别/促成因素/修复）。

据此，灵枢的教训条目要能被"下次报错"检索到，就必须存**症状签名**而不是主题词：
下次出问题时手里拿的是报错文本，只有症状能直接对上。

本模块只做纯函数抽取，不碰磁盘——便于单测与复用。
"""
from __future__ import annotations

import re

# ---- 症状：错误码 / 异常名 / 报错片段 --------------------------------------
# 为什么单独抽这个：这是"下次出问题时能对上号"的唯一线索。
_PATTERNS = [
    # HTTP 状态码（含 ERR_ 前缀的浏览器/Node 错误码）
    re.compile(r"\bERR_[A-Z_]{3,}\b"),
    # WinError / Errno / 错误号
    re.compile(r"\b(?:WinError|Errno)\s*-?\s*\d+\b"),
    # Python 异常类：NameError / ImportError / RecursionError…
    re.compile(r"\b[A-Z][A-Za-z]*(?:Error|Exception|Timeout|Warning)\b"),
    # 十六进制错误码（0x8007 / 0xC000…）
    re.compile(r"\b0x[0-9A-Fa-f]{4,}\b"),
    # 常见运维错误短语
    re.compile(r"\b(?:connection refused|connection reset|timed? ?out|timeout|"
               r"not defined|not found|permission denied|access is denied|"
               r"bad file descriptor|broken pipe|no such file)\b", re.I),
    # 属性/接口缺失（实测漏过：Python 3.13 移除 ZipFile._file 这类）。
    # 不用 \b 包中文——中文字符在 \b 边界上判定不稳，会整条匹配不上。
    re.compile(r"(?:has no attribute|no attribute|is not a function|"
               r"is not callable|was removed)[^.，。；;\n]{0,30}", re.I),
    re.compile(r"(?:已被移除|已移除|不再支持|废弃)[^，。；;\n]{0,24}"),
    # 带点号的属性/方法名（ZipFile._file、zf.pwd 这种跨版本易坏的私有接口）
    re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\.[_A-Za-z][A-Za-z0-9_]*\b"),
]

# ---- 故障类别：把症状归到少数几类，供"趋势盲区"聚合用 ----------------------
# 借鉴复盘库的 "failure category"：类别要少而稳定，才可能跨条目聚合。
_CATEGORY_RULES = [
    ("network", ("err_connection", "connection refused", "connection reset",
                 "timed out", "timeout", "econnrefused", "econnreset",
                 "unreachable", "127.0.0.1", "localhost", "192.168.",
                 "防火墙", "局域网", "端口",
                 "连不上", "访问不了")),
    ("import", ("importerror", "cannot import", "partially initialized",
                "circular import", "modulenotfound", "no module named",
                "not defined", "nameerror", "循环导入", "未导入")),
    ("encoding", ("unicode", "gbk", "utf-8", "utf8", "codec", "encode",
                  "decode", "bom", "乱码")),
    ("file-io", ("no such file", "filenotfound", "permission denied",
                 "access is denied", "bad file descriptor", "broken pipe",
                 "被占用", "占用", "只读")),
    ("data-corrupt", ("jsondecode", "expecting value", "corrupt", "坏块",
                      "损坏", "格式错")),
    ("concurrency", ("lock", "deadlock", "race", "锁", "并发", "idempot")),
    ("version-drift", ("version", "版本", "drift", "漂移", "outdated", "过期",
                       "pnpm", "node_modules", "覆盖")),
    ("resource", ("memory", "disk", "oom", "quota", "磁盘", "内存", "额度")),
    ("config", ("config", "配置", "env", "环境变量", "setting")),
]

# ---- 标签：从文本里挑出高信息量的技术名词 --------------------------------
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fa5]{2,6}")

# 无信息量的常见词，不作为标签
_STOP = {
    "the", "and", "for", "not", "with", "from", "this", "that", "但是", "然后",
    "因为", "所以", "已经", "可以", "没有", "什么", "怎么", "这个", "那个",
    "问题", "情况", "时候", "现在", "一下", "还是", "就是", "不是", "需要",
}


def extract_symptoms(text: str, limit: int = 6) -> list[str]:
    """抽症状签名（错误码/异常名/报错短语）。原样保大小写，便于精确匹配。"""
    t = text or ""
    found: list[str] = []
    seen: set[str] = set()
    for pat in _PATTERNS:
        for m in pat.finditer(t):
            s = m.group(0).strip()
            k = s.lower()
            if not s or k in seen:
                continue
            seen.add(k)
            found.append(s)
            if len(found) >= limit:
                return found
    return found


def classify(text: str) -> str:
    """故障类别（少而稳定）。命中最多关键词的类别胜出，无命中返回 ""。

    为什么值得有：复盘库强调"趋势盲区"——单条看不出规律，
    按类别聚合才能发现"N 起事故同源"。没类别就只能靠人读。
    """
    low = (text or "").lower()
    if not low:
        return ""
    best, best_n = "", 0
    for cat, keys in _CATEGORY_RULES:
        n = sum(1 for k in keys if k in low)
        if n > best_n:
            best, best_n = cat, n
    return best if best_n else ""


def extract_tags(text: str, limit: int = 5) -> list[str]:
    """抽关键词标签（英文标识符 + 中文技术名词），去停用词、去重。"""
    t = text or ""
    out: list[str] = []
    seen: set[str] = set()

    # 英文/标识符优先（信息密度高：panel_idle_minutes、ERR_CONNECTION_TIMED_OUT）
    for m in _TOKEN_RE.finditer(t):
        s = m.group(0)
        k = s.lower()
        if k in seen or k in _STOP or len(s) < 3:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= limit:
            return out

    # 再补中文词
    for m in _CJK_RE.finditer(t):
        s = m.group(0)
        if s in seen or s in _STOP:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            return out
    return out


def enrich(text: str) -> dict:
    """一次性产出要写进教训条目的自动字段。

    返回 {"symptoms": [...], "category": "...", "tags": [...]}。
    空文本返回空结构，调用方直接 update 即可（老条目无这些字段也能工作）。
    """
    t = (text or "").strip()
    if not t:
        return {"symptoms": [], "category": "", "tags": []}
    return {
        "symptoms": extract_symptoms(t),
        "category": classify(t),
        "tags": extract_tags(t),
    }
