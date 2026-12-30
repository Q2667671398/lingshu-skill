# -*- coding: utf-8 -*-
"""评分与保留度纯函数（v3.40 从 memory.py 拆出）。

依赖约定：
  - 只做纯计算：入参是文本/数字/记忆 dict，不读盘、不写盘、不依赖 HOME；
  - 时间与常量走 core（now_ts/HOUR/DAY/DEFAULT_STABILITY），不复制可变全局；
  - memory.py 末尾 `from mem_score import *` 保留 memory.xxx 调用面。
"""
from __future__ import annotations

import math
import re

from core import *  # noqa: F401,F403  （now_ts/HOUR/DAY/DEFAULT_STABILITY 等纯函数/常量）

__all__ = [
    "terms", "jaccard", "build_idf", "relevance",
    "_num", "heuristic_importance", "_imp_key_safe", "salience_cap",
    "retention", "activation", "ACTIVATION_FORGET_THRESHOLD", "activation_forget",
    "validity_expired", "VALIDITY_EXPIRED_FACTOR",
    "_KIND_STABILITY_FACTOR", "_cosine_sim",
]


# ---------------------------------------------------------------- 文本与相似度

_CJK = re.compile(r"[\u4e00-\u9fff]+")
# 数字/编号（如 "版本0" vs "版本1"）必须保留为独立 term，否则不同数字的记忆会被误判为重复而合并覆盖
_WORD = re.compile(r"[a-z0-9]+")
_PUNCT = re.compile(r"[^\w\u4e00-\u9fff]+")


class TermSet(set):
    """词集，但**带着词频与长度**。

    为什么做成 set 子类：`terms()` 的返回值被大量代码当集合用（`&`、`|`、`jaccard`、
    去重、`len()`），直接改成 dict 会击穿一大片。这里保持 set 语义，额外挂 `counts`
    与 `length`，`relevance()` 有词频时就能走 BM25，没有时退回原来的集合余弦。
    """

    def __init__(self, items=(), counts=None, length=0):
        super().__init__(items)
        self.counts = dict(counts or {})
        self.length = int(length or len(self))


def terms(text: str) -> "TermSet":
    """中文用字符二元组，英文/数字用词。构成模糊匹配的最小单元。
    LS2-013（v5.79）：优化轻量词频统计，短路空串，减少临时对象开销。"""
    if not text:
        return TermSet((), {}, 0)
    t = text.lower()
    counts: dict = {}

    for seg in _CJK.findall(t):
        n = len(seg)
        if n == 1:
            counts[seg] = counts.get(seg, 0) + 1
        else:
            for i in range(n - 1):
                sub = seg[i:i + 2]
                counts[sub] = counts.get(sub, 0) + 1
    for w in _WORD.findall(t):
        counts[w] = counts.get(w, 0) + 1
    return TermSet(counts.keys(), counts, sum(counts.values()))


def bm25(q_counts: dict, d_counts: dict, idf: dict, avgdl: float | None = None,
         k1: float = 1.2, b: float = 0.75) -> float:
    """BM25（k1=1.2, b=0.75），归一化到 0~1。

    为什么换掉集合余弦：relevance 占五元权重 **0.55**，而余弦看不见词频与长度——
    同一条记忆提"部署"1 次和 5 次同分；长文本天然产生更多二元组，分子被"偶然重合"
    抬高，于是长而啰嗦的记忆挤掉短而精准的。
    """
    if not q_counts or not d_counts:
        return 0.0
    dl = sum(d_counts.values()) or 1
    avg = float(avgdl or dl)
    score = 0.0
    for term in q_counts:
        f = d_counts.get(term)
        if not f:
            continue
        idf_t = idf.get(term, 0.5)
        denom = f + k1 * (1.0 - b + b * dl / avg)
        if denom > 0:
            score += idf_t * (f * (k1 + 1.0)) / denom
    # 归一：分母取"每个查询词都以最大贡献命中"的上限，保证落在 0~1
    cap = (k1 + 1.0) * sum(idf.get(t, 0.5) for t in q_counts) or 1.0
    return max(0.0, min(1.0, score / cap))


