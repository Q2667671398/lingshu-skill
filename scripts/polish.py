# -*- coding: utf-8 -*-
"""灵枢 · 口语化打磨（去 AI 味）——借鉴 dsh-fish-soul 的 `deAi` / `stripModelTags`。

背景（用户 2026-12-26 反馈）：
  灵枢有 `style_check` 能**度量**风格跑没跑偏，却没有**发出前改写**的能力；
  fish-soul 的 `deAi()` 会在聊天回复发出前删掉 markdown、AI 自称、客服腔、
  动作描写、首先其次……这是「像人」的关键一环，补上。

用法：
    python scripts/brain.py humanize "作为AI，综上所述，**希望以上对你有帮助**"
    → ""

也可以被别的模块 import：`from polish import de_ai`
"""
from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------- 模型模板标签
_MODEL_TAG_NAMES = ("think", "thinking", "reasoning", "analysis", "thought",
                    "tool_call", "tool_response", "function_call", "function_response",
                    "function", "parameter", "json", "round", "goal_round")
# v6.41.73：所有 `[^>]*` 都限长且不跨 `<`——否则大量未闭合 `<think` 会 O(n²) 回溯
_TAG_BLOCK_RE = re.compile(
    r"<(" + "|".join(_MODEL_TAG_NAMES) + r")[^<>]{0,400}>[\s\S]*?</\1[^<>]{0,40}>", re.I)
_TAG_OPEN_THINK_RE = re.compile(
    r"<(?:think|thinking|reasoning)[^<>]{0,400}>[\s\S]*$", re.I)
_TAG_STRAY_RE = re.compile(
    r"</?(?:" + "|".join(_MODEL_TAG_NAMES) + r")[^<>]{0,400}>", re.I)
_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|>\n]{1,40}\|>")


def strip_model_tags(text: str) -> tuple[str, bool]:
    """剥掉漏进正文的模型模板标签（<think> / <tool_response> / <|im_end|> 等）。

    成对块整块删；未闭合的 <think> 到结尾整段丢（全是没写完的思考）；
    落单标签只删标签本身，正文留着。返回 (text, changed)。
    """
    raw = str(text or "")
    t = raw
    # v6.41.73 修：非贪婪对同名嵌套只能剥最内层配对块，外层开标签会残留。
    # 改「逐层剥最内层」——反复删掉**不含任何开标签的**最内层成对块，直到不再变化。
    # v6.41.73 修 ReDoS：原 `[^>]*` 遇到大量未闭合 `<think` 会每个起点都扫到串尾
    # → O(n²)。`[^<>]{0,400}` 不跨 `<`，起点立刻失败 → 线性。
    _INNER_BLOCK = re.compile(
        r"<(" + "|".join(_MODEL_TAG_NAMES) + r")[^<>]{0,400}>"
        r"(?:(?!</?\1)[\s\S])*?"          # 内部不含同名开/闭标签 = 最内层
        r"</\1[^<>]{0,40}>", re.I)
    for _ in range(200):
        nxt = _INNER_BLOCK.sub("", t)
        if nxt == t:
            break
        t = nxt
    t = _TAG_OPEN_THINK_RE.sub("", t)
    t = _TAG_STRAY_RE.sub("", t)
    t = _SPECIAL_TOKEN_RE.sub("", t)
    had = t != raw
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    t = re.sub(r"^[ \t]+$", "", t, flags=re.M).strip()
    return t, had


# ---------------------------------------------------------------- AI 腔短语
# v6.41.73 修：AI 自称只在「自己陈述」时删；被引号/引述动词包着的是**别人说的话**，
# 删了会把句子切碎（审计实测：骗子会说「作为AI客服」来骗你 → 骗子会说「）。
# 用引号/引述动词做前置守卫，命中就跳过这一段匹配。
_QUOTE_GUARD = re.compile(
    r"(?:说|讲|喊|问|答道|写道|提到|表示|称|听|怕|担心|怀疑|以为|觉得|当真|假装|当|嫌|觉着|笑)[^，。,.!！?？\n]{0,6}$"
    r"|[\"「『“'‘]$")


