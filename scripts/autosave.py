# -*- coding: utf-8 -*-
"""自动落盘判定器（autosave）：统一的「该落盘了」判定纯函数集合。

设计原则（务必保持，WP-B/C/D 会直接复用，单测也按这几条写）：

  - **纯函数**：同输入同输出。不读盘、不写盘、不联网、不读时钟、不改全局状态。
    跟时间/环境相关的东西一律由调用方当参数传进来（本模块不 import time/datetime）。
  - **只依赖标准库**：只用 math / re。**不 import core / memory / emotion**——
    那几个模块在导入期就会碰 HOME、建目录、加载配置，一旦引入本模块就不"纯"了。
  - **边界一律不抛**：None / 空串 / 负数 / 超大值 / NaN / inf / 非 list 都返回一个
    安全默认的结果，绝不抛异常（调用方大多在 except 敏感的路径上，抛一次就静默失效）。

统一口径（两个易错点，先说清）：

  1. 百分比既接受 0-1 小数（0.65），也接受 0-100 百分数（65）：
     >1 视为百分数会先除以 100。所以 `should_checkpoint(pct=65)` 与
     `should_checkpoint(pct=0.65)` 等价；`1.0` 表示 100%（不是 1%）。
  2. 情绪强度 intensity 按 0-1 记（同样兼容 0-100）。
"""
from __future__ import annotations

import re

__all__ = [
    "should_checkpoint",
    "is_major_event",
    "emotion_spike",
    "activity_summary",
    "DEFAULT_THRESHOLDS",
    "EMOTION_DELTA",
]


# ---------------------------------------------------------------- 内部小工具

def _num(v, default=None):
    """安全取数：None / bool / 非数值 / NaN / inf 一律回 default（不抛）。"""
    try:
        if v is None or isinstance(v, bool):
            return default
        f = float(v)
        if f != f or f == float("inf") or f == float("-inf"):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _clamp01(f: float) -> float:
    """钳到 [0, 1]；NaN 当 0。"""
    if f is None or f != f:
        return 0.0
    if f < 0.0:
        return 0.0
    if f > 1.0:
        return 1.0
    return float(f)


def _norm_pct(v):
    """把「水位/强度/阈值」统一成 0-1 小数；无法解析时返回 None。

    >1 视为百分数（65 → 0.65；999 → 9.99 → 钳到 1.0 = 满）；
    <=1 视为已是小数（0.65；1.0 = 100%）。
    """
    f = _num(v, None)
    if f is None:
        return None
    if f > 1.0:
        f = f / 100.0
    return _clamp01(f)


# ---------------------------------------------------------------- 水位判定

# 默认阈值（0-1 小数口径；可被 thresholds 覆盖）
DEFAULT_THRESHOLDS = {
    "review": 0.60,   # 清点：补记本轮该记没记的
    "dream": 0.75,    # 做梦：整理记忆库（注意不减 DSH 对话上下文）
    "escape": 0.90,   # 封存：先原样落盘保命
    "hard": 0.95,     # 硬线：先压缩再继续
    "force": 0.98,    # 强制线：只做自救三件事
}

# 从高到低匹配：先判最高的，命中即返回，保证「同级取更高」语义
_LEVEL_ORDER = ("force", "hard", "escape", "dream", "review")

# 每个级别的可执行动作（人话，与 cli_tools.check-context 的建议保持同一口径）
_LEVEL_ACTION = {
    "none": "继续当前工作；约定/稳定偏好/情绪高点/里程碑仍建议即记即存",
    "review": ("清点本轮该记没记的：约定/稳定偏好/身份事实 → remember；"
               "情绪高点/关系推进 → remember --kind emotion"),
    "dream": "整理记忆库：python scripts/brain.py dream --auto（注意：这不减 DSH 对话上下文）",
    "escape": '快满了，先原样封存：capture "<把这一段粘进来>" --tag 逃生 --kind episode',
    "hard": "先压缩再继续：dream --auto + auto-archive，否则后面的内容很可能被截断",
    "force": ("已过强制线：只做自救三件事之一（auto-archive / memory diagnose / "
              "capture 逃生），不要再开新话题"),
}

_LEVEL_LABEL = {
    "none": "未到线",
    "review": "清点",
    "dream": "做梦",
    "escape": "封存",
    "hard": "硬线",
    "force": "自救",
}