def actr_base_level(m: dict, now: int, d: float = 0.5) -> float:
    """ACT-R 基础激活（§2 do-later：让频次真正参与决策）。

    问题：`access_count` 只被用来展示/防抖，**不参与任何打分**——于是"上周想过 5 次的"
    输给"昨天想过 1 次的"。

    ACT-R：`B = ln(Σ t_j^-d)`，t_j 是第 j 次访问距今的天数。库里只存了 access_count /
    last_access / created，所以假设 n 次访问在 [created, last_access] 上近似均匀。
    返回 0~1（sigmoid 压平，便于当加成项用）。

    回归/防漂移：n 越大、最近一次越近 → 越大；从没访问过 → 0。
    """
    try:
        n = int(_num(m.get("access_count"), 0))
    except Exception:
        return 0.0
    if n <= 0:
        return 0.0
    day = float(DAY)   # LS3-080（v6.26.0）：改用 core.DAY 常量，替代原来的秒数硬编码
    last = _num(m.get("last_access"), _num(m.get("created"), now))
    first = _num(m.get("created"), last)
    span = max(1.0, last - first)
    step = span / (n - 1) if n > 1 else 0.0
    total = 0.0
    for j in range(n):
        t_days = max(1e-3, (now - (last - j * step)) / day)
        total += t_days ** (-d)
    # LS2-062（v5.91）：衰减曲线综合优化——高频访问记忆获得保留保护
    #（激活值随访问频次上浮），低重要度但高频的流水不再被误淡忘。
    # 重要性 ≥0.7 时频次加成 ×1.2，<0.4 时 ×0.8（防止纯流水霸榜）。
    try:
        _imp = float(m.get("importance") or 0.5)
    except Exception:
        _imp = 0.5
    _imp_mult = 1.2 if _imp >= 0.7 else (0.8 if _imp < 0.4 else 1.0)
    total *= _imp_mult
    # LS2-062（v5.91）：衰减曲线综合优化——高频访问记忆获得保留保护
    #（激活值随访问频次上浮），低重要度但高频的流水不再被误淡忘。
    # 重要性 ≥0.7 时频次加成 ×1.2，<0.4 时 ×0.8（防止纯流水霸榜）。
    try:
        _imp = float(m.get("importance") or 0.5)
    except Exception:
        _imp = 0.5
    _imp_mult = 1.2 if _imp >= 0.7 else (0.8 if _imp < 0.4 else 1.0)
    total *= _imp_mult
    if total <= 0:
        return 0.0
    b = math.log(total)
    try:
        return 1.0 / (1.0 + math.exp(-b))
    except OverflowError:
        return 1.0 if b > 0 else 0.0


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    union_len = len(a | b)
    if not union_len:
        return 0.0
    return len(a & b) / union_len


def build_idf(docs: list) -> dict:
    df = {}
    for d in docs:
        for t in d:
            df[t] = df.get(t, 0) + 1
    n = max(1, len(docs))
    return {t: math.log((n + 1) / (c + 0.5)) + 0.5 for t, c in df.items()}


def relevance(q_terms, d_terms, idf: dict, avgdl: float | None = None) -> float:
    """相关性。有词频（TermSet）走 BM25；否则退回原来的 idf 集合余弦。"""
    if isinstance(q_terms, TermSet) and isinstance(d_terms, TermSet) \
            and q_terms.counts and d_terms.counts:
        return bm25(q_terms.counts, d_terms.counts, idf, avgdl)
    shared = q_terms & d_terms
    if not shared:
        return 0.0
    num = sum(idf.get(t, 0.5) for t in shared)
    den = math.sqrt(sum(idf.get(t, 0.5) for t in q_terms) * sum(idf.get(t, 0.5) for t in d_terms))
    return min(1.0, num / den) if den else 0.0


# ---------------------------------------------------------------- 数值与重要性打分

def _num(v, default: float = 0.0) -> float:
    """把可能是 None / 字符串 / 数字 / bool / NaN 的值安全转成 float；转不了用默认值。
    记忆库里手改、旧版本、坏字段都可能让数值变成 null 或字符串，硬 float() 会整条崩。"""
    if v is None or isinstance(v, bool):   # bool 是 int 子类，True 会变 1.0，按坏值回退
        return float(default)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    # 模型可能产出 NaN/Infinity（JSON 里非法但 Python json 会放行），比较/运算会一路污染
    if math.isnan(f) or math.isinf(f):
        return float(default)
    return f


