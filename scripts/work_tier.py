# -*- coding: utf-8 -*-
"""灵枢 · 工作模式档位（T1–T6）——借鉴 SUPER AI OS 六挡运行规范 V2.2 / 统一工程规范 V2.3。

## 借鉴了什么
- 六挡命名与语义：T1 快速执行 / T2 专业执行 / T3 专家分析 / T4 深度攻坚 /
  T5 深度交付 / T6 项目编排（对外名，内部别名不展示）
- AUTO 算法：`SCALE_SCORE = F1+F3+F6+F7`（0–11）→ 映射到档位；
  风险地板 `FLOOR_TIER`（跨系统/不可逆/多次失败 → T4，高影响 → T5）；
  `RECOMMENDED = max(FLOOR, SCALE)`；用户语气不降地板
- 档位与权限正交、按档位裁剪的完整、证据优先、能力诚实

## 灵枢怎样落地（轻量，不搬整套工作包/Schema）
- **不是**搬 9 个角色/断言冻结/工作包编排（那需要独立的执行引擎），
  只把「六挡档位」作为**工作模式的执行深度指示**写进注入，
  并在 T4+ 时提示 AI **先问用户要不要按这个档位干**。
- config `work_tier`：`auto`（默认，自动判档）或固定 `T1`..`T6`；
  面板设置里可调，「工作模式」含义不变（work/human/auto 是情绪隔离维度，
  档位是执行深度维度，两者正交）。
"""
from __future__ import annotations

import re

TIERS = ["T1", "T2", "T3", "T4", "T5", "T6"]

# 对外名称与最低执行要求（来自 V2.3 表）
TIER_INFO = {
    "T1": {"name": "快速执行", "require": "直接处理、快速自检、至少一条适用断言",
           "ask": False},
    "T2": {"name": "专业执行", "require": "简要计划→执行→基础验证",
           "ask": False},
    "T3": {"name": "专家分析", "require": "问题建模→多方案/假设比较→反证→结论",
           "ask": False},
    "T4": {"name": "深度攻坚", "require": "影响分析→分阶段执行→异常/边界验证→恢复评估（再深一层+自检）",
           "ask": True},
    "T5": {"name": "深度交付", "require": "深度计划→团队并行→独立复核→安全/风险审查→完整证据包",
           "ask": True},
    "T6": {"name": "项目编排", "require": "工作包依赖图→接口契约→分包并行→分包验收→集成验收",
           "ask": True},
}


# ---------------------------------------------------------------- 深度推演（v6.41.70）
# 用户提供《深度推演提示词 v2》，取其骨架嵌进 T3+ 档位。要点是「内部充分、输出精炼」：
# 想得深但说得多就是废话，所以这块只约束**推理方式**，同时明确压输出长度。
_DEEP_REASON = [
    "## 深度推演（仅 T3+，内部做足、输出精炼）",
    "- **先问一句**：如果我的第一反应就是错的，真正的问题可能是什么？",
    "- **重定义问题**：一句话说清真正要解决的是什么；识别目标、约束、评价标准，"
    "别急着给方案。",
    "- **分清四类**：【事实】【明确假设】【推测】【未知】——不把猜测写成事实；"
    "关键未知先说明影响，最多问 3 个最关键的澄清问题，不凭空补设定。",
    "- **拆隐藏前提**：题面里默认成立但没被证明的前提要挑出来。反问：前提错了呢？"
    "条件/时间/资源变了呢？对方理解和我不同呢？短期有效长期反噬呢？最顺利的情况根本"
    "不发生呢？",
    "- **主动找反证**：找反例、矛盾、隐藏代价、执行断点、失败路径，而不是只找支持自己"
    "的证据。重要结论追问：依据是什么？证据够不够？有没有别的解释？验证成本最低的办法？",
    "- **多立场审视**：受益者 / 承担风险者 / 执行者 / 决策者 / 外部旁观者 / 未来的自己。",
    "- **反发散（硬约束）**：推演必须改变结论才有价值；禁止「假如套假如」、重复观点、"
    "堆无意义分支。分支只留能改变结论的（正常走向 / 意外走向 / 最坏情况 / 最易被忽略）。",
]