def _guarded_sub(rx: re.Pattern, repl: str, text: str) -> tuple[str, bool]:
    """对 rx 逐处匹配，但匹配点前面若是引号/引述语境则跳过。"""
    out = []
    last = 0
    changed = False
    for m in rx.finditer(text):
        pre = text[max(0, m.start() - 12):m.start()]
        if _QUOTE_GUARD.search(pre):
            continue
        out.append(text[last:m.start()])
        out.append(repl)
        last = m.end()
        changed = True
    if not changed:
        return text, False
    out.append(text[last:])
    return "".join(out), True


_AI_PHRASES: list[tuple[re.Pattern, str]] = [
    # 「作为 AI / 身为人工智能」自称
    (re.compile(r"(?:作为|身为)(?:一个|一名|一款)?\s*(?:AI|ai|人工智能|语言模型|大模型|AI\s*助手|智能助手|虚拟助手|聊天机器人)[^，。,.!！?？\n]*[，,]?\s*"), "AI 自称"),
    # 「我是 AI」——v6.41.73 改为**前置语境守卫**（原 lookbehind 移植走样，
    # 「你怀疑过我是AI」被误删成「你怀疑过」）。现由 _guarded_sub 判断引用/引述语境。
    (re.compile(r"我(?:只)?是(?:一个|一名|一款|个)?\s*(?:AI|ai|人工智能|语言模型|大模型|AI\s*助手|智能助手|聊天机器人)"
                r"(?!\s*(?:吗|嘛|么|？|\?|的话))[^，。,.!！?？\n]*[，,。.!！]?\s*"), "AI 自称"),
    (re.compile(r"(?:希望|但愿)(?:以上|这些|我的)?(?:回答|内容|建议|信息|解释)?(?:能|可以)?(?:对你|对您)?有(?:所)?帮助[^。！!\n]*[。！!～~]?"), "客套收尾"),
    (re.compile(r"(?:如果|若)(?:你|您)(?:还)?有(?:任何|其他|别的)?(?:问题|疑问|需要)[^。！!\n]*[。！!～~]?"), "客套收尾"),
    (re.compile(r"(?:综上所述|总而言之|总的来说|总结一下|简而言之)[，,：:]?\s*"), "总结腔"),
    (re.compile(r"(?:请注意|需要注意的是|值得注意的是)[，,：:]\s*"), "说明书腔"),
    (re.compile(r"^[ \t]*(?:好问题|问得好|这是(?:一个|个)(?:很|非常)?好(?:的)?问题)[！!，,。.～~]*[ \t]*", re.M), "客服腔"),
    (re.compile(r"我(?:完全|非常|很)?(?:能够|能|可以)?理解你(?:现在)?的(?:感受|心情)[，,。！!]?\s*"), "客服腔"),
    (re.compile(r"(?:接下来|下面)?让我们(?:一起)?(?:来)?(?:看看|看一下|聊聊|分析一下|深入(?:探讨|了解)?)[^，。！？!?：:\n]{0,15}[：:，,。！!]\s*"), "起手铺垫"),
    (re.compile(r"^[ \t]*(?:以下是|下面是)[^，。！？!?\n]{0,20}[：:][ \t]*", re.M), "起手铺垫"),
    (re.compile(r"(?:有(?:任何|什么|其他|别的)?(?:问题|疑问|需要)(?:的话)?[，,]?\s*)?欢迎随时[^。！!\n]*[。！!～~]?"), "客套收尾"),
    (re.compile(r"有(?:任何|什么|其他|别的)?(?:问题|疑问|需要)(?:的话)?[，,]?\s*(?:随时|尽管)(?:找我|告诉我|问我|联系我|跟我说)[^。！!\n]*[。！!～~]?"), "客套收尾"),
]