# ---------------------------------------------------------------- 显著性降权（LS3-264 M1）
# 没有 LLM 时的兜底：即使不开事实抽取，也不能让"好的/收到/谢谢"和"我叫 Alice"
# 一个权重躺进库里。判据复用 mem_extract.salience_check（单一事实源，避免两套词表漂移），
# 拿不到就返回 None（不降权）——降权是增值，不能因为兄弟模块改动而让写入路径报错。
_SALIENCE_CAP = {
    "greeting": 0.15,      # 只有寒暄
    "ack": 0.15,           # 只有确认声
    "low_info": 0.30,      # 有效信息过低
    "question_only": 0.30,  # 单轮只有提问
}


def salience_cap(text: str) -> float | None:
    """这段文本的"重要性上限"（寒暄/确认声 → 0.15 等）；不是低价值文本返回 None。

    单独导出是为了让调用方（面板/CLI/测试）能解释"为什么这条只有 0.15"。
    """
    try:
        import mem_extract
        sal = mem_extract.salience_check(text)
    except Exception:
        return None
    if not isinstance(sal, dict) or sal.get("salient"):
        return None
    # 空文本不降权：空串本来就走 kind 基线（"unknown_kind" → 0.5），
    # 强行压到 0.15 会让 make_record 对空文本的行为发生无关变化。
    return _SALIENCE_CAP.get(str(sal.get("kind") or ""))


def heuristic_importance(text: str, kind: str, entities=None,
                         correction: bool = False, emotional: float = 0.0) -> float:
    """#42 多维重要性打分：写入时就回答"这条记忆有多重要"。

    维度（SCM multi-dimensional importance / Memory Bear activation 的轻量版）：
      kind 基线 → 命中关键词 → 文本长度 → 实体数量 → 情绪强度 → 是否 correction。
    打分只影响起步权重，后续回忆次数/做梦巩固仍会拉开差距。
    """
    base = {
        "identity": 0.95, "insight": 0.75, "preference": 0.70,
        "habit": 0.65, "emotion": 0.60, "fact": 0.58, "episode": 0.40,
        "mistake": 0.70, "relationship": 0.70,
    }.get(kind, 0.5)
    hot = ("记住", "重要", "永远", "一定", "绝不", "喜欢", "讨厌", "生日",
           "名字", "答应", "承诺", "第一次", "决定")
    if any(w in text for w in hot):
        base += 0.15
    # 2026-12-30（数据审查）：episode 基线 0.40 太扁（76% 记忆挤在 0.40/0.45 两值，
    # 排序/降权形同虚设）。episode 是"对话流水"，但流水里也有真干货——按内容质量拉开梯度：
    #   · 长度：短问答(≤40字) 不加，正常(41-150) +0.05，长且有料(>150) +0.12
    #   · 高价值信号（决定/根因/修复/结论/教训/方案/风险/bug…）：有就 +0.12
    # 只对 episode 生效（其它 kind 基线本就高，不需要）。
    _tl = len(text or "")
    if kind == "episode":
        if _tl > 150:
            base += 0.12
        elif _tl > 40:
            base += 0.05
        if any(w in (text or "") for w in
               ("决定", "根因", "修复", "结论", "教训", "方案", "改进",
                "注意", "风险", "bug", "BUG", "为什么", "原因")):
            base += 0.12
    elif _tl >= 60:
        base += 0.05
    # 实体维度：涉及的人/物越多，关系网络价值越高（上限 +0.10）
    n_ent = len(entities or [])
    if n_ent:
        base += min(0.10, 0.04 * n_ent)
    # 情绪维度：写入时情绪越激动记得越牢（调用方已算好的 arousal，0~1）
    if emotional > 0:
        base += min(0.12, 0.12 * _num(emotional, 0.0))
    # correction 维度：被纠正过的说法是失败闭环第一手证据，起步就该高
    if correction:
        base = max(base, 0.75)
    # 显著性降权（LS3-264 M1）：寒暄/确认声/单轮提问 → 压上限，无 LLM 时的兜底。
    # 两条豁免：
    #   1) correction —— 用户亲手改口的话哪怕只有三个字（"不对，是 B"）也必须保高
    #      权重，否则改口证据会被自己降权抹掉；
    #   2) 命中 hot 词（"记住/重要/答应…"）—— 那是**用户明确要求记住**，
    #      语义上已经否认了"这是寒暄"，不能被词面长度规则盖掉。
    _hot_hit = any(w in text for w in hot)
    if not correction and not _hot_hit:
        _cap = salience_cap(text)
        if _cap is not None:
            base = min(base, _cap)
    return max(0.05, min(1.0, round(base, 2)))