# 紧凑版（水位紧张时用）：同样七条原则，压成 4 行，约 300 字符
_DEEP_REASON_COMPACT = [
    "## 深度推演（内部做足、输出精炼）",
    "- 先问：我的第一反应若错了，真正的问题是什么？重定义问题、目标、约束、评价标准。",
    "- 分清【事实】【假设】【推测】【未知】；挑出未被证明的隐藏前提，主动找反例、"
    "隐藏代价、执行断点、长期反噬。",
    "- 只留能改变结论的分支（正常/意外/最坏/最易忽略），禁止「假如套假如」和凑分支。",
    "- 结论带前提与置信度；末尾给最少、最具体、可执行的验证动作。",
]

# T4+：在推演基础上再加交付纪律
_DEEP_DELIVER = [
    "## 交付纪律（T4+）",
    "- 每个分支写清：触发条件、后果、早期信号。",
    "- 方案比较：推荐方案 + 至少一个备选，比收益/代价/风险/可逆性。",
    "- 最终结论必须带**前提条件与置信程度**；发现矛盾/盲区/不可验证处要明确写出来。",
    "- 结尾给**最少、最具体、最易执行**的下一步验证动作（不是「建议进一步测试」这种空话）。",
    "- 做不到的验证直接标 BLOCKED，不伪造结果。",
    "- **输出长度**：默认精炼，不重复、不凑字数；用户明确要完整思考过程时才展开。",
]

# v6.41.74（用户要求）：T4 起「想得更深一层」——比 T3 多一轮自检与复盘，
# 但仍是一个人干，不上团队。差异化的点：既要推演，还要**证明自己没走偏**。
_DEEP_DEEPER = [
    "## 再深一层（T4+：多一轮自检，不只停在推演）",
    "- **二阶推演**：对上面每个候选方案，再问「这个方案失败的最可能方式是什么」，"
    "为最可能的失败点写出可观测的早期信号和止损动作。",
    "- **自检清单**：给出结论前，逐条自查——① 有没有把【推测】当【事实】；"
    "② 关键假设是否写出来并被验证/标注；③ 有没有只找支持证据而漏掉反例。",
    "- **隐藏成本**：估算这次改动的时间/风险/影响面，明说哪些是「这次不做、留待以后」的取舍。",
    "- **可回滚**：不可逆步骤必须给回滚/恢复路径；做不到就标 BLOCKED，不硬上。",
]

# v6.41.74（用户要求）：T5–T6「团队模式」——不是自己一个人死磕，
# 而是把任务拆开并行、分派、汇合、复核。T6 再加编排与接口契约。
_TEAM_MODE = [
    "## 团队模式（T5+：拆开并行，别一个人死磕）",
    "- **先分工**：把任务拆成 2–5 个**互相独立**的子任务，明确每个子任务的产出物与验收标准；"
    "有依赖关系的用「谁先谁后」标清楚。",
    "- **并行执行**：能并行的子任务同时推进（用子代理/并行工具），互不阻塞；"
    "不能并行的说明为什么。",
    "- **统一收口**：所有子任务结果由你**汇总复核**——交叉验证彼此结论、检查冲突、"
    "统一口径后再交付，不要把几份半成品直接拼给用户。",
    "- **证据留痕**：每个子任务的关键结论都要有来源（文件/命令输出/测试），"
    "汇总时标出哪些已验证、哪些仍是假设。",
]

_TEAM_MODE_T6 = [
    "## 项目编排（T6：多工作包接口契约）",
    "- 先画**工作包依赖图**：每个包做什么、依赖谁、交付什么接口。",
    "- **接口契约先行**：包与包之间的数据结构/函数签名先定下来，再各自实现。",
    "- **分包验收 + 集成验收**：每个包单独验，全部合起来再整体验一次集成。",
]

# v6.41.75（用户要求）：T6 不只是开团队——思考要比 T4 的「再深一层」**更深一档**。
# T4 是「推演 + 自检 + 回滚」；T6 升到「系统级、多轮迭代、反事实」。
_DEEP_DEEPER_T6 = [
    "## 深度再深一层（T6：比 T4 更深，系统级推演）",
    "- **反事实推演**：把关键假设逐个反转（如果它不成立会怎样），看结论是否仍然成立；"
    "不成立的地方就是需要先验证的高风险点。",
    "- **多轮迭代**：第一轮先出草稿方案 → 自己挑毛病（哪里最脆弱）→ 第二轮修正；"
    "至少走两轮，别拿到第一个想法就交。",
    "- **系统性影响**：跨模块/跨工作包的连锁反应——依赖方、下游、时间尺度上的后续影响；"
    "列出「改了这个，还会波及什么」。",
    "- **不确定性显式化**：给出置信程度；写清「哪一步错了会推翻整个结论」，"
    "以及对应的探针/验证动作。",
    "- **风险矩阵**：概率 × 影响，排出优先级；把「现在必须处理」和「可留待观察」分开。",
]

