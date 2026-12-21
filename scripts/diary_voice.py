# -*- coding: utf-8 -*-
"""DIARY-VOICE（v6.30.0）：日记去模板化。

调研结论（两轮，2026-12-09/10）：
第一轮 Q Diary / Lana Blakely memoir journaling / Storyworthy——
  ① 挑 1-2 个当天真正有分量的**时刻**写成小场景；② 事件后跟反思层；
  ③ 诚实包括不体面；④ 小事一句话带过；⑤ 无固定小标题。
第二轮拆 dsh-fish-soul（"大肥鱼"）的日记 prompt 原文（lib/prompts.js diary 段），
四条铁律直接吸收：
  A. "像跟自己说话"——口语、有情绪温度，不汇报流水账；
  B. "每次换着挑，别全用；没感觉就不硬写"——素材挑选有舍有得；
  C. "不要任何关于「写日记」这件事本身的说明"——结尾不写"记到这儿/明天见"，
     直接停在内容上（此前的固定结尾池整个废除，用户抓到"先这样，明天见"反复出现）；
  D. "不要用「今天」开头的套话开头"——开场改日期行起笔（X月X日 周X）。

机器凑不出感官细节，能做的是：给足真实素材（原话、峰值情绪、教训、白追），
让叙述从素材里长出来，并**砍掉所有固定腔**（"绕不开的核心重心""不是白忙活"
"一天就这么过去了""亲和不亲和我不好量化"——同一句话每天出现就成了模板）。
"""

import re

from core import _num, log_event, now_ts
from memory import heuristic_gist, display_text


# 段落骨架候选（每天按素材随机取一种，避免连续几天同构）
# v6.31.b：开场池废除（fish 规则：不要用套话开头）。开场由日期+星期生成，
# 自然、每天不同，且与结尾的 "%H:%M 记" 呼应成"日记本"的真实感。
import time as _t
_WK = "一二三四五六日"
def _date_line(ts=None):
    lt = _t.localtime()
    return "%d月%d日 周%s" % (lt.tm_mon, lt.tm_mday, _WK[lt.tm_wday])
# v6.31.a：结尾池废除——固定池再大也会轮回来（用户抓到"先这样，明天见"反复出现）。
# 人写日记的结尾是由当天内容自然收住的：写完最后一件事就停笔，
# 顶多带一句时间/天气/状态，而不是每次都用同款告别语。


_OPENERS_TAIL = [
    "摊开看有些事值得记。", "有几件事留在脑子里。", "夜里的记性比白天好。",
    "写下来的才算数。", "睡前把白天捋一捋。",
]

# v6.41.57：补上被引用但**从未定义**的 `_NEUTRAL_CLOSERS`。
# `build_diary()` 的 else 分支（当天零记忆时）用 `_pick(_NEUTRAL_CLOSERS, ...)`，
# 该名字全仓仅此一处出现、没有定义 → NameError 被 cli.py:1211 的 try/except 吞掉，
# 回退成"极简三行"日记，于是"无事可写的日子"这一分支**永远失效**（不崩但功能没了）。
# 语气对齐本文件其余文案：安静、短、不写"明天见"这类告别语。
_NEUTRAL_CLOSERS = [
    "今天安静。", "没什么值得写的。", "一天过去了，留下来的不多。",
    "安静的一天。", "空着也好。",
]

def _pick(seq, seed):
    """按日期做种子的伪随机——同一天重编结果稳定，不同天结构不同。"""
    if not seq:
        return ""
    return seq[int(seed) % len(seq)]


_LOOK_SCAFFOLD = re.compile(
    r"^(?:[　\s]*（理智|\d{1,2}:\d{2}\s*记$|\d{1,2}月\d{1,2}日\s*周|\d{4}-\d{2}-\d{2})")
_LOOK_NESTED = ("那一页", "年前今天", "个月今天")
_STOP_WORDS = {"今天", "这个", "那个", "什么", "自己", "时候", "还是", "没有", "就是",
               "因为", "所以", "已经", "我们", "他们", "一样", "然后", "现在"}


def _look_quote(body: str) -> str:
    """从旧日记正文里挑一句像人话的原话，剃掉日记脚手架与套娃句。"""
    for para in re.split(r"\n+", body or ""):
        p = para.strip()
        if not p or _LOOK_SCAFFOLD.match(p):
            continue
        if any(k in p for k in _LOOK_NESTED):
            continue
        for s in re.split(r"(?<=[。！？；!?;])", p):
            s = s.strip().strip("　 ")
            if len(s) < 10 or _LOOK_SCAFFOLD.match(s):
                continue
            s = s.rstrip("。；;")
            return (s[:62] + "……") if len(s) > 62 else s
    return ""


def _overlap_word(old: str, today_text: str) -> str:
    """找旧日记原话与今天内容的最长公共中文片段（最短 2 字）。"""
    if not old or not today_text:
        return ""
    for n in (6, 5, 4, 3, 2):
        for i in range(0, max(1, len(old) - n + 1)):
            w = old[i:i + n]
            if not all("\u4e00" <= ch <= "\u9fff" for ch in w):
                continue
            if w in _STOP_WORDS:
                continue
            if w in today_text:
                return w
    return ""


