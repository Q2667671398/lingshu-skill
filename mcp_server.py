# -*- coding: utf-8 -*-
"""LS3-205：灵枢 MCP Server——把 lingshu_core 暴露成 MCP 工具。

让任何 MCP 兼容宿主（Claude Desktop、Cline、自定义 agent 等）把灵枢当记忆后端用。

依赖：
    pip install lingshu-core mcp

运行：
    python mcp_server.py
配置宿主时指向本脚本（stdio 传输）。记忆库位置用环境变量 BRAIN_MEMORY_HOME 控制。

设计要点：
    - 只包 lingshu_core 的纯函数 API，不碰引擎内部
    - 每个工具返回简短字符串（LLM 友好），不做复杂结构
    - 崩了就返回错误文本，绝不抛异常打断宿主
"""
from __future__ import annotations

import json
import os

from mcp.server.fastmcp import FastMCP

import lingshu_core as ls

mcp = FastMCP("lingshu")


def _j(x) -> str:
    """统一转 JSON 字符串，保证中文不转义。"""
    return json.dumps(x, ensure_ascii=False, default=str)


# ---------- 记忆 ----------

@mcp.tool()
def remember(text: str, kind: str = "fact", importance: float | None = None,
             tags: list[str] | None = None) -> str:
    """存一条长期记忆。

    Args:
        text: 记忆正文（越具体越容易被召回）
        kind: fact / episode / decision / preference / lesson / observation
        importance: 0~1 重要性，留空由引擎按内容自评
        tags: 标签列表，便于后续检索
    """
    try:
        rec, status = ls.remember(text, kind=kind, importance=importance, tags=tags)
        return f"[{status}] id={rec['id']} layer={rec.get('layer')} importance={rec.get('importance')}"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def recall(query: str, k: int = 8) -> str:
    """模糊回忆：相关度+近期性+重要性+联想扩散四路合成。

    Args:
        query: 查询，可用口语（"上次那个部署的事"）
        k: 返回条数
    """
    try:
        hits = ls.recall(query, k=k)
        if not hits:
            return "（无相关记忆）"
        out = []
        for rec, score, why in hits:
            out.append({
                "score": round(score, 3),
                "text": rec.get("text"),
                "id": rec.get("id"),
                "created": rec.get("created"),
                "why": why,
            })
        return _j(out)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def search_memory(query: str, k: int = 10) -> str:
    """字面搜记忆——**专翻归档层/淡忘区/已折叠条目**。

    与 recall 的分工：recall 是语义模糊联想（只看活跃层），
    search_memory 是字面命中（连归档/淡忘/已折叠都搜），
    适合"我确定记过但想不起来在哪"。

    Args:
        query: 关键词（空格分隔多个）
        k: 返回条数
    """
    try:
        hits = ls.search_memory(query, k=k)
        if not hits:
            return "（字面搜无命中）"
        return _j(hits)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def recall_raw(memory_id: str) -> str:
    """按 id 取一条记忆的**原文**（含已折叠/已归档/淡忘）。

    用于"摘要里只看到一句，想看当时到底怎么说的"场景。

    Args:
        memory_id: 记忆 id（m_xxx）
    """
    try:
        rec = ls.recall_raw(memory_id)
        if not rec:
            return f"（没有这条记忆：{memory_id}）"
        return _j(rec)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def load_all(limit: int = 50) -> str:
    """列出热层（hippo+cortex）全部记忆，按时间倒序。"""
    try:
        recs = ls.load_all()
        out = [{"id": r.get("id"), "text": (r.get("text") or "")[:80],
                "layer": r.get("layer")} for r in recs[:limit]]
        return _j(out)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def forget(ids: list[str], action: str = "discard") -> str:
    """批量操作记忆：discard 淡忘 / delete 删除 / pin 置顶 / unpin 取消置顶。

    Args:
        ids: 记忆 id 列表
        action: discard | delete | pin | unpin
    """
    try:
        res = ls.forget(ids, action)
        return _j(res)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


# ---------- 统计 / 情绪 / 人格 ----------

@mcp.tool()
def stats() -> str:
    """库概览：总数、分层、保留率、使用率。"""
    try:
        return _j(ls.stats())
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def mood_now() -> str:
    """此刻心情（valence/arousal/label/active）。"""
    try:
        return _j(ls.mood_now())
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def feel(name: str, intensity: float = 0.6, why: str = "") -> str:
    """记一次情绪波动，会影响 mood_now 的衰减聚合。

    Args:
        name: 情绪名（满足 / 烦躁 / 专注 / 疑虑 …）
        intensity: 0~1 强度
        why: 触发原因
    """
    try:
        ls.feel(name, intensity=intensity, why=why)
        m = ls.mood_now()
        return f"已记录「{name}」{intensity:.0%} → 现在心情：{m.get('label')}"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def load_persona() -> str:
    """读当前人格（identity / traits / likes / dislikes / drives）。"""
    try:
        return _j(ls.load_persona())
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


# ---------- 巩固 / 维护 ----------

@mcp.tool()
def dream(force: bool = False) -> str:
    """做梦：把短期经历巩固成长期记忆、提炼可复用结论。

    Args:
        force: 强制执行（默认只在有足够新经历时才做）
    """
    try:
        res = ls.dream(force=force)
        return _j(res)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def housekeeping() -> str:
    """日常维护：清理淡忘层、归档冷记忆、回收空间。"""
    try:
        res = ls.housekeeping()
        return _j(res)
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


@mcp.tool()
def library_info() -> str:
    """当前记忆库路径 + SDK 版本（排障用）。"""
    return _j({"home": ls.home(), "version": ls.version(),
               "env_home": os.environ.get("BRAIN_MEMORY_HOME")})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
