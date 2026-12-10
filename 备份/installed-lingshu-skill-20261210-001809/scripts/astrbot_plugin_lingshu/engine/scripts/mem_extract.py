# -*- coding: utf-8 -*-
"""LS3-137：LLM 辅助增量事实抽取（opt-in，默认关闭）。

灵枢默认纯本地零依赖。只有 config.fact_extract.enabled=true 时才会调外部模型。
关闭状态下本模块的任何函数都直接返回空，调用方无需判断。

为什么单独一个模块：网络调用、超时、重试这些东西不该混进 memory.py 的主链路，
出问题时也容易整体禁用。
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


def _cfg() -> dict:
    """读 fact_extract 配置；任何异常都返回空 dict（等同关闭）。"""
    try:
        import core
        return (core.load_config() or {}).get("fact_extract") or {}
    except Exception:
        return {}


def is_enabled() -> bool:
    """只有显式打开才启用。默认关闭 = 零网络零依赖。"""
    return bool((_cfg() or {}).get("enabled"))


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
    """从一段对话里抽结构化事实。关闭/配置缺失/失败一律返回 []（静默回落）。"""
    if not is_enabled():
        return []
    cfg = _cfg() or {}
    base_url = str(cfg.get("base_url") or "").strip()
    model = str(cfg.get("model") or "").strip()
    if not base_url or not model:
        return []
    src = str(text or "").strip()
    try:
        min_chars = int(cfg.get("min_chars") or 800)
    except (TypeError, ValueError):
        min_chars = 800
    if len(src) < min_chars:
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
        return _parse_facts(content)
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
