# -*- coding: utf-8 -*-
"""按**本轮用户消息**判定会话模式 + 工作档位，产出给模型的一段注入提示。

## 为什么需要这个模块（用户 2026-12-23 实测反馈）
「我是自动模式，我让你做任务，它不应该自动跳到工作模式吗？和自动执行档位吗？」

排查结论：
- `resolve_mode(query)` / `auto_tier_from_query(query)` 都靠 query 打分
- 但 `startup` 由插件在 **agent/created** 时调用，**只传 `--budget`、不传 `--query`**
  → `analyze_topic("")` 恒返回 `work=0/human=0` → 平局判 **human**
  → **auto 模式永远判拟人**，档位也永远停在 T1（无信号）
- 结论：判档逻辑没错，**问题是拿不到输入**。

## 设计
- 纯正则 + config，**不读记忆库**、不起模型，毫秒级（每轮 pre-step 都能跑）
- 开关：`mode`（auto/work/human）与 `tier_enabled` 都从 config 读；关掉就返回空
- 只在"值得说"时输出：模式切换、或档位需要询问用户
- 输出给模型的是**指令**（告知 + 询问），不是给用户看的日志
"""
from __future__ import annotations

import re

# 与 core._WORK_SIGNALS / _HUMAN_SIGNALS 同源（避免两套词表漂移，这里只做粗判）
_WORK_RE = (
    r"(代码|函数|变量|接口|api|报错|异常|bug|调试|排查|编译|构建|部署|上线|发布"
    r"|重构|优化|性能|测试|脚本|数据库|sql|git|提交|合并|分支|配置|安装|升级"
    r"|文件|目录|路径|日志|命令|终端|python|js|ts|java|go|rust|html|css"
    r"|模块|组件|前端|后端|服务器|容器|镜像|迁移|备份|恢复|正则|解析"
    # v6.41.65：补日常工程词——用户口语里「档位/模式/自动化/面板/修/代办」
    # 也是工程轮信号，原来不命中会被判 human（用户实测反馈）。
    r"|面板|界面|页面|档位|模式|自动化|代办|待办|任务|修复|修改|搭建|验收|压测)"
)

# v6.41.67：用户给了六分类词表（办公/编程/工程/自动化/AI/通用），取高置信
# 的三类+办公高频词并入；**通用任务词（整理/分析/生成/总结）不收**——
# 词表作者自己也说通用词不该单独触发，收了会把「陪我聊聊分析下感情」判成工作模式。
_WORK_RE2 = (
    r"(办公|行政|报表|表格|邮件|排版|模板|合同|简历|批量|定时|爬虫|RPA"
    r"|Docker|K8s|Linux|SSH|Nginx|监控|告警|回滚|流水线|提示词|大模型"
    r"|Word|Excel|PPT|PDF)"
)
_HUMAN_RE = (
    r"(难过|开心|高兴|难受|焦虑|烦|累|孤独|想你|陪我|聊聊|心情|情绪|感觉"
    r"|委屈|生气|害怕|失望|感动|温暖|抱抱|安慰|说说|最近怎么样)"
)


def _score(text: str) -> dict:
    q = str(text or "")
    w = len(set(m.group(0) for m in re.finditer(_WORK_RE, q, re.I)))
    w += len(set(m.group(0) for m in re.finditer(_WORK_RE2, q, re.I)))
    h = len(set(m.group(0) for m in re.finditer(_HUMAN_RE, q, re.I)))
    return {"work": w, "human": h}


def decide_mode(text: str) -> dict:
    """auto 模式下按本轮文本判 work/human；用户固定则直接返回。"""
    try:
        import core
        cfg = core.load_config() or {}
    except Exception:
        cfg = {}
    fixed = str(cfg.get("mode") or "auto").strip().lower()
    if fixed in ("work", "human"):
        return {"mode": fixed, "why": "用户在设置里固定为 %s" % fixed, "source": "fixed"}
    s = _score(text)
    if s["work"] == 0 and s["human"] == 0:
        return {"mode": "human", "why": "本轮没命中工程/情绪信号，按日常对话",
                "source": "auto", "work": 0, "human": 0}
    # 工程优先（与 core.analyze_topic 一致：势均力敌也归 work）
    mode = "work" if s["work"] >= s["human"] else "human"
    return {"mode": mode, "source": "auto", "work": s["work"], "human": s["human"],
            "why": "工程信号 %d / 情绪信号 %d" % (s["work"], s["human"])}


def plan(text: str = "") -> dict:
    """返回 {ok, mode, tier, notice}；notice 为空表示本轮不必注入。"""
    out = {"ok": True, "mode": "", "tier": "", "notice": ""}
    try:
        import work_tier
    except Exception:
        work_tier = None

    md = decide_mode(text)
    out["mode"] = md["mode"]

    # 档位：总开关关掉就完全不提
    tier_on = True
    tier = ""
    ask = False
    tinfo = ""
    try:
        if work_tier:
            tier_on = work_tier.tier_enabled()
            if tier_on:
                d = work_tier.resolve_tier(text)
                tier = d.get("tier") or ""
                ask = bool(d.get("ask_user"))
                tinfo = d.get("require") or ""
                out["tier"] = tier
                out["tier_name"] = d.get("name") or ""
                out["tier_reasons"] = d.get("reasons") or []
    except Exception:
        pass

    lines = []
    # 只在"work 模式且是自动判定"时提示切模式（固定模式不用每轮说）
    if md["mode"] == "work" and md.get("source") == "auto":
        lines.append("【本轮判定】这轮是工程性任务（%s）→ 已切换**工作模式**："
                     "情绪与拟人语气不进本轮，先给可执行方案、重视正确性与证据。"
                     % md["why"])

    if tier_on and tier:
        if ask:
            lines.append("【工作档位】建议按 **%s** 来：%s。"
                         % (tier, tinfo))
            lines.append("**请先用一句话告知用户**「这次按 %s 来，会做：%s」，"
                         "并**询问是否采用**；用户说不用或指定 T1~T6 其他档位，"
                         "就立刻按用户说的执行。" % (tier, tinfo))
        elif md["mode"] == "work":
            # 轻档且工程任务：只报一句，不打扰
            lines.append("【工作档位】本轮 %s（%s）—— 轻档直接做，不必逐次询问。"
                         % (tier, tinfo))

    out["notice"] = "\n".join(lines)
    return out
