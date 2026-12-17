# -*- coding: utf-8 -*-
"""教训库（v3.70 从 memory.py 拆出）。

依赖约定（与 mem_topic.py 同一套，务必遵守，否则循环导入）：
  - 只依赖 core 的名字（HOME / READONLY / read_jsonl / write_jsonl / _locked /
    now_ts / _num / audit_log / log_event / ensure_home 等，core 已 star-import）
    与标准库（hashlib / os / Path）；**绝不 import memory**；
  - memory.py 末尾 `from mem_lesson import *` 保留 memory.{lessons_file,
    load_lessons, add_lesson, ...} 调用面。

拆出理由：教训库是一组自洽的 read-modify-write 操作（读库/校验/退役/审核），
与记忆主链路无耦合。边界经依赖分析确认：L2830-2955 内 9 个函数依赖块外
memory 函数为空，只依赖 core + 标准库。injectable_lessons 依赖 _assoc_file
（关联图），留在 memory.py，不随块搬。
"""
from __future__ import annotations

import hashlib
import os

import core  # noqa: F401  教训库要动态取 core.HOME（--home/--init 切换后指向新目录）
from core import *  # noqa: F401,F403
# _num 是下划线开头，from core import * 不会带进来；memory.py 原本靠
# mem_score 的 star-import 提供它，新模块要显式取，否则 add_lesson 必崩。
from mem_score import _num  # noqa: F401
from core import _locked  # noqa: F401  下划线名字 star-import 不带，需显式取

__all__ = [
    "LESSONS_FILE_NAME", "lessons_file", "_lesson_id",
    "load_lessons", "save_lessons", "list_lessons", "add_lesson",
    "validate_lesson", "set_lesson_status", "lessons_for_review",
    # v7 LS3-255：经验库补 outcome（成败枚举）与 conditions（适用边界）
    "LESSON_OUTCOMES", "normalize_outcome", "normalize_conditions",
    "lesson_outcome", "lesson_conditions", "search_lessons",
]


# 教训库：用对了 times_validated+1、confidence 上调；用错了降权；confidence <0.2 标记
# retired 退出注入——错的教训比没有教训更危险。
LESSONS_FILE_NAME = "lessons.jsonl"

# ---------------------------------------------------------------- outcome / conditions
# v7 LS3-255：文档 §5.5 的经验库要 outcome（同类行动反复成功/失败后归纳策略）与
# conditions（适用边界）。这两个字段只做数据补齐，不改变原有的 confidence 闭环。
LESSON_OUTCOMES = ("solved", "partial", "failed", "unknown")

# 文档里用的是 success/failure/mixed，这里统一成 solved/partial/failed，
# 输入侧兼容旧写法——别名只是入口，落库永远是规范值。
_OUTCOME_ALIASES = {
    "solved": "solved", "success": "solved", "ok": "solved", "pass": "solved",
    "partial": "partial", "mixed": "partial", "partly": "partial",
    "failed": "failed", "failure": "failed", "fail": "failed", "broken": "failed",
    "unknown": "unknown", "": "unknown", "none": "unknown", "null": "unknown",
}


def normalize_outcome(value) -> str:
    """把任意 outcome 输入归一成规范枚举；认不出的按 unknown（不猜）。"""
    key = str(value or "").strip().lower()
    return _OUTCOME_ALIASES.get(key, "unknown")


