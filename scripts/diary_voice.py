# -*- coding: utf-8 -*-
"""DIARY-VOICE（v6.30.0）：日记去模板化。

调研结论（2026-12-09，Q Diary / Lana Blakely memoir journaling / Storyworthy）：
人写的日记不是"段落+要点列表"，而是——
  ① 挑 1-2 个当天真正有分量的**时刻**写成小场景（有细节、有原话、有氛围），
     不是罗列"关键节点包括：A；B；C"；
  ② 事件后面立刻跟"我怎么想的"（反思层），事件只是引子；
  ③ 诚实，包括不体面的部分（烦躁、白追、没做完），不是"一件一件都扎实落了地"；
  ④ 其余的小事一句话带过，甚至不提；
  ⑤ 没有固定小标题，段落随内容起伏。

机器凑不出感官细节，能做的是：给足真实素材（原话、峰值情绪、教训、白追），
让叙述从素材里长出来，并**砍掉所有固定腔**（"绕不开的核心重心""不是白忙活"
"一天就这么过去了""亲和不亲和我不好量化"——同一句话每天出现就成了模板）。
"""

import re

from core import _num, log_event, now_ts
from memory import heuristic_gist, display_text


# 段落骨架候选（每天按素材随机取一种，避免连续几天同构）
_OPENERS = [
    "把今天摊开看，", "回头想想今天，", "今天过得不声不响，",
    "今天的事不算多，", "记今天。",
]
_CLOSERS = [
    "就记到这儿。", "先这样，明天见。", "今天写完了，心里踏实些。",
    "合上今天，睡了。", "记完这一笔，今天就真的过去了。",
]
_NEUTRAL_CLOSERS = [
    "没什么波澜的一天，也记一笔。", "平平的一天，写下来反倒有点印象了。",
    "今天就先记到这儿。",
]


def _pick(seq, seed):
    """按日期做种子的伪随机——同一天重编结果稳定，不同天结构不同。"""
    if not seq:
        return ""
    return seq[int(seed) % len(seq)]


def _scene_from_peak(pk: dict) -> str:
    """峰值情绪 → 场景句。有 why（当时的事）才写，没有就跳过。"""
    emo = str(pk.get("emotion") or "").strip()
    why = str(pk.get("why") or "").strip()
    inten = _num(pk.get("intensity"), 0)
    if not emo or not why:
        return ""
    # 快照类 why（"每日心情快照：…"）不是真事，不进场景
    if "快照" in why or why.startswith("每日"):
        return ""
    why = re.sub(r"^(?:user|assistant|system|human|ai)\s*[：:]\s*", "", why).strip()
    why = why.rstrip("。；;")
    if len(why) > 90:
        why = why[:90] + "……"
    lead = {
        0.7: "今天最重的一刻是",
        0.4: "今天有一阵挺触动我的，是",
    }.get(0.7 if inten >= 0.7 else 0.4, "今天有一刻，是")
    tail = {
        "开心": "。这种被接住的感觉，值得记下来。",
        "满足": "。做完那一刻是安静的，不是兴奋，是踏实。",
        "平静": "。没什么波澜，但挺舒服。",
    }.get(emo, "。")
    return f"{lead}「{emo}」——{why}{tail}"