# thresholds 允许的键名别名（兼容 cli_tools 的 review_threshold / core.pressure_thresholds 的 hard_at 等）
_TH_ALIASES = {
    "review": ("review", "review_threshold"),
    "dream": ("dream", "dream_threshold"),
    "escape": ("escape", "escape_threshold"),
    "hard": ("hard", "hard_threshold", "hard_at"),
    "force": ("force", "force_threshold", "force_at"),
}


def _resolve_thresholds(thresholds) -> dict:
    """合并默认阈值与调用方覆盖，统一为 0-1 小数。非 dict / 坏值一律忽略（不抛）。"""
    out = dict(DEFAULT_THRESHOLDS)
    if not isinstance(thresholds, dict):
        return out
    for name, aliases in _TH_ALIASES.items():
        for key in aliases:
            if key in thresholds:
                nv = _norm_pct(thresholds.get(key))
                if nv is not None:
                    out[name] = nv
                break
    return out


def should_checkpoint(*, pct, thresholds: dict | None = None) -> dict:
    """按上下文水位判定「该做什么」。

    语义
    ----
    给定当前水位 pct（0-1 或 0-100 两种口径都接受），返回一个「级别 + 建议动作 + 原因」：
      - level  : 'none' | 'review' | 'dream' | 'escape' | 'hard' | 'force'
                 从高到低 >98% force / >95% hard / >90% escape / >75% dream / >60% review
      - action : 该级别下给人看的可执行建议（字符串，人话）
      - reason : 为什么落到这一级（含实际水位与对应阈值）

    边界
    ----
    - pct 缺失/None/非数值/NaN/inf → level='none'（reason 写明「水位未知」），不抛。
    - pct 负数 → 视为 0%，level='none'。
    - pct 超大（如 999）→ 视为 100%，level='force'。
    - thresholds 传 None / 非 dict / 坏值 → 用默认阈值；只覆盖认得出的键。

    纯函数：不读配置、不读时钟、不写任何东西。
    """
    frac = _norm_pct(pct)
    if frac is None:
        return {
            "level": "none",
            "action": _LEVEL_ACTION["none"],
            "reason": "水位未知（pct 缺失或非数值），无法判定是否该落盘",
        }

    th = _resolve_thresholds(thresholds)
    pct_disp = frac * 100.0

    for level in _LEVEL_ORDER:
        if frac >= th[level]:
            reason = (
                f"水位 {pct_disp:.1f}% 达到{_LEVEL_LABEL[level]}线 "
                f"{th[level] * 100:.1f}%（{level}）"
            )
            return {"level": level, "action": _LEVEL_ACTION[level], "reason": reason}

    reason = (
        f"水位 {pct_disp:.1f}% 低于清点线 {th['review'] * 100:.1f}%，"
        "暂不需要专门落盘"
    )
    return {"level": "none", "action": _LEVEL_ACTION["none"], "reason": reason}


# ---------------------------------------------------------------- 重大事件识别

# 信号词按「类别」分组；命中越多的类别胜出（并列取最先出现的那类）。
_MAJOR_SIGNALS = {
    "release": ("发布", "上线", "发版", "公测", "开源", "投产", "交付客户"),
    "data": ("删库", "误删", "迁移", "数据丢失", "回滚", "恢复出厂"),
    "decision": ("决定", "确定", "拍板", "敲定", "定下来", "合同", "签约", "协议", "签署"),
    "health": ("确诊", "住院", "手术", "生病", "康复", "生死", "去世", "离世", "抢救", "病危"),
    "career": ("离职", "入职", "辞职", "跳槽", "升职", "被裁", "裁员", "offer", "转正"),
    "life": ("搬家", "结婚", "订婚", "离婚", "怀孕", "生孩子", "买房", "买车", "毕业", "入学", "分手"),
    "milestone": ("生日", "纪念日", "周年", "里程碑", "满月", "首次亮相", "首发"),
}

_MAJOR_LABELS = {
    "release": "发布/上线",
    "data": "数据/迁移",
    "decision": "决定/合同",
    "health": "健康/生死",
    "career": "职业变动",
    "life": "人生大事",
    "milestone": "里程碑",
}

# 超长文本只扫前 N 字符，避免病态输入拖慢（纯函数也要防 DoS 式调用）
_MAJOR_SCAN_LIMIT = 200_000