# 括号 / 星号里的动作神态描写（"（揉了揉眼睛）" "（笑）" 这种短括号不动）
_ACTION_HEAD = re.compile(
    r"^(?:她|鱼|小鱼)?(?:轻轻|微微|默默|悄悄|偷偷|慢慢|缓缓|小声地?|低声|歪|眨|揉|摸|拍|笑|叹|挠|托|抱|蹭|戳|探|翻|撇|嘟|鼓|眯|伸|扭|撅|捂|捏|晃|摇|点了点|点点|低下|抬起|抬头|低头|转身|转过|凑|靠|躺|趴|打了个|打个|吐了吐|吐吐|咬|舔|皱|瞪|红着|脸红|脸一红|耳朵|尾巴|双手|一边|眼睛|眼神|声音|嘴角|嘟囔|嘀咕|扶额|捂脸|叉腰|耸肩|摊手|托腮)")
_PAREN_RE = re.compile(r"[（(]([^（）()\n]{1,40})[）)]")
_STAR_RE = re.compile(r"(?<![*\w])\*([^*\n]{1,40})\*(?![*\w])")


def _looks_like_action(inner: str) -> bool:
    s = str(inner or "").strip()
    han = len(re.findall(r"[\u4e00-\u9fff]", s))
    if han < 4 or han < len(s) * 0.7:
        return False
    return bool(_ACTION_HEAD.match(s)) or (bool(re.search(r"[了着]", s)) and not re.search(r"[我你]", s))


_ORDINAL_RE = re.compile(r"(?:^|[。！？!?\n，,]\s*)(首先|其次|然后|再次|最后|第一|第二|第三)[，,、：:]\s*")