def normalize_conditions(value) -> list:
    """把 conditions 归一成去重后的字符串列表（顺序保留，空值丢弃）。

    适用边界是"这条教训在什么环境下成立"，所以只要字符串：允许传 list/tuple/set
    或逗号分隔的字符串；单个条件最多 60 字，最多 20 条，避免把整段话塞进来。
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = [x for x in value.replace("，", ",").split(",")]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    out, seen = [], set()
    for x in items:
        s = str(x).strip()
        if not s or len(s) > 60:
            continue
        low = s.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(s)
        if len(out) >= 20:
            break
    return out


def lesson_outcome(lesson: dict) -> str:
    """读一条教训的 outcome。历史条目没有这个字段 → 默认 unknown（不批量改历史数据）。"""
    return normalize_outcome((lesson or {}).get("outcome"))


def lesson_conditions(lesson: dict) -> list:
    """读一条教训的 conditions。历史条目没有这个字段 → 空列表。"""
    return normalize_conditions((lesson or {}).get("conditions"))


def lessons_file() -> Path:
    """教训库文件路径。动态取 core.HOME：--home/--init 切换后指向新目录。"""
    return core.HOME / LESSONS_FILE_NAME


def _lesson_id(ts: int) -> str:
    h = hashlib.sha1(f"lesson{ts}{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:8]
    return f"les_{ts}_{h}"


def load_lessons() -> list:
    """读教训库。坏行跳过 + warn 日志（与 read_jsonl 同风格），畸形条目过滤。"""
    raw = read_jsonl(lessons_file())
    good, bad = [], 0
    for r in raw:
        if isinstance(r, dict) and r.get("id") and r.get("text"):
            good.append(r)
        else:
            bad += 1
    if bad:
        log_event("lessons", f"教训库跳过 {bad} 条畸形记录（缺 id/text 或类型错）", level="warning")
    return good


def save_lessons(rows: list) -> None:
    write_jsonl(lessons_file(), rows)


def list_lessons(include_retired: bool = False) -> list:
    ls = load_lessons()
    if not include_retired:
        ls = [l for l in ls if not l.get("retired")]
    # 按 confidence 从高到低，同分新的在前
    return sorted(ls, key=lambda l: (-_num(l.get("confidence"), 0.5), -_num(l.get("created"), 0)))


def add_lesson(text: str, evidence=None, confidence: float = 0.5,
               status: str = "active", outcome=None, conditions=None) -> dict:
    """新增一条教训。做梦提炼的默认 status="pending"（待审核闸），人工 add 的直接 active。

    v6.35.6：自动抽症状/类别/标签（见 lesson_extract）。
    为什么存"症状"而不是主题词：下次出问题时手里拿的是报错文本，
    只有症状签名能直接对上号。依据是 2026-12-14 调研——
    Mem0 存结构化实体而非抽象标签；可检索复盘库强调
    "每份复盘必须带一致的、可搜索的元数据"，否则事故时没人有空翻四十份文档。

    v7 LS3-255：
      - outcome：可选，枚举 solved/partial/failed/unknown（默认 unknown）；
        也接受 success/failure/mixed 等旧写法，落库统一成规范值。
      - conditions：可选列表，如 ["windows", "python3.10", "npm"]，表示适用边界；
        不是 tags（tags 是主题词，conditions 是"在什么环境成立"）。
    """
    ensure_home()
    text = (text or "").strip()
    if not text:
        raise ValueError("教训内容为空")
    if READONLY:
        raise PermissionError("记忆库当前只读，无法写教训。用 --home 指向可写目录。")
    conf = _num(confidence, 0.5)
    conf = max(0.0, min(1.0, conf))
    ts = now_ts()
    # v6.35.6：自动字段。抽取失败不影响写库（老条目没有这些字段也能工作）
    try:
        import lesson_extract
        auto = lesson_extract.enrich(text)
    except Exception:
        auto = {"symptoms": [], "category": "", "tags": []}
    lesson = {
        "id": _lesson_id(ts),
        "text": text,
        "kind": "lesson",
        "status": status if status in ("pending", "active") else "pending",
        "confidence": round(conf, 3),
        "times_validated": 0,
        "evidence": [str(e) for e in (evidence or []) if e],
        # v6.35.6：自动抽取的结构化字段（可检索、可聚合）
        "symptoms": auto["symptoms"],
        "category": auto["category"],
        "tags": auto["tags"],
        # v7 LS3-255：成败枚举 + 适用边界
        "outcome": normalize_outcome(outcome),
        "conditions": normalize_conditions(conditions),
        "created": ts,
        "updated": ts,
    }
    # 写入加锁：教训库与记忆库一样是 read-modify-write，不加锁并发写会互相覆盖
    with _locked(lessons_file()):
        save_lessons(load_lessons() + [lesson])
    audit_log("system" if status == "pending" else "user", "lesson_add", lesson["id"],
              f"confidence={lesson['confidence']}, status={lesson['status']}, "
              f"outcome={lesson['outcome']}")
    log_event("lessons", f"新增教训 {lesson['id']}（{lesson['status']}）")
    return lesson


def bump_lesson_hit(lesson_id: str) -> None:
    """轻量命中自增（开工前查 prior 命中或 inject 命中真实查询时调用）。
    每累计 3 次自然命中且未被判定为 bad，微调 confidence 并自增 times_validated。"""
    if getattr(core, "READONLY", False):
        return
    lesson_id = str(lesson_id or "").strip()
    try:
        with _locked(lessons_file()):
            rows = load_lessons()
            target = next((l for l in rows if l.get("id") == lesson_id), None)
            if not target or target.get("retired"):
                return
            hit_cnt = int(_num(target.get("_hit_count"), 0)) + 1
            target["_hit_count"] = hit_cnt
            # 每 3 次命中且无人工否定，视为一次自然有效实践验证
            if hit_cnt % 3 == 0:
                target["times_validated"] = int(_num(target.get("times_validated"), 0)) + 1
                conf = _num(target.get("confidence"), 0.5)
                target["confidence"] = round(min(0.95, conf + 0.05), 3)
                target["updated"] = now_ts()
            save_lessons(rows)
    except Exception as _e:
        log_event("mem_lesson", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
        pass


def validate_lesson(lesson_id: str, ok: bool) -> dict:
    """校验教训：ok=True 认为有用（times_validated+1、confidence 上调）；
    ok=False 踩了坑（降权）；confidence <0.2 标记 retired，不再注入。"""
    if READONLY:
        raise PermissionError("记忆库当前只读，无法校验教训。用 --home 指向可写目录。")
    lesson_id = str(lesson_id or "").strip()
    with _locked(lessons_file()):
        rows = load_lessons()
        target = next((l for l in rows if l.get("id") == lesson_id), None)
        if not target:
            raise ValueError(f"没有这条教训：{lesson_id}")
        conf = _num(target.get("confidence"), 0.5)
        if ok:
            target["times_validated"] = int(_num(target.get("times_validated"), 0)) + 1
            # 上调有上限（0.95）：再对也不能当铁律，教训永远依赖语境
            conf = min(0.95, conf + 0.10)
        else:
            conf = conf - 0.15
        target["confidence"] = round(max(0.0, conf), 3)
        # v7 LS3-255：把这次校验的结果折进 outcome（升/降 confidence 逻辑保持不变）。
        # 只有这一次校验代表"实际结果"，所以直接覆盖成对应枚举。
        target["outcome"] = "solved" if ok else "failed"
        target["updated"] = now_ts()
        # 低于 0.2 退役：留着仅作档案，注入与校验提示都不再带它
        if target["confidence"] < 0.2 and not target.get("retired"):
            target["retired"] = True
            target["retired_at"] = now_ts()
            audit_log("system", "lesson_retire", lesson_id,
                      f"confidence={target['confidence']} < 0.2，自动退役")
        save_lessons(rows)
    audit_log("user", "lesson_validate", lesson_id,
              f"ok={ok}, confidence={target['confidence']}, "
              f"times_validated={target['times_validated']}, "
              f"outcome={target['outcome']}")
    return dict(target)


def set_lesson_status(lesson_id: str, status: str) -> dict:
    """审核闸：pending → active（review confirm 用）/ active → discarded（review discard 用）。"""
    if status not in ("pending", "active", "discarded"):
        raise ValueError(f"非法状态：{status}")
    if READONLY:
        raise PermissionError("记忆库当前只读，无法改教训状态。用 --home 指向可写目录。")
    with _locked(lessons_file()):
        rows = load_lessons()
        target = next((l for l in rows if l.get("id") == lesson_id), None)
        if not target:
            raise ValueError(f"没有这条教训：{lesson_id}")
        target["status"] = status
        target["updated"] = now_ts()
        save_lessons(rows)
    audit_log("user", "lesson_review", lesson_id, f"status → {status}")
    return dict(target)


def lessons_for_review() -> list:
    """待审教训。过滤掉从做梦聚合摘要里机械挖出来的垃圾（P9 #64）——

    这类条目正文以「最近关于「X」的一组事情（N 条）：…」开头，不是可执行教训，
    挂着只会每天占「待审核 N 条」。
    """
    import re as _re
    agg = _re.compile(r"^[「\s]*最近关于「[^」]*」的一组事情（\d+\s*条）[:：]")
    return [l for l in load_lessons()
            if l.get("status") == "pending"
            and not agg.match(str(l.get("text") or "").lstrip())]


def search_lessons(outcome=None, condition=None, text: str = "",
                   include_retired: bool = False, limit: int | None = None) -> list:
    """按 outcome / conditions / 关键词筛教训（v7 LS3-255）。

    - outcome：规范枚举或别名；可传列表（任一命中即可）。历史条目没有该字段，
      按 unknown 参与匹配（见 lesson_outcome）——**不改历史数据文件**。
    - condition：环境标签，大小写不敏感，双向包含都算命中
      （传 "python3.10" 能匹配条目的 "Python3.10"；传 "python" 也能匹配 "python3.10"）。
    - text：可选关键词，大小写不敏感，在正文与 tags 里找。
    - include_retired：默认 False，与 list_lessons 同口径（退役条目只在明确要时才看）。

    返回按 confidence 降序、同分新的在前（与 list_lessons 一致）。
    """
    wants = None
    if outcome is not None:
        raw = outcome if isinstance(outcome, (list, tuple, set)) else [outcome]
        wants = {normalize_outcome(x) for x in raw}
    cond = str(condition or "").strip().lower()
    kw = str(text or "").strip().lower()
    out = []
    for l in load_lessons():
        if not include_retired and l.get("retired"):
            continue
        if wants is not None and lesson_outcome(l) not in wants:
            continue
        if cond:
            cs = [c.lower() for c in lesson_conditions(l)]
            if not any(cond in c or c in cond for c in cs):
                continue
        if kw:
            hay = (str(l.get("text") or "") + " " + " ".join(l.get("tags") or [])).lower()
            if kw not in hay:
                continue
        out.append(l)
    out.sort(key=lambda l: (-_num(l.get("confidence"), 0.5), -_num(l.get("created"), 0)))
    if limit is not None:
        out = out[:max(int(limit), 0)]
    return out