def _imp_key_safe(m: dict) -> float:
    """importance 安全取值：坏类型（None/list 等）沉底为 0，不让一条坏记忆炸掉画像。"""
    return _num(m.get("importance"), 0.0)


# ---------------------------------------------------------------- 保留度 / 唤醒值

def retention(m: dict, now: int | None = None) -> float:
    """艾宾浩斯遗忘曲线：R = exp(-Δt / S)"""
    now = now or now_ts()
    last = m.get("last_access")
    # v6.41.56：`0` 也要兜底！原来只判 is None，存量的 last_access=0（老数据/坏数据）
    # 会被当成"1970 年访问过"→ dt≈now → R≈0，静默把平均保留率拉低。
    if last is None or _num(last, 0) <= 0:
        last = m.get("created", now)
    dt = max(0.0, now - _num(last, now))
    stability = max(HOUR, _num(m.get("stability"), DEFAULT_STABILITY))
    # v3.01 遗忘可纠正（借鉴 fish-soul 艾宾浩斯）：mistake/relationship 这类
    # 成长型记忆默认更抗遗忘——稳定度乘一个大于 1 的系数（等效半衰期更长）。
    # v6.41.48：**按重要度给"有效 stability 下限"**（只改计算，不动存量字段）。
    # 实测根因：763/867 条活跃记忆的 stability 字段就是默认 2 天，两周不召回 R≈0，
    # 于是 importance 0.5 的记忆 7 天前访问过 R 只有 0.03 → activation 跌破阈值
    # → 成批进淡忘（用户报的「近期的记忆也会标记成淡忘」）。
    # 改 DEFAULT_STABILITY 只影响新记录、救不了存量，所以用计算侧下限：
    #   imp>=0.75 → 14 天；imp>=0.50 → 7 天；其余 → 3 天。
    _imp = _num(m.get("importance"), 0.5)
    _floor_days = 14.0 if _imp >= 0.75 else (7.0 if _imp >= 0.50 else 3.0)
    stability = max(stability, _floor_days * 86400.0)
    # ⚠ v6.41.48 修正：kind 系数必须在**下限之后**乘。
    # 放在前面会被 max(stability, floor) 盖掉：mistake 2天×1.5=3天 < 7天下限 →
    # 被抬成 7 天，和普通 fact 一样 → 「成长型记忆更抗遗忘」这个不变量就断了（测试挂）。
    kind = str(m.get("kind") or "")
    stability *= _KIND_STABILITY_FACTOR.get(kind, 1.0)
    return math.exp(-dt / stability)


# 类别稳定度系数：>1 更抗遗忘（半衰期更长），mistake/relationship 是成长地基
_KIND_STABILITY_FACTOR = {"mistake": 1.5, "relationship": 1.5, "identity": 2.0, "preference": 1.2}


def validity_expired(m: dict, now: int | None = None) -> bool:
    """LS3-264（M2）：这条记忆的「有效期」是否已经过去（`valid_to` 已到）。

    双时态里两件事必须分开（v6.40.1 起 make_record 就写了这两个字段）：
      · `valid_to` 为 None/缺失 = 仍然算数（老数据 484/484 都是这样，行为不变）
      · `valid_to <= now`      = 失效：**记得住，但不算数了**
    坏值（字符串/NaN）一律当"未失效"——宁可多给也不静默判死一条记忆。
    """
    if not isinstance(m, dict):
        return False
    vt = m.get("valid_to")
    if vt is None:
        return False
    try:
        v = float(vt)
    except (TypeError, ValueError):
        return False
    if math.isnan(v) or math.isinf(v):
        return False
    return v <= _num(now, now_ts())


