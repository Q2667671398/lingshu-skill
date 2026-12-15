# -*- coding: utf-8 -*-
"""同槽位事实变更检测（MQ-003）。

## 要解决什么

现有冲突检测用 `jaccard 0.55~0.86`。实测它在「改口」场景下全部失效：

    我叫 Alice    vs 我叫 Bob        jaccard=0.333
    我叫砚        vs 我叫小明        jaccard=0.250
    我的职业是程序员 vs 我的职业是设计师  jaccard=0.400
    我住在北京    vs 我住在上海      jaccard=0.333

**低字面重合 + 高语义冲突**——这正是 mem0 issue #4904 的事故形态
（连续说「我叫 Alice」「我叫 Bob」，两条并存，模型同时检索到矛盾答案）。

## 判据设计（为什么不用 LLM）

灵枢的定位是纯本地零依赖、小模型也能跑，每次写入都调 LLM 判冲突成本不可控
（调研文档明确列为「不做」）。所以用**槽位模板**：同一「主语 + 属性」下，
值不同就是改口。槽位表是有限的、可审阅的、可解释的。

## 边界

- 只认**明确的主语-属性-值**结构，不做开放式语义推理（宁可漏，不可误伤）
- 同 project / 同 channel-user 的限定由调用方（remember）继续把关
- 判定为同槽位不同值 → 返回 (槽位名, 旧值, 新值)，由调用方决定取代还是待审
"""
from __future__ import annotations

import re

# 槽位模板：(槽位名, 正则)。正则第 1 组是**值**，其余是主语/结构。
# 只收「单值槽位」——一个人只能有一个名字/职业/住址。
# 多值槽位（爱好、朋友）不能进这里：加一个爱好不是"改口"。
_SLOT_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("name", re.compile(
        r"^(?:我的?)?名[字叫]是?\s*[：:]?\s*([^\s，。；,;]{1,20})"
        r"|^我(?:就)?叫\s*[：:]?\s*([^\s，。；,;]{1,20})"
        r"|^(?:用户|他|她)(?:的)?名[字叫]是?\s*[：:]?\s*([^\s，。；,;]{1,20})")),
    ("job", re.compile(
        r"^(?:我的?)?(?:职业|工作|岗位|职位)[是:：]\s*([^\s，。；,;]{2,20})"
        r"|^我是(?:一[个名位])?\s*([^\s，。；,;]{2,20}(?:员|师|工|生|者))")),
    ("city", re.compile(
        r"^(?:我的?)?(?:住址|城市|所在地|在)[是:：]?\s*([^\s，。；,;]{2,20})"
        r"|^我住在\s*([^\s，。；,;]{2,20})")),
    ("age", re.compile(r"^(?:我的?)?年[龄]?[是:：]\s*(\d{1,3})")),
    ("gender", re.compile(r"^(?:我的?)?性[别][是:：]\s*([^\s，。；,;]{1,6})")),
    ("partner", re.compile(
        r"^(?:我的?)?(?:伴侣|对象|男朋友|女朋友|老婆|老公)[是叫:：]*\s*([^\s，。；,;]{1,20})")),
    ("phone", re.compile(r"^(?:我的?)?(?:电话|手机|号码)[是:：]\s*([\d\-\s]{5,20})")),
    ("email", re.compile(r"^(?:我的?)?(?:邮箱|邮件)[是:：]\s*([^\s，。；,;]{3,40})")),
]


def _pick(m: re.Match) -> str:
    """取第一个非空捕获组（不同分支的组号不同）。"""
    for g in m.groups():
        if g:
            return g.strip()
    return ""


def extract_slot(text: str) -> tuple[str, str] | None:
    """从一句话里抽出 (槽位名, 值)；不是单值槽位句式就返回 None。

    只匹配**句首**结构（`^`），避免正文中偶然出现的"我叫"被误当作事实声明。
    """
    t = str(text or "").strip()
    if not t:
        return None
    # 取首个分句：槽位声明通常在开头
    head = re.split(r"[，。；;！!\n]", t, maxsplit=1)[0].strip()
    for name, pat in _SLOT_PATTERNS:
        m = pat.match(head)
        if m:
            val = _pick(m)
            if val:
                return name, val
    return None


def same_slot_change(new_text: str, old_text: str) -> tuple[str, str, str] | None:
    """新事实是否在**同一槽位**上给出了**不同值**（即"改口"）。

    返回 (槽位名, 旧值, 新值)；不是同槽位变更就返回 None。

    判等口径：值做大小写与空白归一后比较；完全相同不算变更（那是重复）。
    """
    a = extract_slot(new_text)
    b = extract_slot(old_text)
    if not a or not b:
        return None
    slot_a, val_a = a
    slot_b, val_b = b
    if slot_a != slot_b:
        return None
    na = re.sub(r"\s+", "", val_a).lower()
    nb = re.sub(r"\s+", "", val_b).lower()
    if not na or not nb or na == nb:
        return None   # 同值 = 重复，不算改口
    return slot_a, val_b, val_a