# T6 紧凑版（水位紧张时用，一行概括上面五点）
_DEEP_DEEPER_T6_COMPACT = (
    "- T6 思考再深一档（比 T4 更深）：反事实推演（假设反转）、至少两轮迭代自挑毛病再改、"
    "跨包连锁影响、置信度+「哪步错会推翻结论」、风险矩阵（概率×影响）排优先级。")


# 2026-12-31（用户要求「加模糊/发散思考」）：与「深度推演」正交——
# 深度是**收敛**（越问越窄、逼近唯一解）；发散是**先扩后收**（先想宽，再挑值得验证的）。
# 触发：需求模糊/多解、或用户要"头脑风暴/有没有别的可能"。全档可挂，风险高时自动收敛。
_DIVERGENT = [
    "## 模糊/发散思考（先扩后收，别一上来就锁死一个方案）",
    "- **先重述**：把真正要解决的问题用一句话重写，标出哪些是模糊/多解之处。",
    "- **故意想宽**：列 6–8 个**反常识**角度——①类比（别的领域怎么解）②反向（如果反过来做）"
    "③极端（放大/缩小 10 倍）④换视角（用户/维护者/攻击者/三年后的自己）⑤跨领域借用"
    "⑥拆解重组（把问题拆成零件重拼）⑦忽略约束（先假设没有限制）⑧最笨的办法。",
    "- **每个角度一句话**：这可能改变什么？值不值得深挖。",
    "- **收敛**：从上面挑 2–3 个最值得验证的，给最小验证动作（怎么花最少代价试一下）。",
    "- **标清楚**：哪些是已验证、哪些还是猜测；发散不是拍脑袋，是提出可验证的假设。",
]
_DIVERGENT_COMPACT = (
    "- 发散：先重述→列 6-8 个反常识角度→挑 2-3 个给最小验证→标猜测。")

# 2026-12-31（用户要求「深度思考加一条：先调研再答」）：遇到时效/具体事实/数字/版本/API/
# 「最新」或用户要来源时，先检索再答，而不是凭记忆猜。方案来自 Anthropic think-tool + RAG 检索纪律。
_RESEARCH_FIRST = [
    "## 先调研再答（涉及时效/事实/数字/版本/API/「最新」或用户要来源时）",
    "- **何时先查**：具体事实、数字、版本号、API 用法、「最新/现在/多少钱/支持吗」、用户明确要来源"
    "——先检索；纯推理/主观/已有上下文能答的，不查（别为查而查）。",
    "- **查什么**：把问题拆成 2–4 个独立子查询（实体+属性、英文原名、官方术语），先广后窄。"
    "本机可用 `brain.py web search \"词\"`（Bing，零依赖）。",
    "- **怎么综合**：先列「检索到的关键事实（带来源）」→ 交叉比对是否冲突 → 冲突时取最新/权威并注明"
    "→ 再给结论；把**检索事实**和**我的推断**分开写。",
    "- **标来源**：结论后附 来源标题 + URL。",
    "- **查不到就明说**：「公开检索未找到可靠来源」，不编造；标为未知或请用户补充。",
]
_RESEARCH_FIRST_COMPACT = (
    "- 先调研再答：涉时效/事实/数字/版本/API/最新→先 `brain.py web search`(2-4 子查询)"
    "→列带来源事实→再结论；查不到明说不编。")

def tier_enabled(cfg: dict | None = None) -> bool:
    """档位功能总开关（config `tier_enabled`，默认开）。

    用户 2026-12-23 要求：面板设置里能整体关掉档位；关了就完全不介入
    （不注入档位说明、不询问、不影响执行）。
    """
    try:
        if cfg is None:
            import core
            cfg = core.load_config() or {}
        v = (cfg or {}).get("tier_enabled")
        if v is None:
            return True          # 未配置 = 开
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() not in ("0", "false", "no", "off", "")
    except Exception:
        return True