def is_major_event(text: str) -> dict:
    """判定一段文本是否属于「重大事情」。

    语义
    ----
    用关键词信号识别值得单独落盘的事（发布/上线、删库/迁移、决定/合同、
    确诊/生死、离职/入职、搬家/结婚、生日/纪念日 等）。
    返回：
      - major  : bool，是否重大
      - kind   : 命中的类别 slug（release/data/decision/health/career/life/milestone）；
                 未命中时为空串 ""
      - reason : 人话说明（命中了哪类、哪几个词）

    多类同时命中时：命中词数多的胜出；数量相同取在文本中出现更靠前的类。

    边界
    ----
    - None / 非字符串 / 空串 / 纯空白 → major=False，kind=""，不抛。
    - 超长文本只扫前 200000 字符（避免病态输入）。
    - 纯函数：无 I/O、无时间依赖。
    """
    if not isinstance(text, str):
        return {"major": False, "kind": "", "reason": "文本为空或非字符串，不判定为重大事件"}
    body = text[:_MAJOR_SCAN_LIMIT]
    if not body.strip():
        return {"major": False, "kind": "", "reason": "文本为空，不判定为重大事件"}

    best_kind = ""
    best_hits = []
    best_first = None
    for kind, words in _MAJOR_SIGNALS.items():
        hits = []
        first = None
        for w in words:
            pos = body.find(w)
            if pos >= 0:
                hits.append(w)
                if first is None or pos < first:
                    first = pos
        if not hits:
            continue
        # 选「命中更多」的类；并列时取首次出现更靠前的
        if (len(hits) > len(best_hits)
                or (len(hits) == len(best_hits) and best_first is not None
                    and first is not None and first < best_first)):
            best_kind, best_hits, best_first = kind, hits, first

    if not best_kind:
        return {"major": False, "kind": "", "reason": "未命中任何重大事件信号词"}

    reason = (
        f"命中「{_MAJOR_LABELS[best_kind]}」类信号："
        + "、".join(best_hits[:5])
    )
    return {"major": True, "kind": best_kind, "reason": reason}


# ---------------------------------------------------------------- 情绪波动

# 「稍大波动」的强度跳变门限（固定语义，用户要求：波动稍大就落盘）
EMOTION_DELTA = 0.4


def emotion_spike(*, valence: float = 0.0, arousal: float = 0.0,
                  intensity: float = 0.0, prev_intensity: float = 0.0,
                  threshold: float = 0.6) -> dict:
    """判定这次情绪是否属于「稍大的波动」。

    语义
    ----
    规则（任一成立即为 spike）：
      1. intensity >= threshold（默认 0.6）
      2. |intensity - prev_intensity| >= 0.4（骤起或骤落，固定门限 EMOTION_DELTA）
    负面情绪已经算进 intensity（强度本身反映"有多重"），所以 valence/arousal
    只用来在 reason 里补充方向说明，**不改变判定**。

    返回：
      - spike  : bool
      - reason : 人话说明（触发了哪条、强度/变化多少、正负面）

    边界
    ----
    - 任一参数 None/非数值/NaN/inf → 按 0 处理（不抛）。
    - intensity / prev_intensity / threshold 兼容 0-1 与 0-100 两种口径，统一后钳到 [0,1]。
    - 负数 → 0。
    - 纯函数：无 I/O、无时间依赖。
    """
    it = _norm_pct(intensity)
    pi = _norm_pct(prev_intensity)
    thr = _norm_pct(threshold)
    it = 0.0 if it is None else it
    pi = 0.0 if pi is None else pi
    thr = 0.6 if thr is None else thr

    v = _num(valence, 0.0)
    polarity = "负面" if v < 0 else ("正面" if v > 0 else "中性")
    delta = abs(it - pi)

    hit_level = it >= thr
    hit_delta = delta >= EMOTION_DELTA
    spike = hit_level or hit_delta

    if hit_level and hit_delta:
        reason = (f"强度 {it:.2f} ≥ 阈值 {thr:.2f}，且较上次变化 {delta:.2f} "
                  f"≥ {EMOTION_DELTA:.2f}（{polarity}情绪）")
    elif hit_level:
        reason = f"强度 {it:.2f} ≥ 阈值 {thr:.2f}（{polarity}情绪）"
    elif hit_delta:
        reason = (f"强度较上次变化 {delta:.2f} ≥ {EMOTION_DELTA:.2f}"
                  f"（{pi:.2f}→{it:.2f}，{polarity}情绪）")
    else:
        reason = (f"强度 {it:.2f} < 阈值 {thr:.2f} 且变化 {delta:.2f} < "
                  f"{EMOTION_DELTA:.2f}，波动不大")

    return {"spike": spike, "reason": reason}


