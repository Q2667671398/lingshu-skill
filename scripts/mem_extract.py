# -*- coding: utf-8 -*-
"""LS3-137 / LS3-264：LLM 辅助增量事实抽取（显著性闸 + 可选联网）。

## 两道闸，谁先谁后

    文本 → ① 显著性闸（纯本地规则，零成本）→ ② min_chars/长度闸 → ③ LLM 抽取

① **显著性闸**（`salience_check`，LS3-264 新增）：先回答"这段对话值不值得抽"。
   寒暄、确认声、单轮纯提问、整段无信息量 → 直接返回 `[]` 并记 skip 理由，
   **一次网络调用都不发**。为什么必须放在 LLM 前面：模型再准也只能抽取"给定文本里
   有的事实"，寒暄里根本没有事实；先拦掉能省 100% 的调用成本与延迟。
   ⚠ 这条闸的所有判据都是本地词表 + 结构，可审阅、可解释、可复现，不依赖模型。

② **长度闸**（`min_chars`）：M1 从 800 放宽到 200。旧阈值是"capture 一次性塞进来
   几万字"时代的产物，会话收尾那种 3~5 轮、几百字的对话永远达不到，等于把
   "按轮/按收尾触发"这条通路彻底关死。

## 默认策略（LS3-264 的决定，及理由）

`fact_extract.enabled` 缺省 = **"auto"：配了 base_url+model 就默认开，没配就零联网**。

- 为什么不是简单的"默认开"：灵枢的立身之本是**纯本地零依赖**。把"默认开"实现成
  "默认联网"，会让没配模型的用户（绝大多数）在每次收尾都白等一次 DNS/超时，
  破坏"零依赖"承诺。
- 为什么也不是"保持默认关"：调研文档的结论是**做好显著性闸之后就该默认开**——
  死代码放着不动，等于白付维护成本，记忆库继续被低价值条目稀释。
- 折中即 "auto"：**能力默认可用，联网默认不发起**。用户配了 OpenAI 兼容端点
  （`base_url`/`model`）= 明确表达了"我要用模型"，此时自动启用；一键关仍然是
  一个字段：`"fact_extract": {"enabled": false}`。

分通路默认值（热路径与安静时刻分开）：

| 通路 | 键 | 默认 | 理由 |
|---|---|---|---|
| capture（原文搬运/即记即存） | `on_capture` | **false** | 它在热路径上，同步等待 20s 级模型调用不可接受；且 capture 的语义是"先保住原文"，抽取是后话 |
| 会话收尾（work flush / 摘要） | `on_session_close` | **true** | 天然安静时刻，质量优先于延迟；这才是"记住最后的重点"该发生的地方 |

需要 capture 也抽：`{"fact_extract": {"on_capture": true}}`。

## 配置（config.json）

    "fact_extract": {
      "enabled": "auto",        # true / false / "auto"（缺省 auto）
      "base_url": "https://...", # OpenAI 兼容端点（不带 /chat/completions 也行）
      "model": "gpt-4o-mini",
      "api_key_env": "OPENAI_API_KEY",   # 密钥走环境变量，绝不落盘
      "timeout": 20,
      "min_chars": 200,
      "on_capture": false,
      "on_session_close": true
    }
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

SYSTEM_PROMPT = (
    "你是记忆抽取器。从给定对话里抽取最多 3 条「事件-结果-原因」结构化片段。"
    "只输出 JSON 数组，每项字段：event（发生了什么，<40字）、"
    "result（结果如何，<40字）、reason（为什么，<40字）、"
    "lesson（可复用的教训，没有就给空串）。"
    "没有值得记的内容就输出 []。不要解释、不要写 Markdown 代码块。"
)

# 长对话截断标记：用常量避免在模板字符串里写转义序列（上次就栽在这）。
_SEP = " ... [中略] ... "

# ---------------------------------------------------------------- 显著性闸（M1）

# 长度闸默认值：M1 从 800 放宽到 200（见模块 docstring ②）。
_DEFAULT_MIN_CHARS = 200

# 寒暄词：整段只剩这些（+确认声）就是没有信息量。
_GREET_WORDS = (
    "早上好", "中午好", "下午好", "晚上好", "晚安", "早安", "你好", "您好",
    "哈喽", "嗨", "在吗", "在不在", "在么", "hello", "hi", "hey", "yo",
    "好久不见", "又见面了", "早", "晚安啦",
)

# 确认声/应答词：用户只是表示"收到了/可以/嗯"，没有新事实。
_ACK_WORDS = (
    "明白了", "明白了啦", "知道了", "了解了", "收到", "好的", "好滴", "好哒",
    "好吧", "行吧", "可以", "没问题", "谢谢", "多谢", "感谢", "辛苦", "辛苦了",
    "对的", "是的", "没错", "同意", "就这样", "继续", "好的呢", "okay", "ok",
    "嗯嗯", "嗯", "恩", "哦", "噢", "行", "好", "对", "是", "赞", "棒",
)

# 事实信号：出现这些就**不**按"信息量过低"拦截——短句也可能是真事实。
# 例："我住在上海"（5 字）"改用 PostgreSQL"（9 字）"对账单有问题"必须放过。
_FACT_CUES = (
    "因为", "所以", "结果", "导致", "结论", "发现", "修好", "修复", "失败", "报错",
    "改用", "换成", "改成", "决定", "约定", "答应", "承诺", "下次", "注意", "记得",
    "不要", "别再", "必须", "名字", "住在", "职业", "年龄", "生日", "电话", "邮箱",
    "问题", "异常", "需求", "任务", "方案", "配置", "版本", "部署", "上线", "超时",
    "内存", "数据库", "接口", "报错", "卡住", "为什么", "怎么办",
    # 显式"要记住"的指令本身就是高价值信号，哪怕只有几个字也不能被当寒暄拦掉
    "记住", "记一下", "别忘", "重要", "重要的事", "永远", "第一次", "事先说好",
)

# 词表按长度倒序，剥词时先剥长的（"明白了" 必须先于 "明白"）。
_SAL_VOCAB = tuple(sorted(set(_GREET_WORDS) | set(_ACK_WORDS), key=len, reverse=True))

# 说话人前缀（与 memory._SPEAKER_RE 同源，这里只用于剥掉后再判显著性）。
_SPEAKER_RE = re.compile(
    r"^\s*(user|human|me|assistant|ai|bot|model|tool|system|用户|我|助手|灵枢)\s*[:：]",
    re.IGNORECASE,
)

# 句末标点（判"是不是纯提问"用）
_Q_END = ("?", "？")
_SENT_SPLIT = re.compile(r"[。！!；;\n]+")

# 最近一次显著性闸的结论（供 CLI/面板/测试读"为什么没抽"）。
_LAST_SKIP = {"ts": 0, "kind": "", "reason": "", "chars": 0}


def _cfg() -> dict:
    """读 fact_extract 配置；任何异常都返回空 dict（等同 auto/关闭）。"""
    try:
        import core
        return (core.load_config() or {}).get("fact_extract") or {}
    except Exception:
        return {}


def _tri_state(v) -> str | None:
    """把 enabled 的三态值归一成 "on"/"off"/"auto"；不认识的值当 auto。

    JSON 里布尔、字符串、数字都可能出现（用户手改 config.json），
    所以这里显式收口，别让 bool("false") == True 这类坑决定联网与否。
    """
    if v is None:
        return "auto"
    if isinstance(v, bool):
        return "on" if v else "off"
    s = str(v).strip().lower()
    if s in ("true", "on", "1", "yes", "y", "开", "启用"):
        return "on"
    if s in ("false", "off", "0", "no", "n", "关", "关闭"):
        return "off"
    return "auto"


def model_ready(cfg: dict | None = None) -> bool:
    """是否配了可用的 OpenAI 兼容端点（base_url + model 都有）。"""
    c = _cfg() if cfg is None else (cfg or {})
    return bool(str(c.get("base_url") or "").strip()) and bool(str(c.get("model") or "").strip())


def is_enabled() -> bool:
    """抽取总开关（三态）。

    - enabled=false          → 关（一键关，最高优先级）
    - enabled=true           → 开（仍需 base_url+model，否则 extract_facts 自己会返回 []）
    - enabled 缺省/"auto"    → 配了端点才开（默认策略，见模块 docstring）
    """
    cfg = _cfg() or {}
    st = _tri_state(cfg.get("enabled"))
    if st == "off":
        return False
    if st == "on":
        return model_ready(cfg)
    return model_ready(cfg)


def purpose_enabled(purpose: str) -> bool:
    """这条通路要不要触发抽取（capture 热路径默认关、收尾默认开）。"""
    if not is_enabled():
        return False
    cfg = _cfg() or {}
    p = str(purpose or "").strip().lower()
    if p in ("capture", "verbatim"):
        # 热路径：**缺省不触发**（同步等模型 20s 不能出现在即记即存路径上）。
        v = cfg.get("on_capture")
        if v is None:
            return False
        return _tri_state(v) == "on"
    # 会话收尾 / 摘要 / 其它收尾型通路：**缺省触发**（安静时刻，质量优先）
    v = cfg.get("on_session_close")
    if v is None:
        return True
    return _tri_state(v) == "on"


def min_chars() -> int:
    """长度闸（字符数）。缺省 200；显式配 0 = 关掉长度闸（只留显著性闸）。

    注意 0 是合法值（"不看长度"），所以不能用 `or 默认值`——那样 0 会被吞掉。
    """
    raw = (_cfg() or {}).get("min_chars")
    if raw is None:
        return _DEFAULT_MIN_CHARS
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_MIN_CHARS


def _strip_speakers(text: str) -> list:
    """去掉每行说话人前缀，返回行列表（保留原有顺序）。"""
    out = []
    for line in str(text or "").splitlines():
        out.append(_SPEAKER_RE.sub("", line))
    return out


def _residual(line: str) -> str:
    """把寒暄/确认声词表从一行的**首尾**剥掉，剩下的就是"潜在信息"。

    为什么只剥首尾而不是全文替换：中文里"好""是""对""行"在词中间大量出现，
    全文替换会把 "对账单有问题" 剥成 "账单有问"、"行数超了" 剥成 "数超了"，
    真实内容反而被吃掉。首尾剥（迭代到稳定）既能清掉 "好的，那…。" 这种
    应答词开头，又不会伤到句子内部。
    """
    s = re.sub(r"[^\w]+", "", str(line or "").lower())
    changed = True
    while changed and s:
        changed = False
        for w in _SAL_VOCAB:
            if s == w:
                s = ""
                changed = True
                break
            if s.startswith(w):
                s = s[len(w):]
                changed = True
                break
            if s.endswith(w):
                s = s[:-len(w)]
                changed = True
                break
    return s


def _has_fact_cue(text: str) -> bool:
    """有没有"这可能是条事实"的信号（槽位句式 / 因果与结论词 / 数字 / 英文标识符）。"""
    s = str(text or "")
    if any(c in s for c in _FACT_CUES):
        return True
    # 同槽位句式（"我叫X"/"我住在Y"）——短句也算事实，必须放过
    try:
        import mem_slot
        if mem_slot.extract_slot(s) is not None:
            return True
    except Exception:
        pass
    # 英文标识符（技术名/命令/版本）与数字：短句里出现即视为有信息
    if re.search(r"[A-Za-z][A-Za-z0-9_.\-]{2,}", s):
        return True
    if re.search(r"\d", s):
        return True
    return False


def _question_only(text: str) -> bool:
    """整段是不是只有问句（没有答案）——单轮问答里只有"问"没有"答"= 无可抽取事实。"""
    body = "\n".join(_strip_speakers(text)).strip()
    if not body:
        return False
    if not any(q in body for q in _Q_END):
        return False
    # 按句拆分；只要有一句不以问号结尾（= 有陈述/回答），就不是"纯提问"
    sents = [x.strip() for x in _SENT_SPLIT.split(body) if x.strip()]
    if not sents:
        return False
    # 最后一句可能以 ? 结尾而被 _SENT_SPLIT 留下
    return all(s.endswith(_Q_END) or "?" in s or "？" in s for s in sents)


def salience_check(text: str) -> dict:
    """显著性预判（M1，纯本地规则）：这段东西值不值得叫模型来抽？

    返回 `{"salient": bool, "kind": str, "reason": str, "chars": int}`。
    `kind` 取值：empty / greeting / ack / question_only / low_info / ok。
      · 空文本              → empty
      · 只剩寒暄词          → greeting
      · 只剩确认/应答词      → ack（"好的/收到/嗯/谢谢"这类）
      · 只有问句没有回答     → question_only（单轮问答，抽出来是噪声）
      · 剥掉寒暄/确认后信息量过低 → low_info
      · 其余                 → ok

    为什么不用 LLM 判显著性：这是每轮都会跑的闸，成本必须为零；
    而且"哪些算寒暄"是**产品口味**，词表可审阅比模型打分更可解释。
    """
    src = str(text or "").strip()
    chars = len(src)
    if not src:
        return {"salient": False, "kind": "empty",
                "reason": "空文本，没有可抽取的内容", "chars": 0}

    lines = _strip_speakers(src)
    joined = "\n".join(lines).strip()
    if not joined:
        return {"salient": False, "kind": "empty",
                "reason": "只有说话人前缀，没有正文", "chars": chars}

    low = joined.lower()
    hit_greet = any(w in low for w in _GREET_WORDS)
    hit_ack = any(w in low for w in _ACK_WORDS)
    residual = " ".join(x for x in (_residual(_l) for _l in lines) if x)
    n_info = len(re.sub(r"\s+", "", residual))

    # 纯提问先判：**只有问句没有回答 = 抽不出事实**，哪怕问句里有技术名词
    # （"git rebase 和 merge 有什么区别？" 是问题不是事实）。
    # 必须在事实信号之前判——否则英文标识符会把纯提问抬成"显著"。
    if _question_only(joined):
        return {"salient": False, "kind": "question_only",
                "reason": "只有提问没有回答（单轮无信息），抽出来是噪声", "chars": chars}

    # 事实信号优先：短句里有槽位/因果/数字/英文标识符 → 不当噪声
    if _has_fact_cue(joined):
        return {"salient": True, "kind": "ok",
                "reason": "含事实信号（槽位/因果/数字/标识符）", "chars": chars}

    if n_info == 0 or (n_info < 4 and (hit_greet or hit_ack)):
        kind = "ack" if (hit_ack and not hit_greet) else ("greeting" if hit_greet else "low_info")
        reason = {
            "greeting": "只有寒暄（你好/早安/晚安…），没有事实可抽",
            "ack": "只有确认声（好的/收到/谢谢…），没有新信息",
            "low_info": "剥掉寒暄后无实质内容",
        }[kind]
        return {"salient": False, "kind": kind, "reason": reason, "chars": chars}

    if n_info < 12:
        return {"salient": False, "kind": "low_info",
                "reason": f"有效信息仅 {n_info} 字（<12），达不到可抽门槛", "chars": chars}

    return {"salient": True, "kind": "ok", "reason": "通过显著性闸", "chars": chars}


def _note_skip(reason: str, kind: str, chars: int) -> dict:
    """记 skip 理由：模块级留档（供 CLI/面板读）+ 运行日志一行（供事后排查）。"""
    global _LAST_SKIP
    try:
        import core
        _LAST_SKIP = {"ts": int(core.now_ts()), "kind": kind,
                      "reason": reason, "chars": int(chars)}
    except Exception:
        _LAST_SKIP = {"ts": 0, "kind": kind, "reason": reason, "chars": int(chars)}
    try:
        import core
        core.log_event("extract", f"显著性闸跳过抽取（{kind}）：{reason}", level="info")
    except Exception:
        pass
    return dict(_LAST_SKIP)


def skip_reason() -> dict:
    """最近一次被显著性闸/长度闸跳过的理由（没跳过则 kind 为空）。"""
    return dict(_LAST_SKIP)


# ---------------------------------------------------------------- LLM 通路


def _post_chat(base_url: str, model: str, api_key: str,
               messages: list, timeout: float) -> dict:
    """最小 OpenAI 兼容 chat 调用（不引第三方依赖）。"""
    url = str(base_url).rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 800,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", "Bearer " + str(api_key))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _parse_facts(content: str) -> list:
    """从模型返回里抠出 JSON 数组。模型偶尔会裹 ```json 代码块。"""
    s = str(content or "").strip()
    m = re.search(r"\[.*\]", s, re.S)
    if not m:
        return []
    try:
        got = json.loads(m.group(0))
    except Exception:
        return []
    if not isinstance(got, list):
        return []
    out = []
    for item in got:
        if not isinstance(item, dict):
            continue
        ev = str(item.get("event") or "").strip()
        if not ev:
            continue
        out.append({
            "event": ev[:80],
            "result": str(item.get("result") or "").strip()[:80],
            "reason": str(item.get("reason") or "").strip()[:80],
            "lesson": str(item.get("lesson") or "").strip()[:120],
        })
    return out[:3]


def extract_facts(text: str) -> list:
    """从一段对话里抽结构化事实。关闭/显著性闸拦下/配置缺失/失败一律返回 []（静默回落）。

    顺序（不可交换）：显著性闸 → 长度闸 → 联网抽取。
    显著性闸在前是因为它零成本，且能把"根本没过闸"和"过了闸但模型抽不出"
    两种 [] 在日志里区分开（前者记 skip 理由）。
    """
    src = str(text or "").strip()
    sal = salience_check(src)
    if not sal["salient"]:
        _note_skip(sal["reason"], sal["kind"], sal["chars"])
        return []
    if not is_enabled():
        # 没开/没配端点：不是"不值得抽"，而是"没打算抽"。不记 skip（否则日志刷屏）。
        return []
    cfg = _cfg() or {}
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    if not base_url or not model:
        return []
    mn = min_chars()
    if len(src) < mn:
        _note_skip(f"文本 {len(src)} 字 < min_chars={mn}（太短，抽不出结构）",
                   "too_short", len(src))
        return []
    try:
        timeout = float(cfg.get("timeout") or 20)
    except (TypeError, ValueError):
        timeout = 20.0
    api_key = ""
    env_name = str(cfg.get("api_key_env") or "").strip()
    if env_name:
        api_key = os.environ.get(env_name, "")

    # 长对话截断——抽取只需要"发生了什么"，不需要全文
    if len(src) > 6000:
        src = src[:4000] + _SEP + src[-1500:]

    try:
        resp = _post_chat(base_url, model, api_key,
                          [{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": src}], timeout)
        content = (((resp.get("choices") or [{}])[0].get("message") or {})
                   .get("content") or "")
        got = _parse_facts(content)
        if not got:
            _note_skip("模型判定没有值得记的内容（返回 []）", "model_empty", len(src))
        return got
    except Exception as e:
        try:
            import core
            core.log_event("extract", f"事实抽取失败（静默回落）：{e}", level="warn")
        except Exception:
            pass
        return []


def facts_to_memories(facts: list, *, project: str | None = None) -> list:
    """把抽取出的四元组转成可写入记忆的 (text, tags) 列表。

    一条 fact 拼成一句完整的话，比单独存 event 更有检索价值。
    """
    out = []
    for f in (facts or []):
        if not isinstance(f, dict):
            continue
        ev = str(f.get("event") or "").strip()
        if not ev:
            continue
        parts = [ev]
        if f.get("result"):
            parts.append("结果：" + str(f["result"]))
        if f.get("reason"):
            parts.append("原因：" + str(f["reason"]))
        if f.get("lesson"):
            parts.append("教训：" + str(f["lesson"]))
        tags = ["抽取"]
        if f.get("lesson"):
            tags.append("教训")
        out.append({"text": "；".join(parts)[:400],
                    "tags": tags,
                    "project": project})
    return out