def _idx(t: str) -> int:
    return TIERS.index(t) if t in TIERS else 0


def map_scale(score: int) -> str:
    """SCALE_SCORE(0–11) → 档位（V2.3 阈值：0-1 T1 / 2-3 T2 / 4-5 T3 / 6-7 T4 / 8-9 T5 / 10-11 T6）。"""
    if 0 <= score <= 1:
        return "T1"
    if 2 <= score <= 3:
        return "T2"
    if 4 <= score <= 5:
        return "T3"
    if 6 <= score <= 7:
        return "T4"
    if 8 <= score <= 9:
        return "T5"
    if score >= 10:
        return "T6"
    raise ValueError("SCALE_SCORE must be in [0,11]")


def calc_tier(f: dict, extra: dict | None = None) -> dict:
    """AUTO 档位计算（**逐条对齐** SUPER AI OS 的 tier_score.py `calculate()`）。

    特征（F1–F8，与规范一致）：
      F1 需求模糊/多解 0–3     F2 跨仓/跨系统 bool     F3 多文件/多模块 0–3
      F4 需外部检索 bool       F5 不可逆操作 bool      F6 需判断/取舍 0–2
      F7 验证强度 0–3          F8 已失败次数 0–N
    extra: {high_impact, compound_high_risk, t6_gate}
    返回 {FLOOR_TIER, SCALE_SCORE, SCALE_TIER, RECOMMENDED_TIER, reasons, score_model}
    """
    f = f or {}
    for k, lo, hi in [("F1", 0, 3), ("F3", 0, 3), ("F6", 0, 2), ("F7", 0, 3), ("F8", 0, None)]:
        v = f.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or v < lo or (hi is not None and v > hi):
            raise ValueError("%s must be integer in valid range" % k)
    for k in ("F2", "F4", "F5"):
        if not isinstance(f.get(k), bool):
            raise ValueError("%s must be boolean" % k)

    score = f["F1"] + f["F3"] + f["F6"] + f["F7"]
    if score > 11:
        raise ValueError("SCALE_SCORE exceeds 11")
    scale = map_scale(score)
    reasons = []
    if f["F6"] == 2 and _idx(scale) < _idx("T3"):
        scale = "T3"
        reasons.append("F6=2 判断地板把 SCALE_TIER 抬到 T3")
    if scale == "T6":
        gate = (extra or {}).get("t6_gate") or {}
        ok = (gate.get("work_packages", 0) >= 3 and gate.get("written_interfaces") is True
              and gate.get("independent_acceptance") is True
              and gate.get("non_conflicting_pairs", 0) >= 2)
        if not ok:
            scale = "T5"
            reasons.append("T6 门槛未满足，SCALE_TIER 封顶 T5")

    floor = "T1"
    if f["F2"]:
        floor = "T4"
        reasons.append("F2 跨系统地板 T4")
    if f["F5"]:
        floor = "T4"
        reasons.append("F5 不可逆操作地板 T4")
    if f["F8"] >= 2:
        floor = "T4"
        reasons.append("F8 多次失败地板 T4：需换路线 + 强化验证")
    if (extra or {}).get("high_impact") is True or (extra or {}).get("compound_high_risk") is True:
        floor = "T5"
        reasons.append("高影响/复合高风险地板 T5")

    recommended = max((floor, scale), key=_idx)
    if not reasons:
        reasons.append("未触发风险地板")
    return {"FLOOR_TIER": floor, "SCALE_SCORE": score, "SCALE_TIER": scale,
            "RECOMMENDED_TIER": recommended, "score_model": "floor_plus_scale_v2.3",
            "reasons": reasons}


# ---------------------------------------------------------------- 自适应（关键词启发式）
# 升/降强度信号（V2.3「用户语气与挡位对齐」）
_RAISE_RE = r"(务必仔细|上线|正式发布|生产环境|审计|不能出错|完整交付|深入排查)"
_LOWER_RE = r"(快点|大概|先给草稿|简洁点|粗略|先别废话)"
_PRODUCTION_RE = r"(生产环境|上线|正式发布|删库|不可逆)"