# ---------------------------------------------------------------- 今日活动归纳

_HIGHLIGHT_LIMIT = 6      # 高光最多几条
_HIGHLIGHT_TEXT_MAX = 60  # 每条高光正文最多多少字（超出截断加省略号）
_PROJECT_LIMIT = 12       # 项目名最多几个

# 「项目」类 tag 的识别前缀（tag 形如 project:灵枢 / 项目:灵枢）
_PROJ_PREFIXES = ("project:", "project/", "项目:", "项目/", "proj:", "工程:")
# 「项目」类 tag 的后缀（tag 形如 灵枢项目 / lingshu-project）
_PROJ_SUFFIXES = ("项目", "-project", "_project")

_WS = re.compile(r"\s+")


def _tag_list(tags) -> list:
    """把 tags 归一成干净的字符串列表（支持 list/tuple/单个字符串；其余返回 []）。"""
    if isinstance(tags, str):
        raw = [tags]
    elif isinstance(tags, (list, tuple)):
        raw = list(tags)
    else:
        return []
    out = []
    for t in raw:
        if not isinstance(t, str):
            continue
        s = t.strip().lstrip("#").strip()
        if s:
            out.append(s)
    return out


def _project_name(tag: str) -> str:
    """从单个 tag 里抠出项目名；不是项目类 tag 返回 ""。"""
    low = tag.lower()
    for p in _PROJ_PREFIXES:
        if low.startswith(p):
            return tag[len(p):].strip()
    for suf in _PROJ_SUFFIXES:
        if low.endswith(suf) and len(tag) > len(suf):
            return tag[:len(tag) - len(suf)].strip()
    return ""


def _short_text(text: str) -> str:
    """压平空白并截断到 _HIGHLIGHT_TEXT_MAX。"""
    s = _WS.sub(" ", text).strip()
    if len(s) > _HIGHLIGHT_TEXT_MAX:
        s = s[:_HIGHLIGHT_TEXT_MAX].rstrip() + "…"
    return s


def activity_summary(mems: list) -> dict:
    """从一批记忆里归纳「今天做了什么」（纯读，不调任何写盘库）。

    语义
    ----
    返回：
      - count      : int，有效记忆条数（只数 dict 条目，非 dict 的垃圾项跳过）
      - kinds      : dict，kind → 条数（kind 缺失/非字符串记为 "unknown"，故各项之和 = count）
      - highlights : list[str]，按 importance 从高到低取前 ≤6 条正文摘要
                     （去重、压平换行、每条 ≤60 字；importance 相同按原始顺序）
      - projects   : list[str]，从 tags 里识别的项目名（project:灵枢 / 灵枢项目 等），
                     去重保序，最多 12 个

    边界
    ----
    - mems 为 None / 非 list/tuple（如 dict、str、int）→ 返回全零结果，不抛。
    - 单条不是 dict → 跳过（不计入 count）。
    - text 非字符串 / 空 → 不进 highlights；tags 坏 → 忽略。
    - importance 非数值 → 当 0.0。
    - 纯函数：只读传入的 dict，无 I/O、无时间依赖。
    """
    empty = {"count": 0, "kinds": {}, "highlights": [], "projects": []}
    if not isinstance(mems, (list, tuple)):
        return empty

    count = 0
    kinds = {}
    scored = []          # (importance, index, short_text)
    projects = []
    seen_proj = set()

    for idx, m in enumerate(mems):
        if not isinstance(m, dict):
            continue
        count += 1

        kind = m.get("kind")
        if isinstance(kind, str) and kind.strip():
            k = kind.strip()
        else:
            k = "unknown"
        kinds[k] = kinds.get(k, 0) + 1

        text = m.get("text")
        if isinstance(text, str) and text.strip():
            scored.append((_num(m.get("importance"), 0.0), idx, _short_text(text)))

        for tag in _tag_list(m.get("tags")):
            name = _project_name(tag)
            if name and name not in seen_proj:
                seen_proj.add(name)
                projects.append(name)

    scored.sort(key=lambda x: (-x[0], x[1]))
    highlights = []
    seen_text = set()
    for _imp, _idx, txt in scored:
        if not txt or txt in seen_text:
            continue
        seen_text.add(txt)
        highlights.append(txt)
        if len(highlights) >= _HIGHLIGHT_LIMIT:
            break

    return {
        "count": count,
        "kinds": kinds,
        "highlights": highlights,
        "projects": projects[:_PROJECT_LIMIT],
    }