def _strip_markdown(t: str) -> tuple[str, bool]:
    before = t
    t = re.sub(r"```[^\n]*\n([\s\S]*?)```", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s+", "", t, flags=re.M)
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", t)
    t = re.sub(r"__([^_\n]+)__", r"\1", t)
    t = re.sub(r"^\s*>\s?", "", t, flags=re.M)
    t = re.sub(r"^\s*[-*•]\s+", "", t, flags=re.M)
    t = re.sub(r"^\s*\d{1,2}[.、)]\s+", "", t, flags=re.M)
    # 链接留 URL，只去 markdown 壳
    t = re.sub(r"(?<!!)\[([^\]\n]+)\]\((https?://[^)\s]+)\)",
               lambda m: m.group(2) if m.group(1).strip() == m.group(2) else "%s %s" % (m.group(1), m.group(2)), t)
    t = re.sub(r"^\s*\|?\s*:?-{3,}.*$", "", t, flags=re.M)
    t = re.sub(r"^\s*\|(.+)\|\s*$",
               lambda m: "，".join(c.strip() for c in m.group(1).split("|") if c.strip()), t, flags=re.M)
    t = re.sub(r"`([^`\n]+)`", r"\1", t)
    return t, t != before


def de_ai(text: str, max_chars: int = 0, extra: list[str] | None = None) -> dict:
    """去 AI 味：只改写 / 删 / 截短，不撤回。返回 {text, changes}。

    整段都是套话 / AI 自称 → 返回空字符串（调用方当成「不回」）。
    max_chars>0 时超长按段落到句末截断（0 = 不截）。
    """
    changes: list[str] = []
    t = str(text or "")
    # ① 模型标签兜底
    t, had_tag = strip_model_tags(t)
    if had_tag:
        changes.append("模型标签")
    # ② markdown
    t, md = _strip_markdown(t)
    # v6.41.73 修：** 不配对时上面只处理成对的，单个/半个 ** 会漏进正文 → 清掉残渣
    if "**" in t:
        t = t.replace("**", "")
        md = True
    if md:
        changes.append("markdown")
    # ③ 动作描写
    nxt = _PAREN_RE.sub(lambda m: "" if _looks_like_action(m.group(1)) else m.group(0), t)
    nxt2 = _STAR_RE.sub(lambda m: "" if _looks_like_action(m.group(1)) else m.group(1), nxt)
    if nxt2 != t:
        if re.sub(r"\*([^*\n]+)\*", r"\1", t) != nxt2:
            changes.append("动作描写")
        else:
            changes.append("markdown")
        t = nxt2
    # ④ AI 腔短语（AI 自称两条走引用守卫，其余直接删）
    for rx, label in _AI_PHRASES:
        if label == "AI 自称":
            nxt, ch = _guarded_sub(rx, "", t)
        else:
            nxt = rx.sub("", t)
            ch = nxt != t
        if ch:
            if label not in changes:
                changes.append(label)
            t = nxt
    # ⑤ 自定义：对齐 JS 原版——`/…/flags` 才当正则，其余按字面；
    # 传进来的是 str 时当单个条目，别逐字符迭代（审计实测 abcabc 被删成 cc）。
    # v6.41.73 修：对齐 JS 原版 `Array.isArray(extra) ? extra : []` —— 传 str 直接忽略
    _extra = extra if isinstance(extra, (list, tuple)) else []
    for line in _extra:
        line = str(line)
        if not line:
            continue
        try:
            m = re.match(r"^/(.+)/([imsu]*)$", line)
            rx = re.compile(m.group(1), re.I if "i" in m.group(2) else 0) if m else re.compile(re.escape(line))
        except re.error:
            continue
        nxt = rx.sub("", t)
        if nxt != t:
            if "自定义" not in changes:
                changes.append("自定义")
            t = nxt
    # ⑥ 破折号（≥2 个才动）
    if t.count("——") >= 2:
        t = re.sub(r"\s*——+\s*", "，", t)
        changes.append("破折号")
    # ⑦ 标点残渣
    t = re.sub(r"[，,]\s*(?=[，,。！？!?～~…])", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    # ⑧ 首先其次（≥2 个才动）
    if len(_ORDINAL_RE.findall(t)) >= 2:
        t = _ORDINAL_RE.sub(lambda m: m.group(0)[:m.group(0).index(m.group(1))], t)
        changes.append("首先其次")
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    t = re.sub(r"^[，,、 \t]+", "", t, flags=re.M).strip()
    # ⑨ 整段都是套话 → 空
    if not re.sub(r"\s", "", t):
        return {"text": "", "changes": changes + ["整段都是套话"]}
    # ⑩ 超长截断：按段落累计，超了截到最后一个句末标点
    if max_chars and max_chars > 0 and len(t) > max_chars:
        paras = re.split(r"\n{2,}", t)
        out: list[str] = []
        used = 0
        _SENT_END = re.compile(r"[。！？!?～~…]|\.(?=\s|$)")
        for p in paras:
            if used + len(p) <= max_chars:
                out.append(p)
                used += len(p)
                continue
            room = max_chars - used
            if room >= 20:
                cut = p[:room]
                m = list(_SENT_END.finditer(cut))
                if m:
                    cand = cut[:m[-1].end()]
                    # 句末位置太靠前（首句极短）→ 会只剩残句，改用硬截
                    if len(cand) >= max(8, int(max_chars * 0.3)):
                        out.append(cand)
                    else:
                        out.append(p[:max_chars - 1].rstrip() + "…")
                else:
                    # v6.41.73 修：没有句末标点时按长度硬截 + 省略号（借鉴 JS 兜底）
                    out.append(p[:max_chars - 1].rstrip() + "…")
            break
        truncated = "\n\n".join(out).strip()
        if not truncated:
            # 首段就超限且 room<20（首句极短）——整段按 max_chars 硬截，别只剩残句
            truncated = t[:max_chars - 1].rstrip() + "…"
        if truncated:
            t = truncated
            changes.append("截短")
    return {"text": t, "changes": changes}


def looks_ai(text: str) -> bool:
    """是否含明显的 AI 腔（给面板/自检用）。空串/纯空白不算。"""
    if not str(text or "").strip():
        return False
    return bool(de_ai(text)["changes"])