_SIGNALS = [
    # (关键词组, 特征增量)
    (r"(上线|发布|生产环境|正式发布|审计|不能出错|务必仔细|完整交付|深入排查)", "raise"),
    (r"(快点|大概|先给草稿|简洁点|粗略|先别废话)", "lower"),
    (r"(回滚|不可逆|删库|迁移|强推|覆盖写|rm -rf|reset --hard)", "irreversible"),
    (r"(跨仓|跨系统|多模块|多文件|重构|架构|批量改)", "multi"),
    # BUG-04 修复（v6.41.63）：裸词「失败/报错」不再触发——正常叙述里也常带
    # 这两个词（"上次失败了这次重试"≠反复失败）。只有**反复语义**才触发：
    # 反复词（又/还是/连续/多次/一直/试了N次）+ 同小句内失败词，或反复词独立出现。
    (r"((又|还是|连续|多次|一直|试了.{0,4}次)[^，。；！？\n]{0,12}?(失败|报错|挂了?|不行|修不好))|反复|修不好|试了.{0,4}次", "failed"),
    (r"(选型|权衡|取舍|方案|为什么|调研|对比)", "judge"),
]

# v6.41.70：judge 词（方案/为什么/对比…）太日常，光凭它抬档会把闲聊也判成 T3/T4。
# 只有在**同时出现确凿工程信号**（对象是代码/系统/数据/发布）时才算真·判断取舍。
_JUDGE_HARD_RE = (
    r"(代码|函数|接口|api|架构|数据库|sql|部署|上线|发布|迁移|重构|性能|并发|缓存"
    r"|安全|权限|数据|脚本|模块|系统|集群|容器|docker|k8s|日志|报错|bug|服务)"
)


def auto_tier_from_query(query: str) -> dict:
    """从任务描述做**轻量启发式**判档（给 AUTO 模式用，不追求完整 F1–F8 抽取）。

    说明：完整的 F1–F8 需要 AI 自己读规范后给分；这里只给一个可复现的初判，
    让注入里能写「建议档位」。AI 可在 T4+ 时问用户是否按此档执行。
    """
    q = str(query or "")
    f = {"F1": 0, "F2": False, "F3": 0, "F4": False, "F5": False,
         "F6": 0, "F7": 1, "F8": 0}
    extra = {"high_impact": False, "compound_high_risk": False}
    low_signal = False
    if re.search(_SIGNALS[0][0], q):
        f["F7"] = min(3, f["F7"] + 2)
    if re.search(_SIGNALS[1][0], q):
        low_signal = True
    if re.search(_SIGNALS[2][0], q):
        f["F5"] = True
    if re.search(_SIGNALS[3][0], q):
        f["F3"] = min(3, f["F3"] + 2)
    if re.search(_SIGNALS[4][0], q):
        f["F8"] = 2
    # v6.41.70：judge 信号需搭配确凿工程词，否则「周末去哪对比一下」也会抬档
    if re.search(_SIGNALS[5][0], q) and re.search(_JUDGE_HARD_RE, q, re.I):
        f["F6"] = min(2, f["F6"] + 1)
    # 2026-12-31：明确要"发散/头脑风暴/别的可能/还有没有别的方案"→ 需求模糊多解（F1），
    # 至少提到 T3，让发散思考提示词能挂上。这类请求本来就是"别锁死一个方案"。
    if re.search(r"(头脑风暴|发散|别的可能|其他可能|还有没有别|换个思路|多个方案|多种思路|"
                 r"有啥思路|有哪些方案|想想还有什么|跳出|脑洞)", q):
        # F1=3（明确多解探索）→ 加 F7 基底 1 = 4 → T3，发散提示词才挂得上
        f["F1"] = max(f["F1"], 3)
    r = calc_tier(f, extra)
    raise_signal = bool(re.search(_RAISE_RE, q))
    low_signal = bool(re.search(_LOWER_RE, q))
    base = r["RECOMMENDED_TIER"]

    if raise_signal and not low_signal:
        # V2.3：升强度语气 → 实际执行档位**至少 T4**；涉及生产/高影响 → 至少 T5
        floor_r = "T5" if re.search(_PRODUCTION_RE, q) else "T4"
        t = TIERS[max(_idx(base), _idx(floor_r))]
        if t != base:
            r = dict(r, ADJUSTED_TIER=t,
                     INTENT_ADJUSTMENT="升强度语气→至少 %s" % floor_r)
    elif low_signal and raise_signal:
        # V2.3：同时出现升/降信号 → 采用更高要求，并建议向用户简短澄清
        t = TIERS[max(_idx(base), _idx("T4"))]
        r = dict(r, ADJUSTED_TIER=t,
                 INTENT_ADJUSTMENT="升/降信号同时出现→取高者，建议向用户澄清")
    elif low_signal and base in ("T2", "T3"):
        # 降强度语气最多降 1 档，但不得低于风险地板
        t = TIERS[max(0, _idx(base) - 1)]
        if _idx(t) < _idx(r["FLOOR_TIER"]):
            t = r["FLOOR_TIER"]
        r = dict(r, ADJUSTED_TIER=t, INTENT_ADJUSTMENT="低强度语气，最多降1档")
    return r