def _scene_from_events(mems: list) -> str:
    """从今天的记忆里挑 1-2 件最有分量的，写成'事情+我当时怎么想'的小场景。

    v6.30.1：先过工程流水滤网——日记里出现
    "DELETE /api/chat/messages/:id 用共享 deleted_at 单字段"就不是日记了。
    且**只挑一条**写透（memoir journaling：一天一个真时刻胜过五条罗列）；
    长引语（用户原话）截断后要落在完整语义上，不悬在半空。
    """
    if not mems:
        return ""
    _ENG = re.compile(
        r"(?:\bv\d+\.\d+|\b\w+\.(?:py|js|mjs|json|md|ps1|yaml|ts)\b|/api/|localhost"
        r"|\bTypeError\b|\bError\b|\bcommit\b|\bnpm\b|\bgit\b|浏览器控制台"
        r"|content-script|node_modules|provider|baseUrl|webhook|endpoint"
        r"|\bDOM\b|Exception|Traceback|\bThe node before|harness)", re.I)
    _NOISE = re.compile(r"^(?:The node before|又重复了|怎么不会停止|[AB）)]\s|.{0,2}\s*[AB][（(])")  # 报错残句/选项残句
    scored = []
    for m in mems:
        txt = str(m.get("text") or "").strip()
        if not txt or txt.startswith("最近关于「"):
            continue
        bare = re.sub(r"^(?:user|assistant|system|human|ai)\s*[：:]\s*", "", txt).strip()
        if _NOISE.match(bare):
            continue
        if _ENG.search(bare):
            continue          # 工程流水不配当"今天的场景"——无论长短（v6.30.1）
        # "user：" 开头的短句是用户的点题/追问，不是"事"——降权进零碎区
        imp = _num(m.get("importance"), 0.5)
        score = imp
        if txt.startswith("user：") or txt.startswith("user:"):
            score -= 0.35
        if len(bare) < 16:          # 太短，讲不成场景
            score -= 0.5
        scored.append((score, bare, _num(m.get("created"), 0)))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] <= 0:
        return ""
    # v6.30.1：一天只写**一个**真时刻（memoir journaling：一个写透胜过两个并列罗列），
    # 其余自然落进"零碎"句。
    t = scored[0][1].rstrip("。；;")
    if len(t) > 110:
        # 截断要落在语义完整处：最后一个句读/问号之后，实在没有就取到 80 字避免悬挂
        cut = max(t.rfind("。", 0, 110), t.rfind("；", 0, 110),
                  t.rfind("？", 0, 110), t.rfind("，", 60, 110))
        t = (t[:cut + 1] if cut > 30 else t[:80]) + "……"
    return "今天印象最深的一件事：" + t + "。写下来的时候，觉得这一天没白过。"


def _lessons_paragraph(mems: list) -> str:
    """今天的错/白追——诚实段。有才写，没有就不写（不硬凑自查）。"""
    mistakes, futile = [], []
    for m in mems:
        txt = str(m.get("text") or "")
        kind = str(m.get("kind") or "")
        if kind == "mistake":
            g = heuristic_gist(txt, 44)
            if g:
                mistakes.append(g)
        elif (kind in ("episode", "fact")
              and _num(m.get("importance"), 0.5) < 0.45
              and any(c in txt for c in ("调研", "查查", "搜搜", "看看有没有", "研究"))):
            g = heuristic_gist(txt, 36)
            if g:
                futile.append(g)
    parts = []
    if mistakes:
        parts.append("今天有踩坑：" + "；".join(mistakes[:2]) + "。这类错值得留一笔。")
    if futile:
        parts.append(f"还有 {len(futile)} 处追了但没落下东西，下次先想清楚要什么再动手。")
    return "".join(parts)