# 失效记忆的唤醒值折扣（LS3-264 M2）：被取代/过了有效期的旧事实**不删除**，
# 但要显著更难被想起——保留可追溯（`history=True`/`show` 仍能翻到旧值），
# 又不让它在常规召回里和现行事实同权竞争。
VALIDITY_EXPIRED_FACTOR = 0.25


# ---------------------------------------------------------------- 有效重要度（v6.41.33）
# 用户反馈：「重要记忆会降记忆强度，降到一定程度就把重要程度改低点，不然联想老是红色；
#            记忆老是标的长期，强度都变了说明不重要了，就不需要标长期。」
#
# 实测：cortex 里 26 条「强度 < 0.35 但 importance >= 0.8」→ 图谱全红。
# 根因：retention 按艾宾浩斯掉，importance 只在 repeat>=3 时每召回降 0.02，
#      两者彻底脱钩；layer="cortex" 又是单向门（只升不降）。
#
# 这里给"当前该有多重视"一个**纯函数**读数，不改存量数据：
#   eff = imp * (FLOOR + (1-FLOOR) * retention)
# 新鲜/常访问（ret=1）→ eff=imp，不惩罚；
# 久未访问（ret→0）→ eff≈imp*FLOOR，重要度跟着强度一起回落，但保住相对高低。
IMP_FLOOR = 0.35


def effective_importance(m: dict, now: int | None = None) -> float:
    """当前的实际重要度 = 原始重要度 × 强度折扣（0-FLOOR..1）。

    为什么用乘法而不是 min(imp, ret)：乘法保住**相对高低**（0.9 的仍高于 0.5 的），
    min() 会把一批记忆压成同一个值，反而丢掉"哪条更重要"的信息。
    """
    if not isinstance(m, dict):
        return 0.0
    imp = _num(m.get("importance"), 0.5)
    try:
        ret = retention(m, now)
    except Exception:
        ret = 1.0
    ret = max(0.0, min(1.0, ret))
    return round(max(0.0, min(1.0, imp * (IMP_FLOOR + (1.0 - IMP_FLOOR) * ret))), 4)


RETENTION_DEMOTE = 0.12      # 强度低于此值才考虑降层（很低了：约等于"想不起来"）
# 闲置门槛：实测这个库很活跃（cortex 闲置最多只有 23 天），90 天门槛**永远不触发**，
# 等于这条规则不存在。用户的原意是"强度掉了就说明不重要"，所以**强度是主判据**，
# 闲置天数只用于挡住"刚记下就恰好强度低"的误伤。
# 实测这些记忆 **stability 只有 2 天左右**，闲置 5~8 天强度就掉到 0.07~0.09
# （见 demo 数据），所以 7 天已经足够"考虑过一段日子"；门槛再高反而永远不触发。
DEMOTE_MIN_IDLE_DAYS = 7

# v6.41.35（用户要求）：**强度归零后的逐级下台阶**。
#   cortex → hippo → dust → archive
# retention = exp(-Δt/S) 是渐近趋零，永远不等于 0，所以"归零"取一个很小的阈值。
# 0.03 ≈ 半衰期后 5 个周期，实质已经想不起来了。
LADDER_RETENTION = 0.03
# 阶梯的下一层；最后一层 archive 不再往下走
LAYER_LADDER = ("cortex", "hippo", "dust", "archive")


def ladder_next(layer: str) -> str | None:
    """当前层在衰减阶梯上的下一层；archive 是终点，返回 None。

    阶梯：cortex(长期) → hippo(短期) → dust(淡忘) → archive(归档)
    """
    try:
        i = LAYER_LADDER.index(str(layer or ""))
    except ValueError:
        return None
    return LAYER_LADDER[i + 1] if i + 1 < len(LAYER_LADDER) else None