# ---------------------------------------------------------------- 解析当前档位
def resolve_tier(query: str = "",
                 features: dict | None = None,
                 extra: dict | None = None) -> dict:
    """当前档位：config `work_tier`（auto / T1..T6）→ 返回档位详情。

    · 固定档位：直接用它（用户明确指定优先于语气推断）
    · auto：有 features 用 calc_tier；否则用 auto_tier_from_query(query)
    """
    try:
        import core
        cfg = core.load_config() or {}
    except Exception:
        cfg = {}
    # v6.41.63：总开关。关掉就完全不介入（返回空 tier，调用方据此不注入）
    if not tier_enabled(cfg):
        return {"tier": "", "source": "disabled", "name": "已关闭",
                "require": "", "ask_user": False, "reasons": ["档位功能已关闭"],
                "floor": "", "scale": "", "score": 0, "enabled": False}
    want = str(cfg.get("work_tier") or "auto").strip()
    if want.upper() in TIERS:
        t = want.upper()
        return {"tier": t, "source": "fixed",
                "name": TIER_INFO[t]["name"], "require": TIER_INFO[t]["require"],
                "ask_user": TIER_INFO[t]["ask"], "reasons": ["用户固定档位 %s" % t],
                "floor": "T1", "scale": t, "score": 0}
    d = calc_tier(features, extra) if features else auto_tier_from_query(query)
    # 语气调整后的实际档位优先（ADJUSTED_TIER 只在语气信号命中时才有）
    t = d.get("ADJUSTED_TIER") or d.get("RECOMMENDED_TIER") or "T1"
    _enabled = True
    return {"tier": t, "source": "auto", "name": TIER_INFO[t]["name"],
            "require": TIER_INFO[t]["require"], "ask_user": TIER_INFO[t]["ask"],
            "reasons": d.get("reasons") or [], "floor": d.get("FLOOR_TIER"),
            "scale": d.get("SCALE_TIER"), "score": d.get("SCALE_SCORE"),
            "enabled": True}