def _one_liners(mems: list, exclude_texts: set) -> str:
    """其余的事一句话带过；只有 2 件以下就不单独成段。

    v6.30.1：工程流水（版本号/路径/commit/报错栈）不进日记——那是记忆库的事，
    日记只留生活的语气。全被滤掉就不成段。
    """
    _ENG = re.compile(
        r"(?:\bv\d+\.\d+|\b\w+\.(?:py|js|mjs|json|md|ps1|yaml|ts)\b|/api/|localhost"
        r"|\bTypeError\b|\bError\b|\bcommit\b|\bnpm\b|\bgit\b|浏览器控制台"
        r"|content-script|node_modules|provider|baseUrl|webhook|endpoint"
        r"|\bDOM\b|Exception|Traceback|\bThe node before|harness)", re.I)
    _NOISE = re.compile(r"^(?:The node before|又重复了|怎么不会停止|[AB）)]\s|.{0,2}\s*[AB][（(])")
    rest = []
    for m in mems:
        txt = str(m.get("text") or "").strip()
        if not txt or txt.startswith("最近关于「"):
            continue
        bare = re.sub(r"^(?:user|assistant|system|human|ai)\s*[：:]\s*", "", txt).strip()
        if any(bare.startswith(e[:20]) for e in exclude_texts if e):
            continue
        if _NOISE.match(bare):
            continue
        if _ENG.search(bare):
            continue
        g = heuristic_gist(bare, 26)
        if g:
            rest.append(g)
    # 去重后最多 3 条，合成一句；与场景重复的不再出现；
    # 残句（"移""B 然后你看看…"）与水位提醒这类系统消息不过滤就成噪声——加系统噪声滤网
    seen, uniq = set(), []
    for g in rest:
        if g in seen or len(g) < 6:      # 残句/单字gist直接丢
            continue
        # 场景已写过这条（前 12 字重合）就跳过
        if any(g[:12] in e for e in exclude_texts if e):
            continue
        # 系统消息：水位/注入/上下文/cron 提醒不是"生活零碎"
        if re.search(r"水位|注入|上下文估算|lingshu-cron|检查更新|备份", g):
            continue
        seen.add(g)
        uniq.append(g)
    if len(uniq) <= 1:
        return ""
    return "其余都是零碎：" + "、".join(uniq[:3]) + "，就不展开了。"


def diary_voice(mems: list, arc: dict, mood_label: str, date_seed: int,
                low_desires: list, aff_stage: str, ra_line: str) -> str:
    """v6.30.0：像人写日记那样组装正文。输入全是真实素材，输出无固定小标题。

    结构随素材浮动：
      开场一句（按天轮换）→ 今天的场景(1-2 件,带反思) → 峰值情绪(有真事才写)
      → 错/白追(有才写) → 零碎一句带过(≥2 件才写) → 惦记(有才写)
      → 关系一句(有变化才写) → 结尾(按天轮换)
    每段都可能缺席——缺了就让它缺，不硬凑。
    """
    body = []
    opener = _pick(_OPENERS, date_seed)
    # 开场不报数（"沉淀了 N 件事"是报表腔）——直接进事
    body.append((opener + ("有些事值得记。" if mems else "其实没什么事，也写两句。")).strip())

    peak_txt = _scene_from_peak(arc.get("peak") or {})
    scene_txt = _scene_from_events(mems)
    if scene_txt:
        body.append(scene_txt)
    if peak_txt:
        body.append(peak_txt)
    # 峰终"终"：只有结尾情绪和峰值不同、且是真实事件时才补一句
    en = arc.get("end") or {}
    pk = arc.get("peak") or {}
    en_emo = str(en.get("emotion") or "")
    if (en_emo and en_emo != str(pk.get("emotion") or "")
            and str(en.get("why") or "") and "快照" not in str(en.get("why") or "")):
        body.append(f"写到这里的时候，心里落回「{en_emo}」。")

    lessons = _lessons_paragraph(mems)
    if lessons:
        body.append(lessons)

    exclude = set()
    for m in mems[:2]:
        exclude.add(re.sub(r"^(?:user|assistant)\s*[：:]\s*", "", str(m.get("text") or "")))
    rest = _one_liners(mems, exclude)
    if rest:
        body.append(rest)

    if low_desires:
        names = "、".join(x["desire"] for x in low_desires[:2])
        body.append(f"心里有点惦记{names}这一块，今天没顾上，先记着。")

    if aff_stage:
        body.append(f"和你之间，{aff_stage}——不新不旧，是处出来的。")

    body.append(_pick(_CLOSERS if mems else _NEUTRAL_CLOSERS, date_seed + 1))
    if ra_line:
        body.append("　　（" + ra_line + "）")
    return "\n\n".join(p for p in body if p and p.strip())