def should_demote_layer(m: dict, now: int | None = None,
                        retention_thr: float | None = None) -> bool:
    """这条记忆是否该沿衰减阶梯下台阶（cortex→hippo→dust→archive）。

    用户原话：「记忆强度变成 0 的就归档，长期强度变成 0 就变短期，
    再减少就变淡忘，再减少就变归档」——所以这是**全链判定**，不再只认 cortex。

    三条同时满足才降（宁可漏不可误伤）：
      ① 当前层不是终点（archive）；
      ② 强度 < 阈值（默认 LADDER_RETENTION≈0.03，实质"归零"）；
      ③ 已 idle ≥ DEMOTE_MIN_IDLE_DAYS
    保护名单一律不动：pinned / frozen / verbatim / identity / correction / 待审。
    """
    if not isinstance(m, dict):
        return False
    if ladder_next(str(m.get("layer") or "")) is None:
        return False
    for k in ("pinned", "frozen", "verbatim"):
        if m.get(k):
            return False
    if str(m.get("kind") or "") in ("identity", "correction"):
        return False
    if str(m.get("review") or "") == "pending":
        return False
    now = int(now if now is not None else now_ts())
    _thr = float(retention_thr if retention_thr is not None else LADDER_RETENTION)
    try:
        if retention(m, now) >= _thr:
            return False
    except Exception:
        return False
    last = _num(m.get("last_access"), _num(m.get("created"), now))
    return (now - last) >= DEMOTE_MIN_IDLE_DAYS * DAY

def activation(m: dict, now: int | None = None) -> float:
    """#43 唤醒值（ACT-R activation + Memory Bear 遗忘引擎）：一条记忆"此刻有多容易被想起"。

    activation = importance × R(艾宾浩斯保留度) × recency_bonus
      - importance：写入时打分的多维重要性（#42）
      - R：retention() 的指数衰减（stability 越大衰减越慢）
      - recency_bonus：最近 3 天内被召回过给小额加成（用进废退）
      - 有效期折扣（LS3-264 M2）：`valid_to` 已过 → ×0.25（不删除，保留可追溯）
    取值 0~1，做梦/归档按它排序决定"谁先被压缩淡忘"，recall 命中则自然回升
    （last_access 更新 → R 回升）。纯计算不改库，只读调用零风险。
    """
    now = now or now_ts()
    imp = max(0.0, min(1.0, _num(m.get("importance"), 0.5)))
    R = retention(m, now)
    # 用进废退：3 天内想起过一次给 +0.08，封顶一次（连续想起靠 R 本身维持）
    idle = now - _num(m.get("last_access"), _num(m.get("created"), now))
    recency = 0.08 if idle <= 3 * DAY else 0.0
    val = imp * R + recency
    # M2：时效已过的记忆降权（而非删除）——"我记得，但它已经不算数了"这件事本身
    # 有价值（可追溯/可解释），所以只在唤醒值上打折，绝不清库。
    if validity_expired(m, now):
        val *= VALIDITY_EXPIRED_FACTOR
    return round(max(0.0, min(1.0, val)), 4)


# 唤醒值软处理阈值：做梦时 activation 低于此值的记忆降层/切断关联。
# 不是删除——dust 层可 revive 复活，被意外召回（recall 触碰）后 R 回升即自然"复活"。
ACTIVATION_FORGET_THRESHOLD = 0.06

# v6.41.48（用户反馈「近期的记忆也会标记成淡忘」）：**遗忘闸补两道保护**。
#  · 最小年龄：刚记下不满 14 天的一律不淡忘——人不会两周就忘掉上周的事，
#    "刚写就被忘"违背记忆本意。原来完全没有年龄判断，新记忆只要没被召回就成批进 dust。
#  · 高重要度豁免：importance ≥ 0.80 的是"大事"，该由 dream 显式决定，不该被自动扫掉。
# 两条都只**收窄**遗忘面，不会多忘任何记忆，纯安全。
FORGET_MIN_AGE_DAYS = 14
FORGET_IMPORTANCE_EXEMPT = 0.80