def tier_brief(query: str = "", compact: bool = False) -> str:
    """注入用的一段档位说明（简短）。

    compact=True（水位紧张时的 lazy/minimal 档）：深度推演只给 4 行紧凑版，
    避免不可丢段撑爆 char_budget（实测完整版 T5 约 1004 字符）。
    """
    d = resolve_tier(query)
    t = d["tier"]
    name = d["name"]
    lines = ["## 工作档位（%s %s，来源=%s）" % (t, name, d["source"]),
             "- 最低要求：%s。" % d["require"]]
    if d["source"] == "auto":
        lines.append("- 档位由任务复杂度/风险自动判定（参考：%s）。" % "；".join(d["reasons"][:3]))
    if d.get("ask_user"):
        lines.append("- **先问用户是否按 %s 档位执行**（深度档会多花时间/验证）；用户同意后再展开。" % t)
    else:
        lines.append("- 可直接按此档位执行，不必询问。")
    # V2.3 边界：档位只定"执行深度"，不改"权限"；证据要求随档位提高
    lines.append("- 档位只决定执行深度与验证强度，**不改变权限**：不可逆/高影响操作仍须用户明确确认。")
    if _idx(t) >= _idx("T3"):
        lines.append("- 关键结论须有证据（文件/命令输出/测试）；未验证的标 assumption，不得当事实。")
    if _idx(t) >= _idx("T4"):
        lines.append("- 缺能力/做不了的验证要明说并标 BLOCKED，不得伪造结果；交付列出未通过项与恢复路径。")
    # v6.41.70：深度推演（借鉴《深度推演提示词 v2》）。只挂在 T3+，轻档不背这段。
    # 总开关 deep_reason_enabled 默认开；关掉则退回纯档位说明。
    try:
        import core as _c
        _cfg = _c.load_config() or {}
        _dr_on = _cfg.get("deep_reason_enabled")
        _dr_on = True if _dr_on is None else (
            _dr_on if isinstance(_dr_on, bool)
            else str(_dr_on).strip().lower() not in ("0", "false", "no", "off", ""))
    except Exception:
        _dr_on = True
    if _dr_on and _idx(t) >= _idx("T3"):
        lines.append("")
        if compact:
            lines.extend(_DEEP_REASON_COMPACT)
        else:
            lines.extend(_DEEP_REASON)
            if _idx(t) >= _idx("T4"):
                lines.extend(_DEEP_DELIVER)
    # v6.41.74：T4+ 再深一层（多一轮自检/二阶推演），T5–T6 开团队模式。
    # 这两块也受 deep_reason_enabled 总开关控制（关掉就只留纯档位说明）。
    if _dr_on and _idx(t) >= _idx("T4"):
        lines.append("")
        if compact:
            lines.append("## 再深一层（T4+）")
            lines.append("- 每个方案再问「最可能怎么失败」+ 早期信号 + 止损；给出前自查"
                         "「有没有把推测当事实、关键假设写没写、有没有漏反例」；不可逆步骤给回滚路径。")
        else:
            lines.extend(_DEEP_DEEPER)
    if _dr_on and _idx(t) >= _idx("T5"):
        lines.append("")
        if compact:
            lines.append("## 团队模式（T5+）")
            lines.append("- 拆 2–5 个独立子任务并行做，各自定产出与验收；结果由你汇总复核、"
                         "交叉验证后再交付；关键结论留来源。")
        else:
            lines.extend(_TEAM_MODE)
        if _idx(t) >= _idx("T6"):
            if not compact:
                lines.extend(_TEAM_MODE_T6)
            else:
                lines.append("- T6 额外：先画工作包依赖图、接口契约先行、分包验收+集成验收。")
    # v6.41.75：T6 思考要比 T4 再深一档（用户要求：不只是开团队，还要有更深的深度思考）
    if _dr_on and _idx(t) >= _idx("T6"):
        lines.append("")
        if compact:
            lines.append("## 深度再深一层（T6）")
            lines.append(_DEEP_DEEPER_T6_COMPACT)
        else:
            lines.extend(_DEEP_DEEPER_T6)
    # 2026-12-31：先调研再答（全档可用，独立开关 research_first_enabled，默认开）。
    # 触发是"条件性"的——提示词告诉模型什么时候该查，而不是强迫每次都查。
    try:
        import core as _c2
        _cfg2 = _c2.load_config() or {}
        _rf = _cfg2.get("research_first_enabled")
        _rf_on = True if _rf is None else (
            _rf if isinstance(_rf, bool)
            else str(_rf).strip().lower() not in ("0", "false", "no", "off", ""))
    except Exception:
        _rf_on = True
    if _rf_on and _idx(t) >= _idx("T2"):
        lines.append("")
        lines.append(_RESEARCH_FIRST_COMPACT if compact else "\n".join(_RESEARCH_FIRST))
    # 2026-12-31：模糊/发散思考（独立开关 divergent_enabled，默认开）。
    # 只在"需求模糊/多解"或 T3+ 时挂，轻档默认不挂（避免简单任务也发散）。
    try:
        import core as _c3
        _cfg3 = _c3.load_config() or {}
        _dv = _cfg3.get("divergent_enabled")
        _dv_on = True if _dv is None else (
            _dv if isinstance(_dv, bool)
            else str(_dv).strip().lower() not in ("0", "false", "no", "off", ""))
    except Exception:
        _dv_on = True
    if _dv_on and _idx(t) >= _idx("T3"):
        lines.append("")
        if compact:
            lines.append("## 模糊/发散思考")
            lines.append(_DIVERGENT_COMPACT)
        else:
            lines.extend(_DIVERGENT)
    return "\n".join(lines)