def _scene_lookback(lookback, seed, today_text: str = "") -> str:
    """往日同一天的回看段：只说一段，没有旧日记就什么都不说。"""
    if not lookback:
        return ""
    old, quote = None, ""
    for cand in lookback:
        q = _look_quote(str(cand.get("body") or ""))
        if q:
            old, quote = cand, q
            break
    if not quote:
        return ""
    label = str(old.get("label") or old.get("date") or "从前")
    gap = int(old.get("gap_days") or 0)
    word = _overlap_word(quote, today_text)
    if word:
        frames = [
            "翻到{label}那一页：「{quote}」。今天记的这些，又绕回了「{word}」——"
            "隔了 {gap} 天再遇见它。想问自己一句：那件事当时的判断，现在还作数吗？",
            "归档里{label}那篇还留着：「{quote}」。今天又撞上「{word}」，隔了 {gap} 天。"
            "回头看，那件事我是不是已经换了答案？",
            "{label}写过：「{quote}」。{gap} 天过去，今天还是绕回「{word}」。"
            "当时那份判断，如今还站得住吗？",
            "从{label}那页翻出这句：「{quote}」。隔了 {gap} 天，今天又碰上「{word}」——"
            "想问问自己：那时候的结论，现在还算数吗？",
        ]
    else:
        frames = [
            "翻到{label}那一页：「{quote}」。今天记的全是别的事，跟那天的想法几乎不沾边。",
            "{label}写过：「{quote}」。今天记的全是别的事，跟那天的想法几乎不沾边。",
            "从{label}那页翻出这句：「{quote}」。今天记的全是别的事，跟那天的想法几乎不沾边。",
            "{label}那一页还留着这句：「{quote}」。今天记的全是别的事，跟那天的想法几乎不沾边。",
        ]
    return _pick(frames, seed).format(label=label, quote=quote, word=word, gap=gap)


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
        r"|\bDOM\b|Exception|Traceback|\bThe node before|harness"
        # v6.33.14：抓取/探测类的调试输出——实测被当成"今天的场景"写进日记
        # （"今天印象最深的一件事：HTTP=200 size=1012152"），必须拦住。
        r"|\bHTTP[=:\s]*\d{3}\b|\bsize[=:]\s*\d+\b|\bbytes?=\d+"
        r"|\bstatus[=:]\s*\d{3}\b|\belapsed[=:]|\bms\b.*\bsize\b"
        r"|\b(?:GET|POST|PUT|DELETE)\s+/\S+|\b\d{3}\s+OK\b)", re.I)
    _NOISE = re.compile(
        r"^(?:The node before|又重复了|怎么不会停止|[AB）)]\s|.{0,2}\s*[AB][（(]"
        r"|a later semantic summary|Vision Router|trusted execution metadata"
        r"|Failed to load resource|\[已收到图片|attachment id|sha256:)")  # 系统注入/报错/图片附件残句
    scored = []
    for m in mems:
        txt = str(m.get("text") or "").strip()
        if not txt or txt.startswith("最近关于「"):
            continue
        bare = re.sub(r"^(?:user|assistant|system|human|ai)\s*[：:]\s*", "", txt).strip()
        if _NOISE.match(bare):
            continue
        # v6.31.b：mistake（踩坑教训）是人的层面的内容——哪怕带技术词也保留，
        # 它正是日记里"今天哪里翻了车"的诚实素材（fish 规则：诚实包括不体面）。
        if str(m.get("kind")) != "mistake" and _ENG.search(bare):
            continue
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
        if not g:
            continue
        # 系统注入/报错文本不是"生活零碎"（v6.31.b：与 _scene 的黑名单同口径）
        if re.search(r"Vision Router|semantic summary|attachment id|sha256:|trusted execution", g, re.I):
            continue
        # 纯用户短句（"更新说明啥的 然后推送吧"）没有信息量，跳过
        if len(bare) < 20 and re.match(r"^(更新|继续|推送|可以了|还是有问题|改一下|修一下|试试)", bare):
            continue
        rest.append(g)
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
                low_desires: list, aff_stage: str, ra_line: str,
                lookback: list | None = None) -> str:
    """v6.30.0：像人写日记那样组装正文。输入全是真实素材，输出无固定小标题。

    结构随素材浮动：
      开场一句（按天轮换）→ 今天的场景(1-2 件,带反思) → 峰值情绪(有真事才写)
      → 错/白追(有才写) → 零碎一句带过(≥2 件才写) → 惦记(有才写)
      → 关系一句(有变化才写) → 结尾(按天轮换)
    每段都可能缺席——缺了就让它缺，不硬凑。
    """
    body = []
    # v6.31.b：开场=日期行（像手写日记本的自然起笔），不再从套话池里挑
    body.append(_date_line())
    if mems:
        body.append(_pick(_OPENERS_TAIL, date_seed))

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

    # v6.34（D1）：往年同一天的回看——只一段，接在正文最后一段之后
    _today_text = " ".join(str(m.get("text") or "") for m in (mems or []))
    look_txt = _scene_lookback(lookback, date_seed, _today_text)
    if look_txt:
        body.append(look_txt)

    # v6.31.a：结尾不再用固定句式池——由当天素材自然收束。
    # 有事可写：以"今日一笔 + 时间戳"收；无事：以安静的短句收。
    if mems:
        # v6.31.b（借鉴 dsh-fish-soul 日记 prompt）："不要任何关于写日记这件事本身的说明"
        # ——所以结尾不写"记到这儿/明天见"这种给日记收尾的话，直接停在内容上。
        import time as _t
        body.append(_t.strftime("%H:%M 记"))
    else:
        body.append(_pick(_NEUTRAL_CLOSERS, date_seed + 1))
    if ra_line:
        body.append("　　（" + ra_line + "）")
    return "\n\n".join(p for p in body if p and p.strip())