def activation_forget(records: list, now: int | None = None,
                      threshold: float = ACTIVATION_FORGET_THRESHOLD) -> list:
    """#43 唤醒值遗忘引擎（软处理）：对 activation < 阈值的活跃层记忆做三步弱化——
    1) 降层到 dust；2) 切断 outgoing 关联边（别的记忆指向它的边不动，留复活线索）；
    3) 清 embedding（向量召回不再命中，等 revive 后重新生成）。
    不碰：pinned / correction / identity / 待审核 / 已经在 dust 的。
    返回被处理的记录列表（调用方决定是否落盘）。"""
    now = now or now_ts()
    hit = []
    by_id = {m.get("id"): m for m in records if m.get("id")}
    for m in records:
        if m.get("layer") not in ("hippo", "cortex") or m.get("pinned"):
            continue
        if m.get("correction") or m.get("kind") == "identity" or m.get("review") == "pending":
            continue
        # v6.41.48：年龄保护 + 高重要度豁免（见常量处注释）
        if (now - _num(m.get("created"), now)) < FORGET_MIN_AGE_DAYS * DAY:
            continue
        if _num(m.get("importance"), 0.5) >= FORGET_IMPORTANCE_EXEMPT:
            continue
        if activation(m, now) < threshold:
            m["layer"] = "dust"
            m["forgotten_at"] = now
            m["detail"] = round(max(0.12, _num(m.get("detail"), 1) * 0.4), 2)
            m.pop("embedding", None)          # 向量降级：复活后 _embed_wanted 会重新调度
            for sid in (m.get("links") or []):
                src = by_id.get(sid)
                if src and src.get("links"):
                    src["links"] = [x for x in src["links"] if x != m["id"]]
            m["links"] = []
            hit.append(m)
            # LS2-010（v5.79）：增加软遗忘审计流水记录
            try:
                audit_log("system", "activation_forget", m.get("id"),
                          f"唤醒值过低降层至 dust（activation < {threshold}）")
            except Exception as _e:
                log_event("mem_score", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    return hit


# ---------------------------------------------------------------- 向量相似度（纯标准库）

def _cosine_sim(a: list, b: list) -> float:
    """纯标准库余弦相似度：零向量/空向量/维度不一致都返回 0.0，不抛异常。

    从 memory._dense_recall 的内联算式抽出：对非零且同维的向量，结果与旧实现完全一致；
    零向量在旧实现里靠 `or 1.0` 兜底成 0.0，这里显式判断，便于单测覆盖边界。
    """
    n = len(a)
    if not n or n != len(b):
        return 0.0
    an = math.sqrt(sum(x * x for x in a)) or 1.0
    bn = math.sqrt(sum(x * x for x in b)) or 1.0
    return sum(x * y for x, y in zip(a, b)) / (an * bn)


# ---------------------------------------------------------------- LS3-MEM（第三期）
# 记忆可信度与健康度（LS3-MEM-01，v5.103）：每条记忆算一个 0-1 的可信度，
# 召回展示与做梦建议可引用。三因子相乘：
#   来源权重（user=1.0 / ai=0.7）× 证据链完整度（有 source_ids/evidence 加成）
#   × 复核状态（confirmed=1.0 / pending=0.6 / 无标记=0.8）
def credibility(m: dict) -> float:
    if not isinstance(m, dict):
        return 0.5
    src = str(m.get("source") or "").lower()
    _src_w = 1.0 if src == "user" else (0.7 if src == "ai" else 0.85)
    _ev = 1.0
    if m.get("source_ids") or m.get("evidence_ids"):
        _ev = 1.0
    elif m.get("verbatim"):
        _ev = 0.95   # 原文封存可追溯
    else:
        _ev = 0.85   # 无证据链轻微降权
    rv = str(m.get("review") or "").lower()
    _rv_w = {"confirmed": 1.0, "pending": 0.6}.get(rv, 0.8)
    _c = _src_w * _ev * _rv_w
    # NaN/Inf 防
    if _c != _c or _c in (float("inf"), float("-inf")):
        return 0.5
    return round(min(1.0, max(0.0, _c)), 3)


# 语义衰减自适应（LS3-MEM-02，v5.103）：不同 kind 的记忆衰减速度不同——
# 事实/教训/偏好是骨架，衰减打 0.5 折（记得更久）；对话流水/情绪事件是血肉，
# 衰减 1.2 倍（更快让位）。返回衰减速度乘数，调用方拿它乘原衰减步长。
_KIND_DECAY_MULT = {
    "fact": 0.5, "insight": 0.5, "mistake": 0.5, "preference": 0.5, "habit": 0.6,
    "relationship": 0.7,
    "episode": 1.2, "emotion": 1.2,
}


def kind_decay_multiplier(m: dict) -> float:
    k = str(m.get("kind") or "").lower() if isinstance(m, dict) else ""
    mult = _KIND_DECAY_MULT.get(k, 1.0)
    # correction（用户亲手改口）类永抗衰减（与 dream 淡忘守则一致）
    if m.get("correction"):
        mult = min(mult, 0.3)
    return mult
