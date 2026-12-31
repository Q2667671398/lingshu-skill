#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 本地可视化面板（仅监听 127.0.0.1）"""

from __future__ import annotations

import hashlib
import ipaddress
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain  # noqa: E402
import growth  # noqa: E402
import panel_devices  # noqa: E402  v6.34.0 扫码配对设备
import panels  # noqa: E402  自定义面板管理（目录扫描/激活/zip 安装/市场）
import panel_cloud  # noqa: E402  云端面板市场（Gitee/GitHub 仓库托管）

ASSETS = Path(__file__).resolve().parent.parent / "assets"

# 只读门控名单：这些 POST 端点会写数据目录，数据目录不可写时统一 403
_WRITE_ENDPOINTS = {
    "/api/remember", "/api/persona", "/api/persona/state",
    "/api/persona/edit", "/api/persona/mind", "/api/persona/interview",
    "/api/persona/self", "/api/persona/rollback", "/api/persona/changes-viewed",
    "/api/persona/suggest",
    "/api/persona/snapshots/rollback",  # 自动快照按 version 回滚（persona_snapshots.jsonl）
    "/api/persona/snapshots/create",
    # v6.41.71：这三个是写操作（删/裁快照、自检修复），原来漏登只读门控
    "/api/persona/snapshots/delete", "/api/persona/snapshots/trim",
    "/api/self-check",
    "/api/persona/self-model",
    "/api/memory", "/api/memory/review", "/api/knowledge",
    "/api/note", "/api/skill",
    "/api/skill/self-review", "/api/skill/dsh-repair",
    "/api/skill/dsh-force-update",
    "/api/evolve", "/api/dream", "/api/dream/auto",
    "/api/dream/apply", "/api/dream/draft", "/api/memory/bulk",
    "/api/emotion", "/api/mode", "/api/link",
    "/api/mind/weigh", "/api/diagnostics/fix-links", "/api/seed",
    "/api/forget", "/api/daily", "/api/dream/instruction", "/api/logs",
    "/api/memory/dust",
    "/api/dream/verify/done",
    "/api/conflicts/resolve",
    "/api/memory/purge",
    "/api/memory/boost",
    "/api/memory/rebuild-embeds",
    # 自定义面板管理：activate/delete/install 等都写数据目录
    "/api/panels", "/api/panels/scaffold",
    # 拓展商店：导出内置宿主适配插件（写 extensions/installed/）
    "/api/extensions",
    # 设置页：改 config.json（只允许 panel_settings 白名单里的键）
    "/api/config",
    # Owner 白名单管理：add/remove 写 config.json 顶层 owners（guard 鉴权名单）
    "/api/owners",
    # 数据页：备份 / 恢复（都写盘；恢复前 cmd_restore 会先自动备份现状）
    "/api/data/backup", "/api/data/restore",
    # 云端面板市场：发布/下载/配置（token 写 config.json）
    "/api/panels/cloud",
    # Ollama 扩展：下载写 zip / 安装写程序目录与 config.json / setup 一键全流程
    "/api/extensions/ollama/download", "/api/extensions/ollama/install",
    "/api/extensions/ollama/enable", "/api/extensions/ollama/setup",
    # 数据目录迁移：写指针文件 + 复制数据（迁移目标在数据目录之外，单独放行只读门控）
    "/api/home/migrate",
    # 面板快捷方式的全局热键：写桌面 .lnk 的 Hotkey 字段（在数据目录之外，单独放行）
    "/api/panel-shortcut",
    # 自定义快捷方式图标：生成 .ico + 写 .lnk 的 IconLocation（同样在数据目录之外）
    "/api/panel-icon",
}

# 本机随机 token：页面加载时注入，之后每个 API 请求都要带上。
# 注意：token 会随首页响应下发，本机进程 GET / 即可提取，所以它防的不是本机进程，
# 而是浏览器上下文里的误用（恶意网页跨站调用本机端口）；跨站防护主要靠 Host/Origin 校验。
# 最后活动时间：任何 HTTP 请求都会刷新它；空闲监控线程据此决定是否自动退出。
# 用 list 包一层是为了在闭包里改值（模块级 float 改不了）。
_LAST_ACTIVITY = [time.time()]
# v6.41.71：进程启动时刻（模块导入时即定），/api/diag 的 uptime_s 用它算。
_BOOT_TS = time.time()


# 正在挂着的长轮询请求数：>0 说明还有标签页连着（哪怕它被节流、一条心跳都没发）。
# 这是"默认 1 分钟自退"能安全的前提——只靠定时器心跳会被浏览器节流误杀。
_OPEN_ALIVE = [0]


def _touch_activity() -> None:
    _LAST_ACTIVITY[0] = time.time()


def _idle_minutes() -> int:
    """空闲多少分钟自动退出；0 = 永不自动退出。坏配置当 30。"""
    try:
        v = int(brain.load_config().get("panel_idle_minutes", 30))
        return v if v >= 0 else 30
    except Exception:
        return 30


TOKEN = os.environ.get("LINGSHU_PANEL_TOKEN") or secrets.token_urlsafe(24)
# LS2-133（v5.87）：/api/overview 短效缓存 {("light"/"full"): {"ts", "data"}}（5s TTL）
_OVERVIEW_CACHE: dict = {}
# 环境变量给了空串/空白时不能退化成空 token（否则任何请求都能过鉴权）——直接拒启
if not TOKEN.strip():
    print("[面板] LINGSHU_PANEL_TOKEN 为空，拒绝启动（空 token 等于不设防）", file=sys.stderr)
    raise SystemExit(2)
TOKEN = TOKEN.strip()

# v6.32.11（LS3-196）：把 token 落到 `HOME/.panel_token`，供同机 CLI 走
# `/api/startup-fast` 快路径（省掉一次完整 `import brain`，实测 172→88ms）。
# 安全边界：只写记忆库目录（已是仅当前用户可读的 ACL），不写任何共享位置；
# 失败不影响面板启动（原子写 + 忽略异常）。
try:
    _tok_path = brain.HOME / ".panel_token"
    _tmp = _tok_path.with_suffix(".tmp")
    _tmp.write_text(TOKEN, encoding="utf-8")
    os.replace(_tmp, _tok_path)
    try:
        os.chmod(_tok_path, 0o600)
    except OSError:
        pass
except Exception as _te:
    # v6.32.11：落盘失败要留痕（之前写成静默 pass，排查时完全看不出为什么没生效）
    try:
        import sys as _sys
        print(f"[面板] token 落盘失败（CLI 快路径将不可用）：{_te}", file=_sys.stderr)
    except Exception:
        pass


# v6.33.3（面板建议 D2）：EventSource 用**一次性短期票据**替代 ?token= 主凭据。
# 原实现把长期 TOKEN 塞进查询串——会进浏览器历史、反代日志、Referer，
# 一次泄露等于永久泄露。改为：前端先 POST /api/sse-ticket 换一张 30 秒、
# 只能用一次的随机票据，EventSource 带 ?ticket=xxx 连接。
_SSE_TICKETS: dict = {}          # ticket -> 过期时间戳
_SSE_TICKET_TTL = 30.0


def _make_sse_ticket() -> str:
    import secrets as _secrets
    import time as _t
    now = _t.time()
    # 顺手清理过期票据（表很小，全扫代价可忽略）
    for k in [k for k, exp in _SSE_TICKETS.items() if exp <= now]:
        _SSE_TICKETS.pop(k, None)
    tk = _secrets.token_urlsafe(24)
    _SSE_TICKETS[tk] = now + _SSE_TICKET_TTL
    return tk


def _consume_sse_ticket(tk: str) -> bool:
    """核销票据：存在、未过期 → 立即删除（只能用一次）。"""
    import time as _t
    if not tk:
        return False
    exp = _SSE_TICKETS.pop(tk, None)      # pop 即核销
    if exp is None:
        return False
    return exp > _t.time()


def _int_param(url, key: str, default: int, low: int, high: int) -> int:
    try:
        val = int((parse_qs(url.query).get(key) or [default])[0])
    except (TypeError, ValueError):
        val = default
    return max(low, min(high, val))


def memory_view(m: dict) -> dict:
    out = dict(m)
    out["retention"] = round(brain.retention(m), 3)
    out["display"] = brain.display_text(m)
    out["created_text"] = brain.fmt_time(m.get("created", 0))
    la = m.get("last_access")
    out["last_access_text"] = brain.fmt_time(la) if la and la > 0 else ""
    return out


def _repo_version() -> str:
    """本服务代码副本的版本号：优先仓库 manifest.json，退一步读 SKILL.md 的 version。

    面板如今也随 AstrBot 插件发布（engine/scripts/panel_server.py + engine/assets/panel.html），
    但插件里没有 manifest.json —— 只读 manifest 会让插件版面板的「代码版本」永远空着。
    SKILL.md 一定随副本走，用它兜底；两处都没有才返回空串（页面照常显示，不报错）。
    """
    root = ASSETS.parent
    try:
        mf = root / "manifest.json"
        import json as _json
        v = str(_json.loads(mf.read_text(encoding="utf-8-sig")).get("version", "") or "")
        if v:
            return v
    except Exception as _e:
        brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    try:
        import re as _re
        m = _re.search(r"^version:\s*([0-9][0-9a-zA-Z.\-]*)",
                       (root / "SKILL.md").read_text(encoding="utf-8-sig"),
                       _re.MULTILINE)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _dream_diff(before: str, after: str, limit: int = 400) -> list:
    """v6.32.8（LS3-172）：梦境报告 apply 前后行级 diff。

    返回 [{"op": "+"|"-"|" ", "text": "..."}]，前端据此高亮增删行。
    用 difflib（标准库，零依赖）；limit 控制最多返回多少行，避免大报告拖长响应。
    """
    import difflib
    a = (before or "").splitlines()
    b = (after or "").splitlines()
    out = []
    for line in difflib.unified_diff(a, b, lineterm="", n=1):
        if line.startswith(("---", "+++", "@@")):
            continue
        op = line[0] if line[:1] in ("+", "-") else " "
        out.append({"op": op, "text": line[1:] if op != " " else line})
        if len(out) >= limit:
            out.append({"op": " ", "text": "…（已截断）"})
            break
    return out


def _light_dreams() -> list:
    """LS3-251：light 概览只带「最近一次梦」——面板只用 dreams[0] 的前 5 行。

    全量 overview 会扫 12 份梦（每份截 3000 字，约 4.6 KB）；这里只取最新一份、
    正文再截 1200 字，够「上次做梦」那张卡显示，不把 30s 轮询喂胖。
    """
    ddir = brain.HOME / "dreams"
    if not ddir.exists():
        return []
    try:
        f = sorted(ddir.glob("*.md"), reverse=True)[0]
    except (IndexError, OSError):
        return []
    try:
        return [{"name": f.name,
                 "mtime": brain.fmt_time(int(f.stat().st_mtime)),
                 "content": f.read_text(encoding="utf-8")[:1200]}]
    except (OSError, ValueError):
        return []


def _light_recent_memories(limit: int = 8) -> list:
    """LS3-251：light 概览带「最近写下的事」的前 N 条（面板只要 7 条）。

    成本实测：1358 条 load_all+archive 约 24 ms、nlargest 与 8 条 memory_view 可忽略。
    只发前 8 条而不是全量 80 条（128 KB），首屏/轮询体积可控。
    """
    import heapq
    records = brain.load_all() + brain.load_archive()
    return [memory_view(m) for m in heapq.nlargest(limit, records, key=_created_key)]


def overview(light: bool = False) -> dict:
    # 逐条 try/except 降级：单条坏记忆/坏文件不能让整个 overview 500（面板全页挂掉）
    def _safe(label: str, fn, default):
        try:
            return fn()
        except Exception as exc:
            brain.log_event("panel", f"overview {label} 降级：{exc}", level="warn")
            return default

    st = _safe("stats", brain.stats, {}) or {}
    try:
        _stage = growth.stage_state()
    except Exception:  # noqa: BLE001
        _stage = None

    # ARCH-02: light=True 轻量轮询模式（仅 2.7 KB，比全量 140 KB 省流 98%）
    # 供面板 30s 周期轮询实时心境、水位、健康度、心智与模式，跳过整库扫描与历史重算
    if light:
        return {
            "light": True,
            "stage": _stage,
            "stats": st,
            "mind": _safe("mind", brain.mind_state, {}),
            # LS2-UI（v5.93）：light 轮询附 traits 基准值——概览页「内驱实时 · 基准」
            # 副注在 30s 轮询时也有数据来源（此前 light 模式 personas 缺 traits，
            # 基准副注轮询时显示为空）。
            # v6.32.14：light 模式原来只带 traits，**漏了 identity**——于是 SSE 推送
            # 或任何 light 刷新后，名字会退回"还没有名字"（实测用户截图）。identity
            # 只有两三个短字段，带上几乎不增负载，但页头名字靠它。
            "persona": _safe("persona", lambda: {
                "traits": (brain.load_persona().get("traits") or {}),
                "identity": (brain.load_persona().get("identity") or {}),
                # v6.41.22（LS3-249）：**light 的 persona 太瘦，导致面板「自我设定」永远空白**。
                # 根因链：前端所有概览请求都走 light=1（首屏 / 30s 轮询 / SSE），
                # 而 `_applyLightUpdate` 用 Object.assign 把 S.ov.persona **整体替换**成
                # 这里返回的子集 → p.likes / p.dislikes / p.drives / p.evolved / p.state
                # 全变 undefined → 「喜欢/讨厌/好奇/理智」恒空，
                # 而注入里却有内容（persona_brief 读的是完整 persona）。
                # 用户反馈"人格自我设定怎么不会变、怎么都是空的"就是这个。
                # 补上后前端不必再为这几个字段另拉完整 overview。
                # 体积：likes/dislikes 是短词表，drives/traits 是几个数字，
                # evolved 各桶最多几条短句，state 是标量——合计几百字节。
                "likes": (brain.load_persona().get("likes") or []),
                "dislikes": (brain.load_persona().get("dislikes") or []),
                "drives": (brain.load_persona().get("drives") or {}),
                "evolved": (brain.load_persona().get("evolved") or {}),
                "state": (brain.load_persona().get("state") or {}),
                # LS3-251：显式标记"这是瘦身版 persona"。
                # 前端 core.js 的 _pfIsStub 原来靠"有没有 drives/evolved/likes…"来猜，
                # 而 LS3-249 把这些键补进 light 之后，这个猜测**恒为 false** →
                # 前端把这份 7 键子集当成完整人格缓存起来，于是 history / values /
                # notes / style / relationship / self_model 全变 undefined，
                # 「演化历史」整卡空白、概览喜好 chips 少一截，并且再也不会自愈
                # （自愈靠的就是"发现是 stub 才去拉一次全量"）。
                # 给个标记比继续猜键名可靠：前端见到它就照 stub 处理，缺的字段去拉全量。
                "_light": True,
            }, {}),
            # v6.28.3 修：light 模式补 desires（六欲）。缺了它，特质雷达图在 30s
            # 轮询下只剩「好奇心/理智/亲和度」三维——用户看到的"怎么就3个"就是这个。
            # desires 是 6 个数字的小结构，读一个 json，开销可忽略。
            "desires": _safe("desires", brain.desire_state, {}),
            "mood": _safe("mood", brain.mood_now, {}),
            "water": _safe("water", brain._water_level, None),
            "health_score": _safe("health_score", _health_score, 100),
            "inner_voice": _safe("inner_voice", brain.inner_voice, ""),
            "saturation": _safe("saturation", brain.saturation_report, {}),
            "affection": _safe("affection", brain.affection_state, {}),
            "readonly": bool(brain.READONLY),
            "mode": _safe("mode", lambda: str(brain.load_config().get("mode", "auto") or "auto").lower(), "auto"),
            "log_summary": _safe("log_summary", _log_summary, {"warn": 0, "error": 0}),
            "home": str(brain.HOME),
            # v6.35.6：light 模式原来**漏了 onboarding**——而 core.js 的
            # 「初识还没完成」横幅读的正是 ov.onboarding（不是 S.ws.onboarding）。
            # 缺了它 ob.completed 永远是 undefined → 人格早就建好了（completed=true、
            # name=砚）面板却一直催"初识还没完成"（用户截图实证）。
            # onboarding 是几个短字段，带上开销可忽略。
            "onboarding": _safe("onboarding",
                                lambda: (brain.load_persona().get("onboarding") or {}), {}),
            # v6.41.5：light 模式补 self_model（自我认知四桶）。
            # 和 onboarding 是同一类 bug（v6.40.1 修过一次、这次又漏了另一个字段）：
            # core.js:355 与 core-base.js:1446/1458 都读 ov.self_model，
            # 而面板 30s 轮询走 light → 拿到 undefined → 四桶全显示 0。
            # 后端 self_model_get() 其实一直有数据（实测 strengths 9 / limitations 20 /
            # uncertainties 19 / autobiography 2）。
            # 只取前 3 条 + 截断，控制负载：四桶是"看一眼有没有"的面板摘要，
            # 不是让面板读全量（全量走 persona self-model CLI）。
            "self_model": _safe("self_model", _self_model_brief, {}),
            # v6.41.15：情绪覆盖度（偏斜自检）。
            # 为什么放进 light：面板情绪卡要能显示"记录可能偏正面"——
            # 实测这个库 15 条情绪全是正面（只成功时记），环模左半边永远空，
            # 不提示就像"我真的很开心"，其实是采样偏差造成的假象。
            "emotion_coverage": _safe("emotion_coverage", _emotion_coverage_brief, {}),

            # ── LS3-251：概览页「身体状态 / 情绪轨迹 / 上次做梦 / 最近写下的事 /
            # 会话模式判定」整片显示"今天还没写 / 尚未做过 / 还没有情绪记录 /
            # 还没有做过梦 / 记忆还是空的"的真正根因。
            #
            # 这些字段原来**只在全量 overview 里**（见下面 return 的那一段），而首屏
            # （core-base.js:755 `api("/api/overview?light=1")`）、30s 轮询、SSE 推送
            # **全都走 light=1**。`_applyLightUpdate` 是浅合并 Object.assign，light 没带的
            # 键在 S.ov 上就是 undefined —— 首屏从头到尾一次全量都没拉过，于是这些位置
            # 永远停在占位文案。这已经是同一个坑的第三次（v6.40.1 onboarding、
            # v6.41.5 self_model、v6.41.15 emotion_coverage），这次按"面板真正读哪些键"
            # 一次性补齐，不再逐个漏。
            #
            # 体积实测：light 8.9 KB → 约 27 KB，全量仍是 205 KB（省 87%）。
            # 大头是 memories(9.9 KB) 与 emotion_timeline(4.0 KB)，都按面板用量截断。
            "daily_state": _safe("daily_state", lambda: brain._daily_state(), {}),
            "last_self_review": load_config_last_review(),
            "mode_detail": _safe("mode_detail", lambda: brain.resolve_mode_detail(""), {}),
            "model_tier": _safe("model_tier", brain.model_tier, ""),
            "source": {"script_dir": str(Path(__file__).resolve().parent),
                       "version": _repo_version()},
            "rationality": _safe("rationality", brain.rationality, {}),
            "review_counts": _safe("review_counts", brain.review_counts, {}),
            "persona_drift": _safe("persona_drift", lambda: brain.persona_drift(7), []),
            "writers": _safe("writers", brain.lock_writers, []),
            "emotion_alerts": _safe("emotion_alerts", lambda: brain.emotion_checks_recent(10), []),
            "emotion_arc": _safe("emotion_arc", lambda: brain.emotion_arc(7), []),
            "emotion_timeline": _safe("emotion_timeline",
                                      lambda: getattr(brain, "emotion_timeline", lambda: [])(), []),
            "layer_counts": {"hippo": st.get("hippo", 0), "cortex": st.get("cortex", 0),
                             "dust": st.get("dust", 0), "archive": st.get("archive", 0),
                             # v6.41.52（用户反馈「永久记忆没在进度条显示」）：
                             # pinned 是跨层标记（同时属于 cortex/hippo），单独计数给图例用，
                             # **不进进度条分段**（否则重复计数、百分比超 100%）
                             "pinned": st.get("pinned", 0)},
            "dreams": _safe("dreams", _light_dreams, []),
            "memories": _safe("memories", _light_recent_memories, []),
            # 收尾：把 core.js 还会读、但体积同样很小的最后几项也带上，
            # 让 light 对 core.js 的 ov.* 引用做到"零缺口"（不再靠键名逐个补）。
            "emotion_cfg": _safe("emotion_cfg", brain.emotion_cfg, {}),
            "emotion_groups": _safe("emotion_groups", lambda: brain.EMOTION_GROUPS, {}),
            "desire_defs": _safe("desire_defs", lambda: brain.DESIRES, {}),
            "pending": _safe("pending", brain.load_dream_pending, []),
            "dream_draft": _safe("dream_draft", brain.load_dream_draft, None),
            "dream_verify": _safe("dream_verify", brain.load_verify_sample, None),
            "doctor_history": _safe("doctor_history", _doctor_history, []),
        }

    records = brain.load_all() + brain.load_archive()
    # P3-10: 使用 min-heap / 局部堆选取代全局 O(n log n) 排序，极大降低超大记忆库全量切页耗时
    import heapq
    memories = [memory_view(m) for m in heapq.nlargest(80, records, key=lambda m: _created_key(m))]
    dreams = []
    ddir = brain.HOME / "dreams"
    if ddir.exists():
        for f in sorted(ddir.glob("*.md"), reverse=True)[:12]:
            try:
                content = f.read_text(encoding="utf-8")[:3000]
                item = {"name": f.name, "mtime": brain.fmt_time(int(f.stat().st_mtime)),
                        "content": content}
                # v6.32.8（LS3-172）：梦境报告 apply 前后对照。
                # 目录里天然成对：`X.md`（提案）与 `X_apply.md`（应用结果）。
                # 有配对的就附上 diff 行，前端高亮增删——不用再靠肉眼比对两份文件。
                if not f.stem.endswith("_apply"):
                    pair = f.with_name(f.stem + "_apply.md")
                    if pair.is_file():
                        try:
                            after = pair.read_text(encoding="utf-8")
                            item["apply_diff"] = _dream_diff(content, after, limit=400)
                        except (OSError, ValueError):
                            pass
                dreams.append(item)
            except (OSError, ValueError):
                continue
    st = _safe("stats", brain.stats, {}) or {}
    # P2-4 成长阶段：面板概览一行"灵枢健康度：少年（doctor 32 次 / failures 7 条）"
    try:
        _stage = growth.stage_state()
    except Exception:  # noqa: BLE001
        _stage = None

    return {
        "stage": _stage,
        "stats": st,
        # 层分布统计条用：各层记忆数（含归档），纯计数不做降级分支
        # v6.41.58：补 pinned —— light 路径早加了、full 路径漏了，
        # 于是概览用 full 时图例看不到「★永久」（用户反馈过"永久记忆没在进度条显示"）。
        "layer_counts": {"hippo": st.get("hippo", 0), "cortex": st.get("cortex", 0),
                         "dust": st.get("dust", 0), "archive": st.get("archive", 0),
                         "pinned": st.get("pinned", 0)},
        "persona": _safe("persona", lambda: _persona_view(), {}),
        "memories": memories,
        "dreams": dreams,
        "pending": _safe("pending", brain.load_dream_pending, []),
        "mind": _safe("mind", brain.mind_state, {}),
        "mood": _safe("mood", brain.mood_now, {}),
        "emotion_arc": _safe("emotion_arc", lambda: brain.emotion_arc(7), []),
        "desires": _safe("desires", brain.desire_state, {}),
        "emotion_groups": _safe("emotion_groups", lambda: brain.EMOTION_GROUPS, {}),
        "desire_defs": _safe("desire_defs", lambda: brain.DESIRES, {}),
        "rationality": _safe("rationality", brain.rationality, {}),
        "emotion_cfg": _safe("emotion_cfg", brain.emotion_cfg, {}),
        "daily_state": _safe("daily_state", lambda: brain._daily_state(), {}),
        "last_self_review": load_config_last_review(),
        "onboarding": _safe("onboarding", brain.onboarding_state, {}),
        "readonly": bool(brain.READONLY),
        "model_tier": brain.model_tier(),
        "mode": _safe("mode", lambda: str(brain.load_config().get("mode", "auto") or "auto").lower(), "auto"),
        "review_counts": _safe("review_counts", brain.review_counts, {}),
        "persona_drift": _safe("persona_drift", lambda: brain.persona_drift(7), []),
        "emotion_alerts": _safe("emotion_alerts", lambda: brain.emotion_checks_recent(10), []),
        "dream_draft": _safe("dream_draft", brain.load_dream_draft, None),
        "mode_detail": _safe("mode_detail", lambda: brain.resolve_mode_detail(""), {}),
        "saturation": _safe("saturation", brain.saturation_report, {}),
        "affection": _safe("affection", brain.affection_state, {}),
        # v5.36 自我认知四桶：面板人格页展示与编辑（此前只有 CLI 能改）
        "self_model": _safe("self_model", brain.self_model_get, {}),
        "log_summary": _safe("log_summary", _log_summary, {"warn": 0, "error": 0}),
        # #24 当前写入者：锁文件里记的 pid/主机，多机共享记忆库时能看见另一台
        "writers": _safe("writers", brain.lock_writers, []),
        # #19 梦抽检样本（最近一次合并前后对照，未复核时面板亮提示）
        "dream_verify": _safe("dream_verify", brain.load_verify_sample, None),
        # 水位卡数据：唯一数据源 memory._water_level（与 status --json / cron 同口径）
        "water": _safe("water", brain._water_level, None),
        # 来源自检（v3.01 C-②）：报告本服务跑的是哪份代码。
        # 用户常在系统里装了多份灵枢副本（老 clone / pip 装的旧版），
        # 打开的面板可能不是仓库最新这份——前端据此亮"代码版本错位"提示。
        "source": {
            "script_dir": str(Path(__file__).resolve().parent),
            "version": _repo_version(),
        },
        # 情绪内心独白（v5.12 新增）：灵枢此刻对自己的简短态度评价（≤30 字）。
        # 纯模板 + 词表，不调 LLM；无情绪记录返回空字符串，前端据此隐藏。
        "inner_voice": _safe("inner_voice", brain.inner_voice, ""),
        # 情绪时间线（v5.12 新增）：最近 50 条自动生成的情绪事件（genesis=True），
        # 面板 emotion 页签底部的心情流水用（延迟 getattr 避免特定导入时序产生 AttributeError）。
        "emotion_timeline": _safe("emotion_timeline", lambda: getattr(brain, "emotion_timeline", lambda: [])(), []),
        # 体检历史（v5.12 新增）：最近 30 天的 doctor 跑次，按天聚合。
        # 面板"体检历史"页签的折线图用（按天统计 PASS/WARN/FAIL 分布）。
        "doctor_history": _safe("doctor_history", _doctor_history, []),
        # 健康度分数（v5.12 新增）：0-100，按最近 7 天 doctor FAIL/WARN + failures.jsonl 条数加权扣分。
        # 面板侧栏 footer 里显示的"灵枢健康度：N / 100"。
        "health_score": _safe("health_score", _health_score, 100),
        "home": str(brain.HOME),
    }


def _persona_view() -> dict:
    """完整人格 + 回归后的 state（energy/closeness 读时向基线懒回归，不写盘）。"""
    p = brain.load_persona()
    st = p.get("state") or {}
    if st:
        p["state"] = brain._state_regress(st)
    return p


def _doctor_history(days: int = 30) -> list:
    """读 doctor-history.jsonl，按天聚合最近 days 天的 doctor 跑次。

    返回 [{date, passes, warns, fails, total}] 排序（日期升序）。
    文件不存在返回空列表；JSON 坏行跳过不崩。
    """
    from datetime import datetime, timezone, timedelta
    import time as _t
    cutoff = _t.time() - days * 86400
    path = brain.HOME / "doctor-history.jsonl"
    if not path.exists():
        return []
    by_day: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = row.get("ts", 0)
        if ts < cutoff:
            continue
        date_str = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8))).strftime("%m-%d")
        if date_str not in by_day:
            by_day[date_str] = {"date": date_str, "passes": 0, "warns": 0, "fails": 0}
        # 字段名以 doctor-history 写入端为准（pass/warn/fail）；旧记录用
        # passes/warns/fails，两者都认，避免历史数据整段消失。
        # 原来只读 passes/warns/fails，而 growth.record_doctor_run 写的是
        # pass/warn/fail → 那一半记录恒贡献 0，折线图永远平。
        by_day[date_str]["passes"] += row.get("pass", row.get("passes", 0)) or 0
        by_day[date_str]["warns"] += row.get("warn", row.get("warns", 0)) or 0
        by_day[date_str]["fails"] += row.get("fail", row.get("fails", 0)) or 0
    out = []
    for d in sorted(by_day):
        r = by_day[d]
        r["total"] = r["passes"] + r["warns"] + r["fails"]
        out.append(r)
    return out


def _self_model_brief() -> dict:
    """自我认知四桶的面板摘要（v6.41.5）。

    为什么单独做截断版：light 轮询每 30s 一次，四桶全量可能有 50 条长文本
    （实测 strengths 9 + limitations 20 + uncertainties 19 + autobiography 2），
    原样塞进 light 会让轮询负载从 2.7KB 涨到十几 KB。
    面板要的是"有没有、大致是什么"，每桶取前 3 条 + 每条截 120 字足够。
    需要全文走 `brain.py persona self-model` CLI。
    """
    try:
        raw = brain.self_model_get() or {}
    except Exception as exc:  # noqa: BLE001
        brain.log_event("panel", f"self_model 读取失败：{exc}", level="warn")
        return {}
    out = {}
    for k in ("strengths", "limitations", "uncertainties", "autobiography"):
        items = raw.get(k) or []
        brief = []
        for x in items[:3]:
            s = x.get("text") if isinstance(x, dict) else str(x)
            brief.append(str(s or "")[:120])
        out[k] = {"count": len(items), "items": brief}
    return out


def _emotion_coverage_brief() -> dict:
    """情绪覆盖度的面板摘要（v6.41.15）。

    只回**判定与短文案**，不回明细列表——light 轮询是 30s 一次，
    明细（哪些象限多少条）能省则省；面板要的只是"有没有偏"。
    """
    try:
        import emotion_coverage as _ec
        rep = _ec.coverage(days=30)
        return {"total": rep.get("total", 0),
                "positive": rep.get("positive", 0),
                "negative": rep.get("negative", 0),
                "skewed": bool(rep.get("skewed")),
                "note": str(rep.get("note") or "")[:160]}
    except Exception as exc:  # noqa: BLE001
        brain.log_event("panel", f"emotion_coverage 读取失败：{exc}", level="warn")
        return {}


def _health_score() -> dict:
    """灵枢健康度详细结构：委托给 growth.health_score()，包含分数、新鲜度、上次体检日期。"""
    try:
        import growth as _growth
        return _growth.health_score()
    except Exception:
        return {"score": None, "stale": True, "never_checked": True}

        return 100



def _created_key(m: dict):
    """排序键：created 可能是坏类型（手改/LLM 产出），坏值沉底不抛异常。"""
    try:
        return float(m.get("created", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _imp_key(m: dict) -> float:
    """importance 安全转 float：坏值（None/非数字字符串/list 等）沉底为 0。"""
    try:
        return float(m.get("importance") or 0)
    except (TypeError, ValueError):
        return 0.0


def _to_num(v, default=None):
    """把请求里的值安全转 float：失败返回 default（默认 None，调用方据此走 400）。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _to_int(v, default=None):
    """把请求里的值安全转 int：失败返回 default（默认 None，调用方据此走 400）。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _log_summary() -> dict:
    """最近 200 条里 error / warn（不含 error）各自多少条，一次读取避免重复解析。"""
    recent = brain.read_logs(200, level=None)
    errs = sum(1 for r in recent if r.get("level") == "error")
    warns = sum(1 for r in recent if r.get("level") == "warn")
    return {"warn": warns, "error": errs}


def load_config_last_review() -> float:
    try:
        return float(brain.load_config().get("last_self_review", 0) or 0)
    except Exception:
        return 0


def filtered_memories(url) -> tuple[list, int]:
    """组合筛选：层 + 关键词 + 标签 + 情绪 + 重要性区间 + 时间范围 + 排序。

    面板的搜索框只做字面过滤；真正的模糊回忆走 /api/search（recall）。
    """
    qs = parse_qs(url.query)

    def one(key: str, default: str = "") -> str:
        return (qs.get(key) or [default])[0]

    layer = one("layer").strip()
    tag = one("tag").strip().lower()
    emotion = one("emotion").strip().lower()
    text = one("q").strip().lower()
    sort = one("sort", "created")
    # pending=1：只看待审核的记忆（概览页「待审核」区块跳转过来就是带这个参数）
    only_pending = one("pending", "") == "1"
    # v6.31.6：pinned=1 只看永久记忆（置顶）；layer=pin 兼容旧前端写法。
    # 「永久记忆」不是一层，而是 pinned 标记（不衰减/不归档/不淡忘/不合并/不回收），
    # 所以单独给它一个筛选维度，而不是塞进 layer 枚举里。
    only_pinned = one("pinned", "") == "1" or layer == "pin"
    if layer == "pin":
        layer = ""
    limit = _int_param(url, "limit", 200, 1, 500)
    # v6.41.45：分页偏移。此前只截 rows[:limit]，前端滚到 200 条就再没有更多
    # （"滚动加载卡住"的根因）。加 offset 后前端可滚动续拉。
    offset = _int_param(url, "offset", 0, 0, 10 ** 9)

    def num(key: str, default: float) -> float:
        try:
            return float(one(key, str(default)) or default)
        except (TypeError, ValueError):
            return default

    imp_min, imp_max = num("imp_min", 0.0), num("imp_max", 1.0)
    # 兼容「1–10 分」输入：大于 1 视为十分制
    if imp_min > 1:
        imp_min /= 10
    if imp_max > 1:
        imp_max /= 10

    days = _int_param(url, "days", 0, 0, 36500)
    since = brain.now_ts() - days * 86400 if days else 0

    rows = []
    for m in brain.load_all() + brain.load_archive():
        if layer and m.get("layer") != layer:
            continue
        if only_pinned and not m.get("pinned"):
            continue
        if only_pending and m.get("review") != "pending":
            continue
        if tag and tag not in [str(t).lower() for t in (m.get("tags") or [])]:
            continue
        if emotion and emotion not in str(m.get("emotion") or "").lower():
            continue
        if text:
            blob = " ".join([str(m.get("text", "")),
                             " ".join(str(t) for t in (m.get("tags") or [])),
                             " ".join(str(e) for e in (m.get("entities") or []))]).lower()
            if text not in blob:
                continue
        imp = _imp_key(m)
        if imp < imp_min or imp > imp_max:
            continue
        if since and _created_key(m) < since:
            continue
        rows.append(m)

    if sort == "importance":
        rows.sort(key=_imp_key, reverse=True)
    elif sort == "retention":
        rows.sort(key=lambda m: brain.retention(m), reverse=True)
    else:
        rows.sort(key=_created_key, reverse=True)
    total = len(rows)
    return [memory_view(m) for m in rows[offset:offset + limit]], total


def workspace() -> dict:
    """工作台数据汇总。任何一块读取失败都降级成空值并记日志——
    否则一个坏掉的 knowledge/notes 文件会让所有写接口在写成功之后报 400，
    前端以为失败又重试，等于重复写入。"""
    out: dict = {}
    errors: list = []

    def safe(label, fn, fallback):
        try:
            out[label] = fn()
        except Exception as exc:   # noqa: BLE001 —— 单块失败不影响其它块
            out[label] = fallback
            errors.append({"label": label, "type": type(exc).__name__})
            brain.log_event("panel", f"workspace 读取 {label} 失败：{exc}", level="error")

    safe("status", growth.growth_status, {})
    safe("knowledge", lambda: growth.list_knowledge(limit=100), [])
    safe("knowledge_stats", growth.knowledge_stats, {})
    safe("tidy", growth.tidy_state, {})
    safe("notes", lambda: growth.list_notes(limit=100), [])
    safe("note_stats", growth.note_stats, {})
    safe("skills", growth.list_skills, [])
    safe("skill_roots", growth.skill_roots, [])
    safe("skill_scan", growth.scan_skills, [])
    safe("dsh_plugins", growth.list_dsh_plugins, [])
    safe("evolution", lambda: growth.load_evolution(limit=30), [])
    safe("onboarding", brain.onboarding_state, {})
    safe("pending_knowledge", growth.knowledge_pending, [])
    out["readonly"] = bool(brain.READONLY)
    out["model_tier"] = brain.model_tier()
    if errors:
        # 只回标签和异常类型；完整的异常全文已在 log_event 里，别把本机路径/堆栈塞进 HTTP 响应
        out["workspace_errors"] = errors
    return out


def _bad_list(data: dict, *keys) -> str | None:
    """这些字段必须是数组（前端传字符串会被当成字符列表逐字拆开）。"""
    for key in keys:
        val = data.get(key)
        if val is not None and not isinstance(val, list):
            return f"{key} 必须是数组"
    return None


# 这些写端点里有只读 action：只读模式下按 action 放行（skill 的 list/check/show、
# emotion 的 now/check），别把纯查询按钮也一刀切 403
_READONLY_ACTIONS = {
    "/api/skill": {"", "list", "check", "show", "roots", "scan", "use"},
    "/api/emotion": {"", "now", "check"},
    # BUG-05 修复（v6.41.63）：设置页打开时先 POST {action:"list"} 拉 owners
    # 展示白名单——纯读，不该被只读门控 403（handler 里 list 分支已不拿写锁）。
    "/api/owners": {"", "list"},
}


def _readonly_allowed(path: str, data: dict) -> bool:
    if path == "/api/daily" and bool(data.get("dry_run")):
        return True
    if path == "/api/skill/self-review":
        return True
    allowed = _READONLY_ACTIONS.get(path)
    if allowed is None:
        return False
    return str(data.get("action") or "") in allowed


# --------------------------------------------------------------- 数据目录（查看 / 迁移）

_PTR_FILE = Path.home() / ".brain-memory" / ".home"


def _dir_size(p: Path) -> int:
    """目录体积（字节）：只统计普通文件，符号链接/不可读项跳过。"""
    total = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file() and not f.is_symlink():
                    total += f.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _home_info() -> dict:
    ptr_active = False
    try:
        ptr_active = _PTR_FILE.is_file() and bool(_PTR_FILE.read_text(encoding="utf-8").strip())
    except OSError:
        pass
    env_set = bool(os.environ.get("BRAIN_MEMORY_HOME"))
    return {
        "home": str(brain.HOME),
        "default_home": str(Path.home() / ".brain-memory"),
        "via_env": env_set,          # 环境变量指定（优先级最高，面板改不了它）
        "via_pointer": ptr_active,   # 指针文件指定（面板可改）
        "size_bytes": _dir_size(brain.HOME),
        "readonly": bool(brain.READONLY),
    }


def _migrate_home(target_raw: str) -> dict:
    """把数据目录迁移到 target：整目录复制（旧目录保留不动）+ 写指针文件。

    进程内的 brain.HOME 不切换——本进程的各模块已各自复制了 HOME，运行中切换
    会造成新旧两处混写；正确姿势是迁完提示用户重启面板/会话。指针文件对
    下一次进程生效，环境变量 BRAIN_MEMORY_HOME 仍优先。
    """
    target = Path(target_raw).expanduser().resolve()
    if not str(target.name).strip() or target_raw.strip() in ("", "/", "\\"):
        raise ValueError("目标目录不能为空")
    # LS2-121（v5.87）：Windows UNC/设备路径逃逸防护——\\\\?\\ 前缀、UNC 共享
    # （\\\\server\\share）与纯设备名一律拒绝，防止迁移目标逃出本机文件系统管辖。
    _raw_norm = target_raw.strip()
    if _raw_norm.startswith("\\\\") or _raw_norm.startswith("\\\\?\\") or "\\\\.\\" in _raw_norm:
        raise ValueError("拒绝 UNC/设备路径（\\\\server\\share 或 \\\\?\\）：请选本机盘符路径")
    if target.drive and len(target.drive) > 2:
        raise ValueError(f"拒绝非本机盘符：{target.drive}（UNC 网络共享不支持迁移）")
    if target == brain.HOME.resolve():
        raise ValueError("目标目录与当前数据目录相同")
    # ★ 目标不能落在数据目录**内部**（审计 panel_server.py:559）：
    #   `copytree(HOME, target)` 时目标若在 HOME 底下，copytree 边复制边把刚创建的
    #   目标目录自己也扫进去 → 递归膨胀，或中途 OSError 留下一份半截副本，
    #   而且此时指针文件还没写，用户会得到一个"看起来迁好了、其实不完整"的目录。
    #   CLI 的 `home move` 有这道检查（relative_to 直接拒），这里漏了。
    try:
        target.relative_to(brain.HOME.resolve())
    except ValueError:
        pass  # 不在内部，正常
    else:
        raise ValueError(
            "目标目录在数据目录内部——复制时会把目标自己也扫进去（递归膨胀）。"
            f"请选数据目录之外的路径（当前数据目录：{brain.HOME}）")
    if target.exists() and any(target.iterdir()):
        raise ValueError("目标目录已存在且非空——请选一个空目录（或先手动清理）")
    # 计划写指针的位置必须可写：指针文件永远在默认位置 ~/.brain-memory/ 下
    _PTR_FILE.parent.mkdir(parents=True, exist_ok=True)
    # 复制数据（目标已确保不存在或为空）
    shutil.copytree(brain.HOME, target, symlinks=True, dirs_exist_ok=True)
    _PTR_FILE.write_text(str(target) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "from": str(brain.HOME),
        "to": str(target),
        "pointer": str(_PTR_FILE),
        "note": "迁移完成。重启面板/新会话后生效；旧目录原样保留，确认无误后可自行删除。",
    }



def _is_private_host(h: str) -> bool:
    """是不是"这台机器自己的局域网地址"（手机从同一个 Wi-Fi 访问时用）。

    只认 RFC1918 私有段与 IPv6 本地地址；**公网 IP 一律不认**——
    面板绝不能因为 Host 写了个公网域名就放行。
    """
    try:
        ip = ipaddress.ip_address(h.strip("[]"))
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _lan_mode() -> bool:
    """是否显式开启了局域网访问（config.panel_lan）。默认 False。"""
    try:
        return bool(brain.load_config().get("panel_lan"))
    except Exception:
        return False


def _fixed_token() -> str:
    """config 里的固定口令（panel_token）。空串 = 未配置。

    v6.34.2：这个口令是**长期主凭据**——手机端页面注入它、用它调 API。
    与进程内随机 TOKEN 并列：随机 TOKEN 给本机浏览器（进程级、不落盘），
    固定口令给手机（跨进程、跨重启都有效）。
    """
    try:
        return str(brain.load_config().get("panel_token") or "").strip()
    except Exception:
        return ""


def _require_pair() -> bool:
    """是否要求手机先配对（config.panel_require_pair，默认 True）。

    默认开：面板里是整库记忆与人格档案，"同一 Wi-Fi 下谁都能读"不该是默认行为。
    想图省事关掉即可（等价于 Home Assistant 的 trusted_networks）。
    """
    try:
        v = brain.load_config().get("panel_require_pair")
        return True if v is None else bool(v)
    except Exception:
        return True


def _is_loopback_addr(addr: str) -> bool:
    """请求是不是来自本机回环（电脑自己的浏览器/侧栏）。"""
    a = (addr or "").strip()
    return a.startswith("127.") or a in ("::1", "localhost") or a.startswith("::ffff:127.")


def _lan_token_ok() -> bool:
    """局域网模式必须有**可长期使用**的固定 token。

    本机随机 TOKEN 是进程级随机的、只注入页面——手机拿不到它就没有合法凭据。
    所以局域网模式要求用户显式配 `panel_token`；没配就拒绝开局域网，
    而不是悄悄放行（那等于把整库记忆暴露给同一 Wi-Fi 下的任何人）。
    """
    try:
        return bool(str(brain.load_config().get("panel_token") or "").strip())
    except Exception:
        return False


def lan_addresses(port: int) -> list:
    """列出本机可用于手机访问的地址（供面板显示/复制）。"""
    out = []
    try:
        import socket as _s
        name = _s.gethostname()
        for info in _s.getaddrinfo(name, None, _s.AF_INET):
            ip = info[4][0]
            if _is_private_host(ip) and not ip.startswith("127."):
                url = f"http://{ip}:{port}"
                if url not in out:
                    out.append(url)
    except Exception:
        pass
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "LingShuPanel/1.0"

    def setup(self):
        super().setup()
        # 慢/坏客户端最多等 30 秒：没有这个，不读完请求体的连接能让线程永久挂住
        # （类属性 timeout 在 Python 3.13 的 BaseHTTPRequestHandler 上不生效，必须在 socket 上设置）
        self.connection.settimeout(30)

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        # 客户端刷新/关页面会把连接掐断（WinError 10053/10054），响应写不出去是正常现象，
        # 静默收尾即可——不让 ConnectionAbortedError 刷满控制台
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    # -------------------------------------------------- helpers
    def _cors_origin(self) -> str | None:
        """v6.30.4：本机页面跨端口访问时回显 CORS 头（DSH 侧栏 fetch /api/ping 场景）。

        面板此前零 CORS 头——侧栏页面源是 http://127.0.0.1:<GUI端口>（每次重启变），
        跨源 fetch 即使 200 也读不到响应体 → 侧栏永远离线。只对通过 _origin_ok()
        同款校验的本机 Origin 回显（host ∈ 127.0.0.1/localhost/::1），
        恶意域名的 Origin 一律不给 CORS 头（浏览器直接拦截读响应）。
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return None
        try:
            o = urlparse(origin)
        except ValueError:
            return None
        # v6.41.45：DSH 应用壳的页面源是 dsh-app://app（自定义协议），不是 http://127.0.0.1。
        # 不放行它，侧栏 fetch /api/ping 就永远拿不到 CORS 头 → 面板被误报离线。
        # 安全：dsh-app:// 只有本机 DSH 应用能发，外部浏览器无法访问该协议；
        # Host 校验（必须 loopback）在 _origin_ok 里照旧生效。
        if (o.scheme or "").lower() == "dsh-app":
            return origin
        if (o.hostname or "").lower() in ("127.0.0.1", "localhost", "::1"):
            return origin
        return None

    def _gzip_body(self, body: bytes, ctype: str) -> tuple[bytes, bool]:
        """按需 gzip。返回 (body, 是否已压缩)。

        v6.35.2：面板是 467KB 的单文件（样式/脚本全内联），文本压缩率极高——
        手机走 Wi-Fi 时明文传输是"一直加载"的主因之一。
        只压文本类；png/ico 已是压缩格式，再压会变大。
        """
        try:
            accept = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" not in accept or len(body) < 1024:
                return body, False
            ct = (ctype or "").lower()
            # 只压文本；二进制跳过
            if not any(k in ct for k in ("text", "json", "javascript", "xml", "svg")):
                return body, False
            import gzip as _gz
            # v6.35.2：按内容哈希缓存压缩结果。面板首页 545KB，每次请求都重压
            # 会吃 100~200ms CPU（实测 TTFB 从 6ms 涨到近 2s，得不偿失）。
            # 内容有 ETag 天然稳定，缓存命中率极高。
            import hashlib as _hl
            _key = _hl.sha256(body).hexdigest()[:20]
            _cache = getattr(type(self), "_gzip_cache", None)
            if _cache is None:
                _cache = {}
                type(self)._gzip_cache = _cache
            if _key in _cache:
                return _cache[_key], True
            packed = _gz.compress(body, 6)
            if len(_cache) > 8:
                _cache.clear()
            _cache[_key] = packed
            # 压缩没收益就不压（小响应常有这情况）
            return (packed, True) if len(packed) < len(body) - 64 else (body, False)
        except Exception:
            return body, False

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None, etag: str | None = None):
        # 客户端刷新/关页面会立刻掐断连接，此时 send_response/write 都会抛
        # ConnectionAbortedError(WinError 10053)/BrokenPipeError。这是常态，不是故障：
        # 整个响应写出过程兜底吞掉并标记关闭连接，绝不打印 traceback（否则控制台被刷屏）。
        try:
            # v6.33.1（面板建议 C4）：静态响应的 ETag / If-None-Match → 304 空体。
            # 为什么值得做：面板外壳是 488KB 的单文件 HTML，浏览器每次刷新/侧栏重开
            # 都全量重传。token 在进程内稳定 → 注入后的内容也稳定，天然适合 ETag。
            # 注意：304 不能带 Content-Length/body，且仍要回 CORS（跨端口页面要读状态）。
            if etag and code == 200:
                inm = (self.headers.get("If-None-Match") or "").strip()
                if inm and inm == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    _co0 = self._cors_origin()
                    if _co0:
                        self.send_header("Access-Control-Allow-Origin", _co0)
                        self.send_header("Vary", "Origin")
                    self.end_headers()
                    return
            self.send_response(code)
            if etag:
                # no-cache 而不是 no-store：允许缓存但每次都要协商（内容变了立刻生效）
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Type", ctype)
            # v6.35.2：文本类按需 gzip。手机走 Wi-Fi 时 467KB 明文是加载慢的主因。
            # 注意顺序：必须先压缩再写 Content-Length，且要带 Vary —— 否则
            # 缓存/CDN 会把压缩版发给不支持 gzip 的客户端。
            _body, _gz = self._gzip_body(body, ctype)
            if _gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(_body)))
            if not etag:
                self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")  # 防止把响应当 HTML 解析
            self.send_header("Referrer-Policy", "no-referrer")
            _co = self._cors_origin()
            if _co:
                # 本机跨端口页面（DSH 侧栏）：回显来源 + 允许携带的凭据头
                self.send_header("Access-Control-Allow-Origin", _co)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            # 页面有内联 <script>/<style>，明确放开；其余资源只能同源，禁止外链脚本/图片域名
            # v6.30.6：frame-ancestors 放行本机 http 源——DSH 侧栏 iframe 从
            # http://127.0.0.1:<GUI端口> 嵌面板，'self' 只认 8765 自己 → 侧栏里
            # iframe 被 CSP 整个拒绝 → 图标在、点进去空白（实测坐实）。
            # 安全边界：恶意网站不是本机 http 源，host 校验 + 本机源白名单照样挡。
            # v6.30.8 真因：**iframe 导航请求不带 Origin 头**——之前按 Origin
            # 决定 frame-ancestors，iframe 永远拿到 'self' → 被 CSP 拒 → 白屏。
            # 现在**无条件**放行本机 http 源（端口每次重启都变，必须用通配）。
            # 风险控制：面板 API 仍需 token；点击劫持面限于本机回环页面。
            # v6.30.9 真因（用户控制台实证）：DSH 桌面端父页面是
            # **dsh-app://app**（Electron 自定义协议），不是 http://127.0.0.1:*！
            # 所以 frame-ancestors 必须放行 `dsh-app:` 这个 scheme，
            # 否则 iframe 永远被拒 → 白屏。
            # v6.33.12：**去掉 `http://[::1]:*`**。CSP 规范里 host-source 的端口
            # 通配符只对"主机名"形式成立，IPv6 字面量 `[::1]:*` 会被判为非法源表达式，
            # 浏览器控制台报 "frame-ancestors does not support the source expression
            # 'http://[::1]:*'" 并**整条指令失效**（等于点击劫持防护没了）。
            # 需要 IPv6 回环时用不带端口的形式 `http://[::1]`（等价于任意端口）。
            # v6.34.1：**彻底去掉 IPv6 回环**。上一版把 `http://[::1]:*` 改成
            # `http://[::1]` 以为去掉端口就合法——实测 Chrome 仍然拒绝：
            #   "frame-ancestors does not support the source expression 'http://[::1]'"
            # 原因是 CSP 的 host-source 语法本就不接受 IPv6 字面量（[::1] 不是合法 host）。
            # 后果很严重：一条非法源会让**整条 frame-ancestors 失效**，
            # 等于点击劫持防护完全关掉（静默失效，没有任何报错提示用户）。
            # 取舍：IPv6 回环作父页面极罕见（DSH 侧栏是 dsh-app: 或 127.0.0.1），
            # 去掉它换来整条指令有效，是净收益。
            _fa = "'self' dsh-app: http://127.0.0.1:* http://localhost:*"
            # v6.32.4（LS3-232）：补 form-action / base-uri。
            # form-action 不继承 default-src——缺它时面板脚本可写
            # <form action="https://evil"> 把注入的 token 通过表单外带；
            # base-uri 缺失则可被 <base> 改写相对地址劫持后续请求。
            self.send_header("Content-Security-Policy",
                             # v6.33.7：script-src 加 'self' —— 原来只有 'unsafe-inline'，
                             # 导致 PWA 的 /sw.js（同源 worker）被拦：
                             # "Creating a worker from 'http://127.0.0.1:8765/sw.js' violates
                             #  script-src 'unsafe-inline'"（worker-src 未设时回退到 script-src）。
                             # 加 worker-src 'self' 双保险（显式声明优先于回退）。
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "worker-src 'self'; "
                             "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                             "form-action 'self'; base-uri 'self'; "
                             f"frame-ancestors {_fa}")  # 防恶意网页 iframe 嵌入面板（点击劫持）
            self.end_headers()
            if body:
                self.wfile.write(_body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except OSError as exc:
            # 其余 OSError（如 10054 被对端重置）同样是客户端侧问题，静默收尾
            self.close_connection = True
            brain.log_event("panel", f"响应写出失败（客户端已断开）：{exc}", level="info")

    def _json(self, obj, code: int = 200, headers: dict | None = None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), headers=headers)

    def _log_write_failure(self, label: str, exc: Exception, code: int) -> None:
        """写接口的文件系统异常（占用/权限/冲突）落到运行日志，面板「日志」页可溯源。

        str(exc) 含本机路径——日志里要全貌，HTTP 响应里只给通用文案。
        日志本身绝不当崩溃源：写失败降级为 stderr，不影响错误响应的返回。
        """
        try:
            brain.log_event("panel", f"POST {getattr(self, 'path', '?')} {label}",
                            level="warn", detail=str(exc)[:300], code=code)
        except Exception:
            print(f"[面板] {label}: {exc}", file=sys.stderr)

    def _body(self):
        """读并解析 JSON 请求体。

        返回 dict = 正常；返回 None = 已经回了错误响应（调用方直接 return），
        绝不再把"解析失败"当成空对象放过去——否则非法请求会被当成合法空操作。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:  # 负的 Content-Length 视为空请求体
            return {}
        if length > 2_000_000:
            self._json({"error": "请求体过大"}, 413)
            self.close_connection = True
            return None
        try:
            raw = self.rfile.read(length).decode("utf-8-sig")
        except Exception:
            self._json({"error": "无法读取请求体"}, 400)
            return None
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
        except Exception:
            self._json({"error": "请求体不是合法 JSON"}, 400)
            return None
        if not isinstance(obj, dict):
            self._json({"error": "请求体必须是 JSON 对象"}, 400)
            return None
        return obj

    def _origin_ok(self) -> bool:
        """只接受本机页面的请求，挡住跨站表单与 DNS rebinding。

        Host 必须是 127.0.0.1/localhost——否则恶意域名解析到 127.0.0.1 后，
        浏览器会把它当成同源，从而读走全部记忆。
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):       # IPv6：[::1]:8765
            host = host.split("]")[0] + "]"
        else:
            host = host.split(":")[0]
        if host not in ("127.0.0.1", "localhost", "[::1]", "::1"):
            # v6.33.15：局域网模式下，手机用 "192.168.x.x:8765" 访问，Host 是私有 IP。
            # 只放行 RFC1918/链路本地地址；公网 IP 与域名照旧拒绝（防 DNS rebinding）。
            if not (_lan_mode() and _is_private_host(host)):
                return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        # v6.30.4：放行本机任意端口的页面（DSH 侧栏 iframe/fetch 场景）。
        # 背景：DSH Web GUI 端口每次重启都变（6449/12224/3799…），侧栏 fetch
        # /api/ping 时 Origin 是 http://127.0.0.1:<gui端口>——旧白名单只认
        # 面板自己的 8765 → 全部 403，侧栏永远显示"面板未在运行"
        # （面板明明活着——2026-12-10 实测坐实的第四处真凶）。
        # 安全边界不变：① Host 校验照旧（非本机 loopback 直接拒）；
        # ② Origin 的 host 必须也是 127.0.0.1/localhost/[::1]——DNS rebinding
        #   攻击的 Origin host 是恶意域名（解析到 127.0.0.1），host 校验在这里
        #   照样把它挡住；恶意网页里的跨源 fetch 同理。
        try:
            o = urlparse(origin)
        except ValueError:
            return False
        # v6.41.45：DSH 应用壳源是 dsh-app://app，同样放行（Host 已校验为 loopback）。
        if (o.scheme or "").lower() == "dsh-app":
            return True
        o_host = (o.hostname or "").lower()
        return o_host in ("127.0.0.1", "localhost", "::1")

    def _is_local_console(self) -> bool:
        """这个请求是不是"电脑自己"（本机浏览器 / DSH 侧栏）。

        两个条件都要满足：
          ① 连接来自回环地址（不是外部设备）
          ② Host 头也是回环（127.0.0.1 / localhost / [::1]）
        只判 ① 不够：手机经代理或端口转发进来时地址可能显示成本机，
        那时 Host 仍是局域网 IP，这里靠 ② 把它正确归为"外部设备"。
        """
        if not _is_loopback_addr(self.client_address[0]):
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host.split("]")[0] + "]"
        else:
            host = host.split(":")[0]
        return host in ("127.0.0.1", "localhost", "[::1]", "::1", "")

    COOKIE_NAME = "lingshu_device"

    def _cookie_token(self) -> str:
        """从 Cookie 读设备令牌（v6.39.0）。

        页面导航只能带 Cookie，带不了 Authorization——这是"刷新还要重输码"的根因。
        """
        try:
            raw = self.headers.get("Cookie") or ""
            for part in raw.split(";"):
                k, _, v = part.strip().partition("=")
                if k == self.COOKIE_NAME and v:
                    return v.strip()
        except Exception:
            pass
        return ""

    def _token_ok(self) -> bool:
        """所有 API 请求必须带正确 token（页面注入，非浏览器可借机偷读）。

        正式 token（TOKEN）只随内置首页/默认面板下发；第三方 iframe 面板用
        「当日滚动派生 token」：由主 TOKEN 对日期做 HMAC 派生，逐日失效，
        泄露面被限制在当天且不进浏览器历史的是完整长期凭据。
        """
        got = ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
        # v6.39.0：**Cookie 也要认**。为什么必须加：
        # 页面导航（GET /）浏览器带不了自定义 Authorization 头，只能带 Cookie。
        # 于是服务端无法判断"这台设备到底配对过没有"，只能无条件注入 NEED_PAIR，
        # 前端又靠 localStorage 兜底——而手机浏览器（微信内置/无痕模式）
        # 经常不持久化 localStorage，结果就是"配对后一刷新还要再输码"（用户实测）。
        # 改用 Cookie 后：浏览器自动携带 → 服务端 GET / 时就能认出已配对设备。
        if not got:
            got = self._cookie_token()
        if hmac.compare_digest(got.encode("utf-8"), TOKEN.encode("utf-8")):
            return True
        # v6.34.2：config.panel_token（固定口令）也是合法主凭据。
        # 为什么必须有这条：手机页面注入的是它（不是进程内随机 TOKEN），
        # 不认的话手机打开了页面却每个 API 都 403。
        _ft = _fixed_token()
        if _ft and hmac.compare_digest(got.encode("utf-8"), _ft.encode("utf-8")):
            return True
        # v6.34.0：已配对设备的长期令牌（扫码换来的），**只给读权限**。
        if got:
            _dev = panel_devices.verify_token(got, brain.HOME)
            if _dev is not None:
                try:
                    panel_devices.touch_ip(_dev.get("id"), brain.HOME,
                                           self.client_address[0])
                except Exception:
                    pass
                return True
        # 派生 iframe token：SHA256(TOKEN || YYYY-MM-DD) 前 32 位，逐日轮换
        day = time.strftime("%Y-%m-%d", time.localtime())
        digest = hashlib.sha256((TOKEN + "|" + day).encode("utf-8")).hexdigest()[:32]
        # encode 成 bytes 再比：非 ASCII header（恶意/异常客户端）直接传 str 会让
        # compare_digest 抛 TypeError，且 do_POST 的鉴权调用不在 try 里，会断连
        return hmac.compare_digest(got.encode("utf-8"), digest.encode("utf-8"))

    def _token_full(self) -> bool:
        """v6.32.4（LS3-231）：**只认主 TOKEN**——写接口专用。

        背景：第三方面板（云端市场装的）拿的是「当日派生 token」，而
        `_token_ok()` 对它放行；`do_POST` 又复用 `_token_ok()` →
        一个第三方 iframe 面板就能调全部写接口（purge / restore / 删除记忆）。
        派生 token 的定位本该是"只读预览"，这里把读写权限真正分开：
          · 读接口 → `_token_ok()`（主 token 或派生 token 都行）
          · 写接口 → `_token_full()`（只认主 token）
        内置面板与 CLI 拿的是主 TOKEN，行为不变。
        """
        auth = self.headers.get("Authorization") or ""
        got = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if hmac.compare_digest(got.encode("utf-8"), TOKEN.encode("utf-8")):
            return True
        # v6.34.2：固定口令等同主 token（手机端就是靠它写操作的）。
        _ft = _fixed_token()
        return bool(_ft) and hmac.compare_digest(got.encode("utf-8"), _ft.encode("utf-8"))

    # -------------------------------------------------- routes
    def do_OPTIONS(self):
        """v6.30.4：CORS 预检。DSH 侧栏（本机 GUI 端口）跨源 fetch 时浏览器先发
        OPTIONS；必须 204 + CORS 头，否则预检失败、正式请求根本不发。
        只对 _cors_origin() 认可的本机 Origin 放行，恶意域名照旧无响应头。"""
        try:
            _co = self._cors_origin()
            self.send_response(204 if _co else 403)
            if _co:
                self.send_header("Access-Control-Allow-Origin", _co)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        _touch_activity()
        # 与 do_POST 对齐的兜底：任意一条数据损坏都不能让整个接口断连无响应
        try:
            self._route_get()
        except FileExistsError as exc:
            print(f"[面板] 文件已存在: {exc}", file=sys.stderr)
            self._json({"error": "同名文件已存在"}, 409)
        except PermissionError as exc:
            print(f"[面板] 文件被占用: {exc}", file=sys.stderr)
            self._json({"error": "文件被占用或没有写入权限"}, 400)
        except (ValueError, KeyError) as exc:
            self._json({"error": str(exc)}, 400)
        except Exception:
            import traceback
            # 不再 print_exc 刷控制台：完整堆栈进运行日志（面板「日志」页可看）
            brain.log_event("panel", "GET 接口内部错误", level="error",
                            trace=traceback.format_exc()[-800:])
            self._json({"error": "面板内部错误，详情见运行日志"}, 500)

    def _route_get(self):
        # v6.41.71（FIX-07 静态检查发现）：GET 路由里原本没有 `data`，但
        # /api/trash、/api/self-check、/api/persona/snapshots/delete、/trim
        # 里写了 `(data or {}).get(...)` → 走到就是 NameError（这几个页面功能
        # 一直报"面板内部错误"）。GET 无请求体，这里给个空 dict 兜底。
        data = {}
        # Host/Origin 校验必须前置：任何 GET 响应都可能含 TOKEN（首页/面板 HTML），
        # 校验放后面就等于先让恶意站点的 DNS rebinding 请求拿到 token 再 403
        if not self._origin_ok():
            self._json({"error": "forbidden"}, 403)
            return
        url = urlparse(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            # 始终下发内置默认面板作为「外壳」：外壳启动时拉 /api/panels，若激活了
            # 自定义面板就用 iframe 热加载它（as_page=1 注入 token）——这样
            # 「面板管理」按钮永远可用、iframe 崩了只崩自身、出错自动回退默认。
            html = ASSETS / "panel.html"
            if not html.exists():
                self._send(404, b"panel.html missing", "text/plain; charset=utf-8")
                return
            content = html.read_bytes().decode("utf-8")
            active = panels._active_name()
            # 注入激活面板名（default/None 都算默认）：外壳据此决定是否挂 iframe
            active_js = json.dumps({"panel": active or "default"}, ensure_ascii=False)
            content = content.replace("</head>",
                                      f'<script>window.__LINGSHU_ACTIVE__ = {active_js};</script>\n</head>', 1)
            # v6.35.0：token 注入分三种情况（见文件头注释）。
            # 关键：局域网 + 要求配对时**绝不注入真实 token**——否则页面详情里就能
            # 捞到凭据，配对形同虚设（实测过：未配对设备靠页面里的 token 读走 443 条记忆）。
            _need_pair = False
            if _lan_mode() and _require_pair() \
                    and not self._is_local_console():
                # v6.39.0：**先看 Cookie**。页面导航带不了 Authorization，
                # 只能带 Cookie——所以这里认得出"这台设备已配对"就不要再拦，
                # 否则用户每刷新一次都得重输 6 位码（用户实测报的就是这个）。
                _ck = self._cookie_token()
                _paired_ok = bool(_ck) and (panel_devices.verify_token(_ck, brain.HOME)
                                            is not None)
                if not _paired_ok:
                    _need_pair = True
            if _need_pair:
                content = content.replace("/*__PANEL_TOKEN__*/", "")
                content = content.replace(
                    "</head>",
                    "<script>window.__LS_NEED_PAIR__ = true;</script>\n</head>", 1)
            else:
                # 注入随机 token：页面里每个 API 请求都会带上，杜绝无 Origin 直连偷读
                content = content.replace("/*__PANEL_TOKEN__*/", TOKEN)
                # R5-02：再注入「当日派生 token」，供第三方 iframe 加载时用。
                # 派生 token 只读、逐日轮换，避免把主 TOKEN 拼进第三方面板 URL。
                _day_p = time.strftime("%Y-%m-%d", time.localtime())
                _derived_p = hashlib.sha256(
                    (TOKEN + "|" + _day_p).encode("utf-8")).hexdigest()[:32]
                content = content.replace(
                    "</head>",
                    '<script>window.PANEL_DERIVED_TOKEN="%s";</script>\n</head>'
                    % _derived_p, 1)
            _body = content.encode("utf-8")
            # v6.33.1（C4）：内容哈希作 ETag——激活面板名/token 变了才会变，
            # 正常刷新命中 304，省掉 488KB 全量重传。
            _etag = '"%s"' % hashlib.sha256(_body).hexdigest()[:32]
            # 破除旧页面缓存：追加一个静态标记后再算 ETag，
            # 老浏览器里的旧设置页会因哈希变化重新拉取一次。
            _body = _body + b'<!-- panel cache-bust: settings-fix -->'
            _etag = '"%s"' % hashlib.sha256(_body).hexdigest()[:32]
            self._send(200, _body, "text/html; charset=utf-8", etag=_etag)
            return
        if path == "/manifest.webmanifest":
            # v6.32.8（LS3-176）：PWA manifest——支持"添加到主屏幕"。
            # 动态生成而不是静态文件：图标路径与应用名要跟当前版本一致。
            import json as _json_pwa
            try:
                _ver = _repo_version()
            except Exception:
                _ver = ""
            man = {
                "name": "灵枢", "short_name": "灵枢",
                "description": "类脑持久记忆 · 人格 · 成长",
                "start_url": "/", "scope": "/", "display": "standalone",
                "background_color": "#0f0f12", "theme_color": "#0f0f12",
                "lang": "zh-CN", "version": _ver,
                # v6.34.5：图标尺寸必须与**真实文件**一致，否则浏览器报
                # "Resource size is not correct - typo in the manifest?"。
                # 以前两条都指向 /icon.png（实际 128px），声明的 192/512 是假的。
                "icons": [
                    {"src": "/icon.png?size=192", "sizes": "192x192",
                     "type": "image/png", "purpose": "any"},
                    {"src": "/icon.png?size=512", "sizes": "512x512",
                     "type": "image/png", "purpose": "any maskable"},
                ],
            }
            self._send(200, _json_pwa.dumps(man, ensure_ascii=False).encode("utf-8"),
                       "application/manifest+json; charset=utf-8")
            return
        if path == "/sw.js":
            # v6.32.8（LS3-176）：最小 service worker。
            # **刻意不做内容缓存**——面板数据实时性比离线可用重要（缓存旧记忆比没网更糟）。
            # 只做"注册即满足 PWA 可安装条件"的最小实现：install 直接激活、
            # fetch 全部走网络（不拦截），离线时浏览器显示自带的离线页。
            sw = (
                "// 灵枢面板 service worker（v6.32.8）\n"
                "self.addEventListener('install', () => self.skipWaiting());\n"
                "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
                "// 不拦截 fetch：数据必须实时，缓存旧记忆比离线不可用更危险\n"
            )
            self._send(200, sw.encode("utf-8"), "application/javascript; charset=utf-8")
            return
        if path == "/icon.png":
            # 面板左上角 brand 图标（由 make_icon.py 生成）。走独立路由而不是内联
            # data-URI：图标可能被替换，独立文件能靠缓存头区分新旧。
            # v6.34.5：?size=192/512 返回 PWA 专用尺寸（manifest 里声明的），
            # 无参数仍是面板左上角品牌的 128px。
            _q = parse_qs(urlparse(self.path).query)
            _sz = (_q.get("size") or [""])[0].strip()
            icon = ASSETS / "lingshu-icon.png"
            if _sz in ("192", "512"):
                _cand = ASSETS / f"lingshu-icon-{_sz}.png"
                if _cand.is_file():
                    icon = _cand
            try:
                if icon.is_file():
                    _st = icon.stat()
                    self._send(200, icon.read_bytes(), "image/png",
                               etag='"%x-%x"' % (int(_st.st_mtime), _st.st_size))
                    return
            except OSError:
                pass
            self._send(404, b"icon missing", "text/plain; charset=utf-8")
            return
        if path == "/api/sse-ticket":
            # v6.33.3：换一张一次性 SSE 票据（前端带 Authorization 头来取，
            # 拿到后用 ?ticket= 连 EventSource——票据 30 秒有效且只能核销一次）。
            if not self._token_full():
                self._json({"error": "forbidden"}, 403)
                return
            self._json({"ticket": _make_sse_ticket(), "ttl": int(_SSE_TICKET_TTL)})
            return
        if path == "/api/events":
            # SSE-SPEED（v5.51）：概览推送通道——情绪/水位变化秒级到面板，
            # 替代 30s 轮询。推的就是 light 概览包；间隔 5s 采样，值不变不发帧。
            # 前端 EventSource 断线自动回退 30s 轮询（core.js），零风险。
            # EventSource 无法带 Authorization header——接受 ?token= 查询串等价校验
            if not self._origin_ok():
                self._json({"error": "forbidden"}, 403)
                return
            qs_ev = parse_qs(urlparse(self.path).query)
            # v6.33.3：**不再接受 ?token= 主凭据**（会进历史/代理日志）。
            # 要么带 Authorization 头（能带头的客户端），要么用一次性票据。
            _ok = self._token_ok() or _consume_sse_ticket((qs_ev.get("ticket") or [""])[0])
            if not _ok:
                self._json({"error": "forbidden"}, 403)
                return
            _touch_activity()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            _last_payload = None
            _last_send = 0.0
            try:
                deadline = time.time() + 240   # 最长挂 4 分钟，客户端 EventSource 自动重连
                while time.time() < deadline:
                    if getattr(self.server, "_shutting_down", False):
                        break
                    time.sleep(5)
                    _touch_activity()
                    try:
                        payload = json.dumps(overview(light=True), ensure_ascii=False)
                    except Exception as _e:
                        brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                        continue
                    if payload != _last_payload:
                        self.wfile.write(f"event: overview\ndata: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        _last_payload = payload
                        _last_send = time.time()
                    elif time.time() - _last_send > 30:
                        # 保活帧：代理/浏览器 30s 无数据会断流
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        _last_send = time.time()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass   # 客户端断开：正常结束，EventSource 会重连
            finally:
                _touch_activity()
            return
        if path == "/api/alive":
            # 长轮询保活：按住最多 25 秒再返回，页面收到后立刻再发一条。
            # 它不受浏览器"后台定时器节流"影响（不是 timer），所以标签页还在就一定连着。
            if not self._origin_ok():
                self._json({"error": "forbidden"}, 403)
                return
            _touch_activity()
            _OPEN_ALIVE[0] += 1
            try:
                deadline = time.time() + 25
                while time.time() < deadline:
                    if getattr(self.server, "_shutting_down", False):
                        break
                    time.sleep(0.5)
            finally:
                _OPEN_ALIVE[0] = max(0, _OPEN_ALIVE[0] - 1)
                _touch_activity()
            self._json({"ok": True, "app": "lingshu-panel"})
            return
        if path == "/api/export":
            # v6.32.3（LS3-179）：概览页"导出全部记忆 md"直达。
            # 与 CLI `export --format md` 同口径：分节列出四层，人可读。
            import memory as _mem_e
            layers = [("hippo", "短期（海马体）"), ("cortex", "长期（新皮层）"),
                      ("dust", "淡忘区"), ("archive", "冷归档")]
            lines = ["# 灵枢记忆库导出", "",
                     "- 导出时间：" + time.strftime("%Y-%m-%d %H:%M"),
                     "- 数据目录：`%s`" % brain.HOME, ""]
            for lk, lt in layers:
                recs = _mem_e.load_archive() if lk == "archive" else [m for m in _mem_e.load_all() if m.get("layer") == lk]
                recs.sort(key=lambda m: float(m.get("created") or 0), reverse=True)
                lines.append("## %s（%d 条）" % (lt, len(recs)))
                lines.append("")
                for m in recs:
                    star = "★" * max(1, round(float(m.get("importance") or 0.5) * 5))
                    lines.append("### %s %s" % (star, str(m.get("gist") or (m.get("text") or "")[:40])))
                    lines.append("")
                    lines.append(str(m.get("text") or ""))
                    lines.append("")
                    lines.append("- id: `%s` · %s · %s" % (
                        m.get("id"), time.strftime("%Y-%m-%d %H:%M", time.localtime(float(m.get("created") or 0))),
                        "、".join(m.get("tags") or [])))
                    lines.append("")
            body = "\n".join(lines)
            self._send(200, body.encode("utf-8"), "text/markdown; charset=utf-8",
                       headers={"Content-Disposition": 'attachment; filename="lingshu-memories.md"'})
            return
        if path == "/api/diag":
            # v6.31.1：服务端自检端点（面板在跑时可访问）。
            # 返回 Python 版本 / HOME 可写 / 端口 / 启动时间，供侧栏诊断用。
            import sys as _sys, platform as _plat
            try:
                _w = os.access(str(brain.HOME), os.W_OK)
            except Exception:
                _w = None
            self._json({
                "ok": True,
                "python": _sys.version.split()[0],
                "platform": _plat.system(),
                "home": str(brain.HOME),
                "home_writable": _w,
                "readonly": brain.READONLY,
                # v6.41.71（FIX-07）：原式引用未定义的 _IDLE_LIMIT_S，靠
                # `"_IDLE_LIMIT_S" in dir()` 兜底恒为 None → 永远不给 uptime。
                # 这里用进程启动时刻（模块级 _LAST_ACTIVITY[0] 的初值即导入时刻）。
                "uptime_s": int(time.time() - _BOOT_TS),
            })
            return
        if path == "/api/ping":
            # 闸门对 ping 放行，所以这里自己补一次 Host/Origin 校验（防 DNS rebinding）
            if not self._origin_ok():
                self._json({"error": "forbidden"}, 403)

            # 启动器/页面心跳用。**故意不校验 token**：调用方在探测阶段还不知道 token，
            # 而且它只回"活着 + 端口"，不含任何记忆内容。
            _touch_activity()
            # LS2-125（v5.92）：附运行时内存占用与存活线程数（运维诊断，无记忆内容）
            _runtime = {}
            try:
                import threading as _th
                _runtime["threads"] = _th.active_count()
                try:
                    import resource as _res  # noqa: F401
                except ImportError:
                    pass
                # Windows 无 psutil：用 ctypes 查进程工作集（仅诊断用，失败忽略）
                if os.name == "nt":
                    # LS5-FIX（6.13.1）：GetProcessMemoryInfo 真正的宿主是 psapi.dll
                    # （kernel32 里没有这个导出——之前每轮 /api/ping 都 AttributeError，
                    # 近 4h 刷了 113 条 warn）。同时必须给函数设 restype/argtypes，
                    # 否则 ctypes 按默认 int 推断在 64 位下会失败。
                    import ctypes as _ct
                    from ctypes import wintypes as _wt
                    class _PMC(_ct.Structure):
                        _fields_ = [("cb", _wt.DWORD), ("PageFaultCount", _wt.DWORD),
                                    ("PeakWorkingSetSize", _ct.c_size_t),
                                    ("WorkingSetSize", _ct.c_size_t),
                                    ("QuotaPeakPagedPoolUsage", _ct.c_size_t),
                                    ("QuotaPagedPoolUsage", _ct.c_size_t),
                                    ("QuotaPeakNonPagedPoolUsage", _ct.c_size_t),
                                    ("QuotaNonPagedPoolUsage", _ct.c_size_t),
                                    ("PagefileUsage", _ct.c_size_t),
                                    ("PeakPagefileUsage", _ct.c_size_t)]
                    _pmc = _PMC()
                    _pmc.cb = _ct.sizeof(_PMC)
                    _gpm = None
                    for _dll in ("psapi", "kernel32"):
                        try:
                            _fn = getattr(_ct.windll, _dll).GetProcessMemoryInfo
                        except (AttributeError, OSError):
                            continue
                        _fn.restype = _wt.BOOL
                        _fn.argtypes = [_wt.HANDLE, _ct.POINTER(_PMC), _wt.DWORD]
                        _gpm = _fn
                        break
                    if _gpm is not None and _gpm(
                            _ct.windll.kernel32.GetCurrentProcess(),
                            _ct.byref(_pmc), _pmc.cb):
                        _runtime["rss_mb"] = round(_pmc.WorkingSetSize / 1024 / 1024, 1)
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            self._json({"ok": True, "app": "lingshu-panel",
                        "port": int(self.server.server_address[1]),
                        "pid": os.getpid(), **_runtime})
            return
        if path in ("/favicon.ico", "/apple-touch-icon.png"):
            # 浏览器自动请求。优先返回真图标（assets/lingshu.ico，由 make_icon.py 生成），
            # 没有才退回透明 1x1 PNG（避免控制台刷 404）。
            # 原来这里恒返回透明 PNG，标签页图标就是空白（用户反馈"图标白了"）。
            ico = ASSETS / "lingshu.ico"
            try:
                if ico.is_file():
                    _st2 = ico.stat()
                    self._send(200, ico.read_bytes(), "image/x-icon",
                               etag='"%x-%x"' % (int(_st2.st_mtime), _st2.st_size))
                    return
            except OSError:
                pass
            self._send(200, bytes.fromhex(
                "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
                "0000000d4944415478da63fcffff3f030005fe02fea72d1e480000000049454e44ae426082"),
                "image/png")
            return
        # 读取接口同样要校验来源 + token：记忆是隐私数据，不能被任意页面/进程读走
        # /api/ping 免鉴权：启动器用它判断"面板是否已在跑"，那时它还拿不到 token
        # （token 随进程随机生成、只注入页面）。它只回 app/port/pid，无记忆内容。
        # LS-058 (v5.58)：/api/panels/file 用于 iframe 加载，浏览器原生 <iframe> src 无法自定义 Request Headers。
        # 增加对安全 URL query token 的等价鉴权（同 /api/events 一样支持 ?token=）。
        def _file_token_valid():
            if self._token_ok():
                return True
            qs_t = (parse_qs(url.query).get("token") or [""])[0].strip()
            if not qs_t:
                return False
            day = time.strftime("%Y-%m-%d", time.localtime())
            derived = hashlib.sha256((TOKEN + "|" + day).encode("utf-8")).hexdigest()[:32]
            return hmac.compare_digest(qs_t.encode("utf-8"), TOKEN.encode("utf-8")) or hmac.compare_digest(qs_t.encode("utf-8"), derived.encode("utf-8"))

        if (path.startswith("/api/") and path != "/api/ping"
                and (not self._origin_ok() or (path != "/api/panels/file" and not self._token_ok()) or (path == "/api/panels/file" and not _file_token_valid()))):
            self._json({"error": "forbidden"}, 403)
            return
        if path == "/api/overview":
            qs = parse_qs(url.query)
            light = (qs.get("light") or ["0"])[0] in ("1", "true", "yes")
            # LS2-133（v5.87）：概览 5 秒短效缓存——面板定时轮询同一 light 档时
            # 复用上次统计结果，省掉重复读盘计数（大库时 overview 每次数百 ms）。
            global _OVERVIEW_CACHE
            try:
                _ck = ("light" if light else "full")
                _c = _OVERVIEW_CACHE.get(_ck)
                if _c and (time.time() - _c["ts"]) < 5.0:
                    self._json(_c["data"])
                    return
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            _ov = overview(light=light)
            try:
                _OVERVIEW_CACHE[("light" if light else "full")] = {"ts": time.time(), "data": _ov}
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            self._json(_ov)
            return
        if path == "/api/insights":
            # v3.36 运行洞察：一次聚合上下文账单 / 原文库 / 收尾 / 鉴权 / 嵌入。
            # light=1 时跳过最重的上下文账单（面板定时刷新用）。
            try:
                import insights
                qs = parse_qs(url.query)
                light = (qs.get("light") or ["0"])[0] in ("1", "true", "yes")
                self._json(insights.build(light=light))
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            return
        if path == "/api/self-update":
            # auto=1：面板打开时的自动检查，只读缓存、绝不联网（毫秒返回，不会卡页面）
            # refresh=1：用户手动点「检查更新」，真拉远程源并刷新缓存
            qs = parse_qs(url.query)
            auto = (qs.get("auto") or ["0"])[0] in ("1", "true", "yes")
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            src_pref = (qs.get("source") or [""])[0].strip().lower()
            if src_pref not in ("npm", "git"):
                src_pref = ""
            res = growth.update_check("lingshu", force_pull=refresh, auto=auto)
            # 透出源类型（dev/remote/installed/none）与源目标路径，供前端确认框展示。
            # 注意：这里不能再 force_pull=refresh——update_check 刚拉过一遍远程并写了
            # 缓存，再来一遍等于把整条 Gitee/GitHub 拉取链路跑两次，手动检查必然超时。
            if isinstance(res, dict) and res.get("cached") is not False:
                try:
                    src, kind = growth.resolve_source("lingshu", force_pull=False,
                                                      prefer=(src_pref or None))
                    res["source_kind"] = kind
                    res["source"] = kind
                    res["target_path"] = str(src)
                except Exception as exc:  # noqa: BLE001
                    res.setdefault("source_kind", res.get("source", "none"))
                    res["source_error"] = str(exc)[:200]
            # 手动检查时附带 npm 版本信息（走缓存，不打二次网络）：前端能显示
            # "npm 最新 vX（~N KB）"，让用户知道这个下载方式可用、多大。
            if isinstance(res, dict) and refresh and not auto:
                try:
                    nm = growth.npm_latest(force=False)
                    if nm.get("ok"):
                        res["npm"] = {"version": nm.get("version"),
                                      "unpacked": nm.get("unpacked"),
                                      "cached": bool(nm.get("cached"))}
                except Exception as _e:
                    brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
            self._json(res)
            return
        if path == "/api/workspace":
            self._json(workspace())
            return
        if path == "/api/growth/review":
            days = _int_param(url, "days", 7, 1, 365)
            self._json(growth.growth_review(days))
            return
        if path == "/api/workspace/search":
            q = (parse_qs(url.query).get("q") or [""])[0]
            scope = (parse_qs(url.query).get("scope") or ["knowledge"])[0]
            if scope == "notes":
                rows = [{"note": r, "score": s} for r, s in growth.search_notes(q, 30)]
            else:
                rows = [{"knowledge": r, "score": s} for r, s in growth.search_knowledge(q, 30)]
            self._json(rows)
            return
        if path == "/api/search":
            q = (parse_qs(url.query).get("q") or [""])[0]
            k = _int_param(url, "k", 12, 1, 100)
            mode = (parse_qs(url.query).get("mode") or ["auto"])[0]
            if mode not in ("fast", "deep", "auto"):
                mode = "auto"
            results = brain.recall(q, k=k, strengthen=False, mode=mode)
            self._json([{"memory": memory_view(m), "score": s, "parts": p} for m, s, p in results])
            return
        if path == "/api/memories":
            items, total = filtered_memories(url)
            _off = _int_param(url, "offset", 0, 0, 10 ** 9)
            truncated = (_off + len(items)) < total
            # body 仍保持数组，total/truncated 走响应头，前端据此前置「还有更多」提示，避免误以为数据到底
            self._json(items, headers={"X-Total-Count": str(total),
                                       "X-Offset": str(_off),
                                       "X-Truncated": "1" if truncated else "0"})
            return
        if path == "/api/inject-preview":
            q = (parse_qs(url.query).get("q") or [""])[0]
            try:
                packet = brain.build_injection(q)
            except Exception as exc:
                self._json({"error": f"生成注入包失败：{exc}"}, 500)
                return
            self._json({"packet": packet})
            return
        if path == "/api/startup-fast":
            # SPEED-2: startup 快路径——CLI 在面板常驻时优先走这里拿注入包，
            # 跳过本进程 import brain（~151ms）。鉴权与 /api/overview 相同（token/origin 已在上游闸门）。
            qs = parse_qs(url.query)
            q = (qs.get("q") or [""])[0]
            budget = (qs.get("budget") or [""])[0]
            try:
                packet = (brain.build_injection(q, budget_tokens=int(budget))
                          if budget.isdigit() else brain.build_injection(q))
            except Exception as exc:
                self._json({"error": f"生成注入包失败：{exc}"}, 500)
                return
            self._json({"packet": packet, "via": "serve"})
            return
        if path == "/api/conflicts":
            limit = _int_param(url, "limit", 50, 1, 200)
            self._json({"conflicts": brain.detect_conflicts(limit)})
            return
        if path == "/api/graph":
            limit = _int_param(url, "limit", 300, 10, 800)
            # v3.48 联想图密度闸门：把"元数据标签不算关联""单节点边数上限"
            # "孤立记忆是否入图"三个开关暴露出来，面板可调、也可用它自查边爆炸。
            qs = parse_qs(url.query)
            def _flag(name: str, default: bool) -> bool:
                v = (qs.get(name) or [""])[0].strip().lower()
                if not v:
                    return default
                return v not in ("0", "false", "no", "off")
            def _num(name: str, default):
                v = (qs.get(name) or [""])[0].strip()
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return default
            self._json(brain.assoc_graph(
                limit,
                generic_ratio=_num("generic_ratio", None),
                max_degree=_num("max_degree", None),
                hide_isolated=_flag("hide_isolated", True),
                # v6.41.36：层分类补齐（淡忘可选）+ 归档默认隐藏、手动打开
                include_dust=_flag("include_dust", False),
                include_archive=_flag("include_archive", False),
                # v6.41.57：不重要记忆闸门（面板「显示不重要」不勾时传 0.5）
                min_importance=_num("min_importance", None),
            ))
            return
        # v6.41.49：灵枢自检（用户要的「自检按钮」）
        # v6.41.50：垃圾桶（灵枢自带功能）——列清单 / 打开文件夹
        if path == "/api/trash":
            _api_trash(self, path, data)
            return
        if path == "/api/self-check":
            _api_self_check(self, path, data)
            return
        if path == "/api/diagnostics":
            # 自诊断：死链 / 冲突未裁决 / 数据膨胀 / 淡忘可逆状态 / 来源归属完整率
            self._json(brain.diagnose())
            return
        if path == "/api/home":
            # 数据目录信息：当前位置、是否指针生效、默认位置、当前库体积（面板设置卡片用）
            self._json(_home_info())
            return
        if path == "/api/panel-icon":
            # 图标状态：当前 IconLocation、是否自定义、预览（PNG data URL）
            try:
                import panel_icon, panel_shortcut
                sc = panel_shortcut.read_shortcut()
                cur = str(sc.get("icon") or "")
                icon_path = cur.rsplit(",", 1)[0] if cur else ""
                dflt = panel_icon.default_icon()
                using_custom = False
                if icon_path:
                    try:
                        using_custom = Path(icon_path).resolve() != dflt.resolve()
                    except OSError:
                        using_custom = icon_path != str(dflt)
                self._json({
                    "ok": True,
                    "icon": cur,
                    "icon_path": icon_path,
                    "using_custom": using_custom,
                    "preview": panel_icon.preview_data_url(icon_path) if icon_path else "",
                    "default_preview": panel_icon.preview_data_url(dflt),
                    "pillow": panel_icon.pillow_available(),
                    "custom_path": str(panel_icon.custom_icon()),
                    "intact": sc.get("intact", False),
                })
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}, 500)
            return
        if path == "/api/panel-shortcut":
            # 桌面快捷方式的全局热键（GET 读当前值；写入走 POST）
            try:
                import panel_shortcut
                self._json(panel_shortcut.read_shortcut())
            except Exception as exc:  # noqa: BLE001
                self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            return
        if path == "/api/assoc":
            mid = (parse_qs(url.query).get("id") or [""])[0]
            self._json({"id": mid, "neighbors": brain.assoc_of(mid)})
            return
        if path == "/api/mode/explain":
            q = (parse_qs(url.query).get("q") or [""])[0]
            self._json(brain.resolve_mode_detail(q))
            return
        if path == "/api/entity-cloud":
            # v6.32.8（LS3-178）：实体气泡图数据——按提及次数汇总全部实体。
            # 气泡大小=提及次数，点击用已有的 /api/entity 看关联记忆。
            limit = _int_param(url, "limit", 60, 5, 300)
            counts: dict = {}
            for m in brain.load_all():
                for e in (m.get("entities") or []):
                    name = str(e).strip()
                    if not name or len(name) > 32:
                        continue
                    slot = counts.setdefault(name, {"name": name, "count": 0,
                                                     "importance_sum": 0.0, "last": 0})
                    slot["count"] += 1
                    slot["importance_sum"] += float(m.get("importance") or 0.5)
                    slot["last"] = max(slot["last"], int(float(m.get("created") or 0)))
            items = sorted(counts.values(), key=lambda x: (x["count"], x["last"]), reverse=True)[:limit]
            for it in items:
                it["importance_avg"] = round(it["importance_sum"] / max(1, it["count"]), 2)
                it.pop("importance_sum", None)
            self._json(items)
            return
        if path == "/api/entity":
            # 实体档案卡：name 必须非空且别太长（塞进 URL/存储都安全），limit 用现有风格夹取
            name = (parse_qs(url.query).get("name") or [""])[0].strip()
            if not name or len(name) > 64:
                self._json({"error": "参数 name 必须为 1~64 字符"}, 400)
                return
            limit = _int_param(url, "limit", 20, 1, 100)
            self._json(brain.entity_profile(name, limit))
            return
        if path == "/api/persona/diff":
            self._json(brain.persona_diff())
            return
        if path == "/api/persona/snapshots":
            limit = _int_param(url, "limit", 50, 1, 200)
            _rows = brain.list_persona_snapshots(limit=limit)
            # v6.41.52：带上总数与保留上限 → 面板可显示「已用 N / 上限 M」并给删除按钮
            try:
                _count = len(brain.list_persona_snapshots(limit=10_000))
            except Exception:
                _count = len(_rows)
            _keep = brain._snapshot_keep() if hasattr(brain, "_snapshot_keep") else 0
            self._json({"ok": True, "items": _rows, "count": _count, "keep": _keep})
            return
        # v6.41.52（用户要求）：快照删除 / 裁剪 / 数量上限
        if path == "/api/persona/snapshots/delete":
            _api_persona_snapshot_delete(self, path, data)
            return
        if path == "/api/persona/snapshots/trim":
            _api_persona_snapshot_trim(self, path, data)
            return
        if path == "/api/persona/snapshots/diff":
            ver = _int_param(url, "version", 0, 1, 100000)
            if not ver:
                self._json({"error": "缺少或非法的 version 参数"}, 400)
                return
            snap = brain.get_persona_snapshot(ver)
            if not snap:
                self._json({"error": f"找不到快照 v{ver}"}, 404)
                return
            self._json(snap)
            return
        if path == "/api/persona/changes":
            # 人格变更时间线（v3.01「先生效后告知」流）：未读 AI 改动 + 全量 history + 漂移度
            days = _int_param(url, "days", 7, 1, 90)
            self._json({
                "unviewed": brain.ai_persona_changes(days),
                "history": brain.persona_history(50),
                "drift": brain.persona_drift(days),
            })
            return
        if path == "/api/persona/suggest":
            # 画像候选（persona_pending.jsonl）：待确认特征 + 证据链
            self._json({"suggestions": brain.persona_suggest_list()})
            return
        if path == "/api/growth/timeline":
            # 五-G：成长时间线——性格跳变 / 成形时刻 / 被纠正节点（纯展示，零风险）
            days = _int_param(url, "days", 365, 1, 3650)
            limit = _int_param(url, "limit", 60, 1, 300)
            self._json(brain.growth_timeline(days, limit))
            return
        if path == "/api/doctor-history":
            # P2-4：体检历史（成长阶段/健康度都基于它）。limit 默认 90 条。
            try:
                lim = _int_param(url, "limit", 90, 1, 1000)
                hist = growth.doctor_history(limit=lim)
                st = growth.stage_state()
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"读取体检历史失败：{exc}"}, 500)
                return
            self._json({"items": hist, "count": len(hist),
                        "stage": st, "health": st.get("health")})
            return
        if path == "/api/doctor/summary":
            # OPS-02 & LS-082 (v5.63): 运行 doctor 并返回按级别分类的摘要（P0/P1 判据）
            # 修复 NameError: name 'SCRIPTS' is not defined —— SCRIPTS 未在该函数或全局定义
            try:
                import subprocess, sys as _sys
                scripts_dir = Path(__file__).resolve().parent
                proc = subprocess.run([_sys.executable, str(scripts_dir / "brain.py"), "doctor", "--json"],
                                      capture_output=True, text=True, encoding="utf-8", timeout=30)
                data = json.loads(proc.stdout) if proc.stdout else {}
            except Exception as exc:
                self._json({"error": f"执行体检失败：{exc}"}, 500)
                return
            checks = data.get("checks", [])
            p0 = [c for c in checks if c.get("status") == "FAIL" and c.get("name") in ("write-permission", "persona-schema", "corrupt-file", "hash-chain")]
            p1 = [c for c in checks if c.get("status") == "FAIL" and c not in p0]
            warns = [c for c in checks if c.get("status") == "WARN"]
            passes = [c for c in checks if c.get("status") == "PASS"]
            self._json({
                "ok": data.get("ok", False),
                "counts": {"p0": len(p0), "p1": len(p1), "warn": len(warns), "pass": len(passes), "total": len(checks)},
                "p0": p0, "p1": p1, "warns": warns, "checks": checks,
            })
            return
        if path == "/api/logs":
            limit = _int_param(url, "limit", 200, 1, 2000)
            level = (parse_qs(url.query).get("level") or [""])[0] or None
            if level == "all":
                level = None
            # LS2-127（v5.92）：可选时间戳区间过滤（start_ts/end_ts，秒级 epoch）
            _qs2 = parse_qs(url.query)
            _start = _int_param(url, "start_ts", 0, 0, 9999999999)
            _end = _int_param(url, "end_ts", 0, 0, 9999999999)
            # 多取一条探测是否还有更早记录，前端据此提示「仅显示最近 N 条」，排查时不漏掉关键旧日志
            rows = brain.read_logs(limit + 1, level=level)
            if _start or _end:
                def _in_range(r):
                    ts = float(r.get("ts") or 0)
                    if _start and ts < _start:
                        return False
                    if _end and ts > _end:
                        return False
                    return True
                rows = [r for r in rows if _in_range(r)]
            truncated = len(rows) > limit
            if truncated:
                rows = rows[:limit]
            self._json({"logs": rows}, headers={"X-Truncated": "1" if truncated else "0"})
            return
        if path == "/api/panels":
            self._json(panels.list_panels())
            return
        if path == "/api/pair/devices":
            # v6.34.0：已配对设备列表。只认主 token（设备令牌不能看别人）
            if not self._token_full():
                self._json({"error": "forbidden"}, 403)
                return
            self._json({"devices": [panel_devices.public_view(d)
                                    for d in panel_devices.load_devices(brain.HOME)]})
            return
        if path == "/api/lan-info":
            # v6.33.15：手机访问信息。面板「设置 → 手机访问」显示地址与二维码。
            # 只回地址与开关状态，不含 token（token 由页面自身注入后用 Authorization 带）。
            _port = self.server.server_port
            self._json({
                "lan_enabled": _lan_mode(),
                "require_pair": _require_pair(),
                "token_configured": _lan_token_ok(),
                "port": _port,
                "urls": lan_addresses(_port) if _lan_mode() else [],
                "hint": ("用手机连同一个 Wi-Fi，浏览器打开上面的地址；"
                         "建议「添加到主屏幕」当应用用。")
                        if _lan_mode() else
                        ("局域网访问未开启：在 config.json 里设 panel_lan=true 并配置 "
                         "panel_token（固定口令），重启面板后手机才能访问。"),
            })
            return
        if path == "/api/recommended-plugins":
            # v6.33.7：DSH 插件推荐（与"推荐工具"分开，见 panels._RECOMMENDED_PLUGINS）
            self._json(panels.list_recommended_plugins())
            return
        if path == "/api/recommended":
            # v6.33.5：推荐工具清单（外部独立项目，只读、只介绍不代装）
            self._json(panels.list_recommended())
            return
        if path == "/api/extensions":
            # 拓展商店清单：内置宿主适配插件 + 自定义已装拓展
            self._json(panels.list_extensions())
            return
        if path == "/api/data":
            # 数据页：规模概览 + 备份列表（只读）
            import panel_data
            self._json({"stats": panel_data.data_stats(),
                        "backups": panel_data.list_backups(),
                        # 2026-12-16：改过备份位置后遗留的旧目录（可清理）
                        "legacy_dirs": panel_data.list_legacy_dirs()})
            return
        if path == "/api/config":
            # 设置页清单：白名单键的元数据 + 当前值 + 默认值（不返回任何密钥）
            import panel_settings
            self._json({"items": panel_settings.all_items()})
            return
        if path == "/api/extensions/ollama/status":
            # Ollama 扩展状态：只读返回安装/服务/模型/配置 + 进度
            # LS-079 (v5.63): 消除 GET 请求的写副作用！
            # 旧代码在 GET 中调用 _ollama_auto_probe_async()，后台会自动下载模型并写 config.json，
            # 违反 HTTP GET 无副作用的规范。自动探测接管改由 POST /api/extensions/ollama/probe 显式触发。
            self._json(ollama_status())
            return
        if path == "/api/panels/market":
            # 本机市场目录扫描（无云端）：列出市场面板 + zip 安装包
            self._json(panels.list_market())
            return
        if path == "/api/panels/cloud":
            # 云端市场目录清单：优先 Gitee，失败试 GitHub，再失败降级提示（不挂页面）
            force = (parse_qs(url.query).get("force") or ["0"])[0] == "1"
            try:
                self._json(panel_cloud.cloud_list(force=force))
            except Exception as exc:  # noqa: BLE001
                self._json({"panels": [], "errors": [str(exc)], "offline": True,
                            "status": panel_cloud.status()}, 200)
            return
        if path == "/api/panels/cloud/shot":
            # 云端面板截图代理：前端 <img> 走本机端点，避免跨域；白名单+大小校验在模块里
            qs = parse_qs(url.query)
            sname = (qs.get("name") or [""])[0]
            sext = (qs.get("ext") or [".png"])[0].lower()
            try:
                body, _ = (lambda b: (b, ""))(panel_cloud.cloud_shot(sname, sext))
            except FileNotFoundError as exc:
                self._json({"error": str(exc)}, 404)
                return
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"截图拉取失败：{exc}"}, 502)
                return
            ctype = {".png": "image/png", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(sext, "image/png")
            self._send(200, body, ctype + "; cache-control=max-age=3600")
            return
        if path == "/api/panels/file":
            # 面板静态文件：面板名过正则、相对路径规范化限死在面板目录内、扩展名白名单。
            # as_page=1 时对 HTML 注入 token（替换 /*__PANEL_TOKEN__*/），iframe 里的
            # 自定义面板页面靠它自取 token 调统一 API——与首页下发逻辑同源同法。
            qs = parse_qs(url.query)
            pname = (qs.get("panel") or [""])[0]
            rel = (qs.get("path") or qs.get("p") or [""])[0]
            as_page = (qs.get("as_page") or ["0"])[0] in ("1", "true", "yes")
            try:
                body, ctype = panels.read_panel_file(pname, rel)
            except PermissionError as exc:
                self._json({"error": str(exc)}, 403)
                return
            except FileNotFoundError as exc:
                self._json({"error": str(exc)}, 404)
                return
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            if as_page and "html" in ctype:
                try:
                    text = body.decode("utf-8")
                    # LS-059 (v5.58)：给第三方面板安全注入「当日派生 token」！
                    # 旧逻辑只对 DEFAULT_NAME 注入主 TOKEN，而第三方面板里的 /*__PANEL_TOKEN__*/
                    # 占位符从未被替换，导致第三方面板的 api() helper 发出的全部请求携带
                    # 字符串 "/*__PANEL_TOKEN__*/"，全部被后端 403 拒绝！
                    # 现计算当日派生 token：SHA256(TOKEN || YYYY-MM-DD)[:32]
                    day = time.strftime("%Y-%m-%d", time.localtime())
                    derived_token = hashlib.sha256((TOKEN + "|" + day).encode("utf-8")).hexdigest()[:32]
                    target_token = TOKEN if pname == panels.DEFAULT_NAME else derived_token

                    text = text.replace("/*__PANEL_TOKEN__*/", target_token)
                    if "PANEL_TOKEN" not in text:
                        text = text.replace("<head>", '<head>\n<script>const PANEL_TOKEN="' + target_token + '";</script>', 1)
                    body = text.encode("utf-8")
                except UnicodeDecodeError:
                    pass  # 非 UTF-8 HTML：原样下发，面板作者自己修
            self._send(200, body, ctype)
            return
        # P2-4 & P2-5: 未知路由自解释报错；如果该路径存在于 POST 路由中，明确提示 Method Not Allowed
        if path in _POST_ROUTES:
            self._json({"error": f"接口 {path} 仅支持 POST 请求，不支持 GET", "method_not_allowed": True}, 405)
            return
        self._json({"error": f"接口未找到: GET {path}", "path": path}, 404)

    def do_POST(self):
        _touch_activity()
        # v6.34.0：配对兑换是**唯一**不需要主 token 的写入口——
        # 手机扫码后手里只有一次性票据，没有主 token。安全性靠票据本身：
        # 单次使用 + 120 秒 TTL + 只在电脑端能生成。其余写接口一律要求主 token。
        _p = urlparse(self.path).path
        if _p == "/api/pair/pin":
            try:
                _pair_pin(self)
            except Exception:
                import traceback
                brain.log_event("panel", "配对码兑换异常", level="error",
                                trace=traceback.format_exc()[-600:])
                self._json({"ok": False, "error": "配对失败，请看电脑端日志"}, 500)
            return
        if _p == "/api/pair/redeem":
            try:
                _pair_redeem(self)
            except Exception:
                import traceback
                brain.log_event("panel", "配对兑换异常", level="error",
                                trace=traceback.format_exc()[-600:])
                self._json({"ok": False, "error": "配对失败，请看电脑端日志"}, 500)
            return
        if not self._origin_ok() or not self._token_full():
            # v6.32.4（LS3-231）：写接口只认主 TOKEN——第三方面板的派生 token 一律拒绝。
            # 拒绝前没读请求体：keep-alive 连接里残留的 body 会被下一轮当成请求行解析，
            # 造成连接错乱——断开连接最干净
            self.close_connection = True
            self._json({"error": "forbidden"}, 403)
            return
        path = urlparse(self.path).path
        data = self._body()
        if data is None:
            return
        # P3-11: 启动与运行期保障：只读门控表与 POST 注册表严格双向对齐，非只读白名单一律受只读门控保护
        is_write = (path in _WRITE_ENDPOINTS) or (path not in ("/api/shutdown", "/api/extensions/ollama/status"))
        if (brain.READONLY and not brain.READONLY_FORCED
                and is_write and not _readonly_allowed(path, data)):
            try:
                if brain._home_writable(max_attempts=3):
                    brain.READONLY = False
                    brain._sync_state()
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        if brain.READONLY and is_write and not _readonly_allowed(path, data):
            self.close_connection = True
            self._json({"error": "readonly", "message": "数据目录当前只读，写操作已被禁用。"}, 403)
            return
        try:
            # 分发表：路由 -> 处理方法（分支体已拆到 _api_* 方法）
            handler = _POST_ROUTES.get(path)
            if handler is not None:
                handler(self, path, data)
            else:
                self._json({"error": "not found"}, 404)
        except FileExistsError as exc:
            # 已有同名技能/扩展/笔记：409 冲突比 500 内部错误更符合事实，前端也能直接提示
            # 系统异常的 str() 含本机路径，只回通用文案，细节进运行日志（面板「日志」页可溯源）
            self._log_write_failure("文件已存在", exc, 409)
            self._json({"error": "同名文件已存在"}, 409)
        except PermissionError as exc:
            # 文件被占用 / 无写权限：str() 也含路径，运行日志留全貌，响应只给通用文案
            # —— 不落日志的话，用户只看到一条 400，谁占了文件、占的是哪个文件完全无从排查
            self._log_write_failure("文件被占用或无写权限", exc, 400)
            # WinError 5 的 str() 通常带"拒绝访问"——那是权限问题，重试没用；
            # 其余多为短暂占用（读句柄/杀软扫描），提示稍后重试
            msg = str(exc)
            self._json({"error": "没有写入权限，请检查记忆库文件夹权限"
                        if ("拒绝访问" in msg or "Access is denied" in msg or "denied" in msg.lower())
                        else "文件被占用，请稍后重试"}, 400)
        except (ValueError, KeyError) as exc:
            # 业务异常 / 参数错：消息本身就是给用户看的，直接回显。
            # KeyError 的 str() 自带英文引号（"'没有这个技能'"），剥掉再给前端
            self._json({"error": str(exc).strip("'\"")}, 400)
        except Exception:  # 含 TypeError/AttributeError 等服务端编程错误：日志留全栈，响应只给通用文案，避免回显本机路径
            import traceback
            # 不 print_exc：堆栈进运行日志，控制台不再刷 Traceback
            brain.log_event("panel", "POST 接口内部错误", level="error",
                            trace=traceback.format_exc()[-800:])
            self._json({"error": "面板内部错误，详情见运行日志"}, 500)




# POST 分发表：路由 -> Handler 处理方法（参数统一为 handler(self, path, data)）。
# 定义在所有 _api_* 处理函数之后（模块级查表发生在运行时，不在导入期）。


def _api_pair_ticket(self, path, data):
    """v6.34.0：生成一次性配对票据 + 二维码 SVG。

    只在电脑端点「手机访问」时调用（主 token 已在 do_POST 校验过）。
    返回的 qr_svg 可直接插进页面；pair_url 给"复制链接"兜底（扫不出时手动输）。
    """
    import qr_min
    tk = panel_devices.create_ticket()
    port = self.server.server_port
    addrs = lan_addresses(port)
    base = addrs[0] if addrs else f"http://127.0.0.1:{port}"
    pair_url = f"{base}/?pair={tk['ticket']}"
    try:
        svg = qr_min.to_svg(qr_min.make(pair_url), scale=6, border=3)
    except Exception as exc:            # 内容异常/超版本：不让它把接口打挂
        svg = ""
        brain.log_event("panel", f"二维码生成失败：{exc}", level="warn")
    self._json({
        "ok": True,
        "ticket": tk["ticket"],
        "expire_in": tk["expire_in"],
        "pair_url": pair_url,
        "qr_svg": svg,
        "lan_enabled": _lan_mode(),
        # 扫不出二维码时的兜底：手机手动输入这段短码（同一 Wi-Fi 下）
        "manual_code": tk["ticket"][:12],
    })


def _api_pair_pin_new(self, path, data):
    """v6.35.0：电脑端生成 6 位配对码（主 token 已在 do_POST 校验过）。"""
    r = panel_devices.create_pin()
    self._json({"ok": True, "pin": r["pin"], "expire_in": r["expire_in"]})


def _pair_pin(self):
    """v6.35.0：手机端输 6 位码换长期设备令牌（不需要主 token）。"""
    data = self._body()
    if data is None:
        return
    code = str(data.get("pin") or "").strip()
    name = str(data.get("name") or "").strip()
    ua = str(self.headers.get("User-Agent") or "")
    if not name:
        if "iPhone" in ua:
            name = "iPhone"
        elif "iPad" in ua:
            name = "iPad"
        elif "Android" in ua:
            name = "Android 手机"
        elif "Macintosh" in ua:
            name = "Mac"
        else:
            name = "移动设备"
    res = panel_devices.redeem_pin(code, brain.HOME, name=name, ua=ua,
                                   ip=self.client_address[0])
    if not res.get("ok"):
        self._json({"ok": False, "error": res.get("error")}, 403)
        return
    # v6.39.0：同时种 Cookie。为什么两边都存：
    #   · Cookie 给"页面导航 + 服务端判断"用（GET / 时靠它认设备，不再注入 NEED_PAIR）
    #   · localStorage 给前端脚本用（api() 拼 Authorization）
    # 手机浏览器常不持久化 localStorage，只靠它会"刷新一次重输一次码"。
    # HttpOnly=False：前端要读它；SameSite=Lax：同站导航会带上；Max-Age 一年。
    self._json({"ok": True, "token": res["token"], "device": res["device"]},
               headers={"Set-Cookie": (
                   "%s=%s; Path=/; Max-Age=31536000; SameSite=Lax"
                   % (self.COOKIE_NAME, res["token"]))})


def _pair_redeem(self):
    """v6.34.0：手机端用票据换长期设备令牌（免主 token，凭票据鉴权）。"""
    # 只接受本机页面发起的兑换（origin 校验照旧；手机也是"本机→局域网"访问，
    # Origin 是它自己访问的地址，这里放宽到任一本机/私有来源即可）
    data = self._body()
    if data is None:
        return
    ticket = str(data.get("ticket") or "").strip()
    name = str(data.get("name") or "").strip()
    # 设备名取自 UA，尽量让人在列表里认得出（iPhone/Android…）
    ua = str(self.headers.get("User-Agent") or "")
    if not name:
        if "iPhone" in ua:
            name = "iPhone"
        elif "iPad" in ua:
            name = "iPad"
        elif "Android" in ua:
            name = "Android 手机"
        else:
            name = "移动设备"
    res = panel_devices.redeem_ticket(
        ticket, brain.HOME, name=name, ua=ua,
        ip=self.client_address[0])
    if not res.get("ok"):
        self._json({"ok": False, "error": res.get("error")}, 403)
        return
    self._json({"ok": True, "token": res["token"], "device": res["device"]})


def _api_pair_revoke(self, path, data):
    """v6.34.0：吊销一台设备（或全部）。只认主 token（do_POST 已校验）。"""
    dev_id = str(data.get("id") or "").strip()
    if data.get("all") is True:
        n = panel_devices.revoke_all(brain.HOME)
        self._json({"ok": True, "revoked": n, "scope": "all"})
        return
    if not dev_id:
        self._json({"error": "缺少设备 id"}, 400)
        return
    if not panel_devices.revoke(dev_id, brain.HOME):
        self._json({"error": "没有这台设备（可能已被吊销）"}, 404)
        return
    self._json({"ok": True, "revoked": 1, "id": dev_id})


def _api_panel_icon(self, path, data):
    """自定义快捷方式图标：选图 → 转多尺寸 ico → 写 .lnk 的 IconLocation。"""
    try:
        import panel_icon, panel_shortcut
    except Exception as exc:  # noqa: BLE001
        self._json({"ok": False, "error": f"加载图标模块失败：{exc}"}, 500)
        return
    action = str(data.get("action") or "").strip()
    try:
        if action == "pick":
            # 服务端弹原生文件框（浏览器拿不到真实路径）。可能等用户选很久，
            # 前端为此把超时放宽到 200 秒。
            chosen = panel_icon.pick_image_file()
            if not chosen:
                self._json({"ok": False, "cancelled": True,
                            "error": "没有选择文件"})
                return
            ico = panel_icon.to_ico(chosen)
            res = panel_shortcut.set_icon_location(f"{ico},0")
            res.update({"ok": True, "source": chosen,
                        "sizes": panel_icon.ico_info(ico).get("sizes", []),
                        "preview": panel_icon.preview_data_url(ico)})
            brain.log_event("panel", f"快捷方式图标已更换：{chosen}")
            self._json(res)
            return
        if action == "set":
            src = str(data.get("path") or "").strip()
            if not src:
                self._json({"ok": False, "error": "缺少 path"}, 400)
                return
            ico = panel_icon.to_ico(src)
            res = panel_shortcut.set_icon_location(f"{ico},0")
            res.update({"ok": True, "source": src,
                        "sizes": panel_icon.ico_info(ico).get("sizes", []),
                        "preview": panel_icon.preview_data_url(ico)})
            brain.log_event("panel", f"快捷方式图标已更换：{src}")
            self._json(res)
            return
        if action == "reset":
            dflt = panel_icon.default_icon()
            if not dflt.is_file():
                self._json({"ok": False,
                            "error": f"默认图标不存在：{dflt}"}, 404)
                return
            res = panel_shortcut.set_icon_location(f"{dflt},0")
            res.update({"ok": True, "preview": panel_icon.preview_data_url(dflt)})
            brain.log_event("panel", "快捷方式图标已恢复默认")
            self._json(res)
            return
        self._json({"ok": False, "error": "未知 action（pick / set / reset）"}, 400)
    except (panel_icon.IconError, panel_shortcut.ShortcutError) as exc:
        self._json({"ok": False, "error": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001
        self._log_write_failure("设置快捷方式图标", exc, 500)
        self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)


def _api_panel_shortcut(self, path, data):
    """设置桌面快捷方式的全局快捷键（写 .lnk 的 Hotkey 字段）。

    为什么放面板里而不是让用户自己去属性里改：Windows 快捷方式的"快捷键"输入框
    不接受回车确认、也不校验组合是否合法，很容易设成抢普通打字的状态。
    这里做格式校验 + 写后回读校验，只动 Hotkey，不碰 TargetPath/Arguments。
    """
    try:
        import panel_shortcut
    except Exception as exc:  # noqa: BLE001
        self._json({"ok": False, "error": f"加载 panel_shortcut 失败：{exc}"}, 500)
        return
    hotkey = str(data.get("hotkey") or "")
    action = str(data.get("action") or "").strip()
    try:
        if action == "repair":
            # 把被写坏的 .lnk 按灵枢标准值重建（目标/参数/图标/窗口样式）
            res = panel_shortcut.repair_shortcut()
            brain.log_event("panel", f"修复桌面快捷方式：intact={res.get('intact')}")
            self._json(res)
            return
        res = panel_shortcut.set_hotkey(hotkey)
    except panel_shortcut.ShortcutError as exc:
        self._json({"ok": False, "error": str(exc)}, 400)
        return
    except Exception as exc:  # noqa: BLE001
        self._log_write_failure("设置面板快捷键", exc, 500)
        self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        return
    brain.log_event("panel", f"面板快捷键 -> {res.get('applied') or '（清除）'}")
    self._json(res)


def _api_home_migrate(self, path, data):
    # 数据目录迁移：整库复制到新位置 + 写指针文件（重启后生效）
    target = str(data.get("target") or "").strip()
    if not target:
        self._json({"error": "缺少 target（目标目录绝对路径）"}, 400)
        return
    if brain.READONLY:
        self._json({"error": "当前数据目录只读，无法迁移"}, 403)
        return
    try:
        self._json(_migrate_home(target))
    except ValueError as e:
        self._json({"error": str(e)}, 400)
    except OSError as e:
        self._json({"error": f"迁移失败：{e}"}, 500)



def _api_remember(self, path, data):
    text = (data.get("text") or "").strip()
    if not text:
        self._json({"error": "内容为空"}, 400)
        return
    tags = data.get("tags") or []
    entities = data.get("entities") or []
    if not isinstance(tags, list) or not isinstance(entities, list):
        self._json({"error": "tags / entities 必须是数组"}, 400)
        return
    rec, how = brain.remember(
        text,
        kind=data.get("kind", "fact"),
        importance=data.get("importance"),
        tags=tags,
        entities=entities,
        source="user",
        emotion=(data.get("emotion") or None),
        project=data.get("project"),
        session=data.get("session"),
    )
    self._json({"ok": True, "how": how, "memory": memory_view(rec)})



def _api_persona_update(self, path, data):
    updates = data.get("updates") or {}
    rejected = brain.update_persona(updates, why="面板编辑")
    self._json({"ok": True, "rejected": rejected, "persona": brain.load_persona()})



def _api_data_backup(self, path, data):
    """立即备份。保留 keep=0 的不修剪语义（LS-073）。"""
    import panel_data
    # LS-073 (v5.63): 保留手动备份 keep=0 的不修剪语义！
    # 旧代码 _to_int(data.get("keep"), 20) or 20 会把显式的 0 当作假值再次兜底成 20，
    # 破坏了 panel_data.make_backup(keep=0) "不修剪" 的明确语义。
    raw_k = data.get("keep")
    if raw_k is not None:
        try:
            keep_val = int(raw_k)
        except (ValueError, TypeError):
            keep_val = 20
    else:
        keep_val = 20
    try:
        r = panel_data.make_backup(keep=keep_val)
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
        return
    self._json(r)


def _api_data_legacy_purge(self, path, data):
    """把旧备份目录移入垃圾桶（只移不删）。"""
    import panel_data
    target = str(data.get("path") or "").strip()
    if not target:
        self._json({"error": "缺少 path"}, 400)
        return
    try:
        r = panel_data.purge_legacy_dir(target)
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
        return
    except (FileNotFoundError, ValueError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json(r)


def _api_data_restore(self, path, data):
    """从备份恢复。name 只取文件名（防穿越）；cmd_restore 会先自动备份现状。"""
    import panel_data
    name = str(data.get("name") or "").strip()
    try:
        r = panel_data.restore_backup(name, exact=bool(data.get("exact")))
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
        return
    except (FileNotFoundError, ValueError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json(r)


def _api_shutdown(self, path, data):
    """面板「退出服务」按钮调这里：优雅关掉监听，进程随即退出。

    先返回响应再关（否则前端拿不到 ok）；关的是 serve_forever() 那个循环。
    """
    def _later():
        time.sleep(0.2)          # 让响应先写出去
        try:
            self.server.shutdown()
        except Exception as _e:
            brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    threading.Thread(target=_later, daemon=True).start()
    self._json({"ok": True, "message": "面板服务正在退出"})


def _api_config(self, path, data):
    """改一项配置：{key, value}。只允许 panel_settings 白名单里的键，
    并按 schema 校验类型/范围（配错一个键就能让注入崩掉，不能任写）。"""
    import panel_settings
    key = str(data.get("key") or "").strip()
    if not key or "value" not in data:
        self._json({"error": "需要 key 与 value"}, 400)
        return
    try:
        val = panel_settings.set_value(key, data.get("value"))
    except KeyError as exc:
        self._json({"error": str(exc).strip("'\"")}, 400)
        return
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, "key": key, "value": val})


def _api_owners(self, path, data):
    """Owner 白名单管理：{action: list|add|remove, user: 身份}。

    管理的是 config.json 顶层 owners——与 CLI `channel owner add/remove/list`
    同一份名单；DSH 侧 lingshu-guard 插件在 guard 段未配置时也回退读它，
    决定 IM 发言人能否调用带副作用的工具。改完即生效（guard 按 mtime
    缓存配置，下一次工具调用就读到新值），不需要重启宿主。
    """
    action = str(data.get("action") or "list").strip().lower()
    user = str(data.get("user") or "").strip()
    if action not in ("list", "add", "remove"):
        self._json({"error": "action 只能是 list / add / remove"}, 400)
        return
    if action == "list":
        # BUG-05 修复（v6.41.63）：纯读分支不拿写锁——_locked 会 O_CREAT 建
        # 锁文件，只读模式下直接 PermissionError，list 也跟着 500/403。
        # 读 config 本身无副作用，load_config 只读即可。
        cfg = brain.load_config() or {}
        self._json({
            "ok": True, "action": action, "changed": False,
            "owners": [str(x) for x in (cfg.get("owners") or [])],
            "admins": [str(x) for x in (cfg.get("admins") or [])],
        })
        return
    if action in ("add", "remove") and not user:
        self._json({"error": "需要提供身份（user），完整形态为 channel@botId:senderId"}, 400)
        return
    try:
        with brain._locked(brain.HOME / "config.json"):
            cfg = brain.load_config() or {}
            lst = [str(x) for x in (cfg.get("owners") or [])]
            changed = False
            if action == "add":
                if user not in lst:
                    lst.append(user)
                    cfg["owners"] = lst
                    brain.atomic_json(brain.HOME / "config.json", cfg)
                    changed = True
            elif action == "remove":
                if user in lst:
                    lst.remove(user)
                    cfg["owners"] = lst
                    brain.atomic_json(brain.HOME / "config.json", cfg)
                    changed = True
            cfg2 = brain.load_config() or {}
            self._json({
                "ok": True, "action": action, "changed": changed,
                "owners": [str(x) for x in (cfg2.get("owners") or [])],
                "admins": [str(x) for x in (cfg2.get("admins") or [])],
            })
    except Exception as exc:
        self._json({"error": f"白名单写入失败：{exc}"}, 500)


def _api_persona_changes_viewed(self, path, data):
    # 用户点了「AI 近期改过人格」通知去查看：标记已读，通知消失
    self._json(brain.mark_persona_changes_viewed())


def _api_persona_suggest(self, path, data):
    # 画像候选操作（v3.01）：scan=归纳一轮新候选；adopt/discard=按序号（1 起）采纳或忽略
    action = str(data.get("action") or "").strip()
    if action == "scan":
        days = _to_int(data.get("days"), 3)
        try:
            added = brain.persona_suggest_scan(days if days and days > 0 else 3)
        except PermissionError as exc:
            self._json({"error": str(exc)}, 403)
            return
        self._json({"ok": True, "added": added})
        return
    idx = _to_int(data.get("index"), 0)
    if action not in ("adopt", "discard") or idx < 1:
        self._json({"error": "action 必须是 scan/adopt/discard；adopt/discard 需 index>=1（先 GET /api/persona/suggest 看序号）"}, 400)
        return
    try:
        r = brain.persona_suggest_adopt(idx) if action == "adopt" else brain.persona_suggest_discard(idx)
    except (ValueError, PermissionError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, **r})



def _api_persona_state(self, path, data):
    # 读-改-写整段加锁：否则和 CLI/做梦的并发人格写入互相覆盖
    with brain._locked(brain.HOME / "persona.json"):
        p = brain.load_persona()
        st = p.setdefault("state", {})
        # 先按时间结算衰减（精力回升/亲密回淡），再叠加面板新值，口径与读路径一致
        regressed = brain._state_regress(st)
        st.update(regressed)
        for key in ("mood", "mood_note"):
            if key in data:
                st[key] = data[key]
        for key in ("energy", "closeness"):
            if key in data:
                v = _to_int(data[key])
                if v is None:
                    self._json({"error": f"{key} 必须是数字"}, 400)
                    return
                st[key] = max(0, min(100, v))
        st["updated"] = brain.now_ts()
        p.setdefault("history", []).append({
            "ts": brain.now_ts(), "field": "state", "from": None,
            "to": {k: data[k] for k in ("mood", "mood_note", "energy", "closeness") if k in data},
            "why": "面板编辑",
        })
        brain.save_persona(p)
    self._json({"ok": True, "persona": p})



def _api_persona_self_model(self, path, data):
    """自我认知四桶增删（v5.36 面板化）。act: add / remove。

    kind 必须是 strengths/limitations/uncertainties/autobiography 之一；
    add 走 persona.self_model_add（带去重、写 history、自动快照），
    remove 按文本精确匹配删除对应条目。
    """
    act = str(data.get("action") or "add").strip()
    kind = str(data.get("kind") or "").strip().lower()
    text = str(data.get("text") or "").strip()
    if act == "add":
        if not text:
            self._json({"ok": False, "error": "缺少 text"}, 400)
            return
        try:
            r = brain.self_model_add(kind, text)
        except (ValueError, KeyError) as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
            return
        self._json({"ok": True, "added": True, "self_model": brain.self_model_get()})
        return
    if act == "remove":
        # v6.41.22（LS3-249 / 报告 B，🔴）：**支持按索引删除**。
        # 问题：light 概览为了控制体积，`_self_model_brief` 把每条截到 120 字；
        # 而这里按 text **全文精确匹配**删除 → 面板在摘要态点 ✕ 必然 404
        #（实测可见首 3 条里 8 条 >120 字：strengths 3/3、limitations 2/3、
        # uncertainties 3/3，也就是说一半以上的条目根本删不掉）。
        # 修：前端可改传 `index`（该桶内的 0-based 下标），后端按下标删；
        # 仍保留 text 全文匹配以兼容旧调用/CLI。
        _idx = data.get("index")
        try:
            _idx = int(_idx) if _idx is not None and str(_idx).strip() != "" else None
        except (TypeError, ValueError):
            _idx = None
        if not text and _idx is None:
            self._json({"ok": False, "error": "缺少 text 或 index"}, 400)
            return
        # LS-088（v5.67）：在锁内重读、修改、保存——与新增或编辑并发时不会丢失更新
        with brain._locked(brain.HOME / "persona.json"):
            p = brain.load_persona()
            sm = p.get("self_model") or {}
            bucket = sm.get(kind)
            if not isinstance(bucket, list):
                self._json({"ok": False, "error": f"未知桶：{kind}"}, 400)
                return
            before = len(bucket)
            _removed = False
            if _idx is not None and 0 <= _idx < before:
                # 按索引删（面板摘要态用这条；比全文匹配可靠）
                del bucket[_idx]
                _removed = True
            else:
                sm[kind] = [x for x in bucket
                            if str(x.get("text") if isinstance(x, dict) else x, "").strip() != text]
                _removed = len(sm[kind]) < before
            if not _removed:
                self._json({"ok": False, "error": "没找到要删的条目"}, 404)
                return
            brain.save_persona(p)
        self._json({"ok": True, "removed": True, "self_model": brain.self_model_get()})
        return
    self._json({"ok": False, "error": f"未知 action: {act}（add/remove）"}, 400)


def _api_persona_edit(self, path, data):
    # 类型防御：dict 字段传字符串、list 字段传对象都会在 edit_persona 里 500，
    # 这里先校验给 400；字符串的 likes 等按逗号拆开（容错前端/脚本的手填输入）
    def _as_dict(key):
        v = data.get(key)
        if v in (None, "", {}, []):
            return None
        if isinstance(v, dict):
            return v or None
        raise ValueError(f"{key} 必须是对象（键值对）")

    def _as_list(key):
        v = data.get(key)
        if v in (None, "", [], {}):
            return None
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()] or None
        if isinstance(v, str):
            parts = [s.strip() for s in v.replace("，", ",").split(",")]
            return [s for s in parts if s] or None
        raise ValueError(f"{key} 必须是列表或逗号分隔的字符串")

    try:
        p = brain.edit_persona(
            identity=_as_dict("identity"),
            traits=_as_dict("traits"),
            drives=_as_dict("drives"),
            style=_as_list("style"),
            values=_as_list("values"),
            likes=_as_list("likes"),
            dislikes=_as_list("dislikes"),
            background=_as_list("background"),
            why=data.get("why") or "面板编辑",
        )
        # v6.41.22（LS3-249）：**面板提交的 likes/dislikes 是"合并后的最终列表"**，
        # 所以还要把演化桶里已被用户删掉的条目清出去——否则删了下次又冒出来
        # （用户反馈「改了不变」的第二个成因）。
        # 只在 replaceEvolvedLikes=true 时做（脚本/CLI 直调不传这个标志，行为不变）。
        if data.get("replaceEvolvedLikes"):
            try:
                p = brain.reconcile_learned_buckets(
                    likes=_as_list("likes") or [],
                    dislikes=_as_list("dislikes") or [])
            except Exception as _e:  # noqa: BLE001
                brain.log_event("panel", f"清洗演化桶失败（不影响本次保存）：{_e}",
                                level="warn")
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, "persona": p, "onboarding": brain.onboarding_state()})


def _api_persona_snapshot_create(self, path, data):
    """手动给人格拍一张快照（persona_snapshots.jsonl）。"""
    if brain.READONLY:
        self._json({"error": "当前只读，无法拍快照"}, 403)
        return
    label = str(data.get("label") or "手动快照").strip()
    p = brain.load_persona()
    ver = brain.save_persona_snapshot(p, action="snapshot", source="手动", why=label)
    brain.log_event("panel", f"手动拍摄人格快照 v{ver}（{label}）")
    self._json({"ok": True, "version": ver, "label": label, "snapshots": brain.list_persona_snapshots(50)})


def _api_trash(self, path, data):
    """垃圾桶：列清单 / 打开文件夹（v6.41.71 从 _route_get 提为正式 POST 接口）。"""
    try:
        import trash as _trash_mod
        _act = str((data or {}).get("action") or "").strip().lower()
        _root = _trash_mod.trash_root()
        if _act == "open":
            _p = panels.open_folder("trash")
            self._json({"ok": True, "path": _p})
            return
        try:
            _info = _trash_mod.list_trash() or {}
        except Exception:
            _info = {}
        self._json({"ok": True,
                    "path": str(_info.get("dir") or _root),
                    "exists": bool(_info.get("exists", _root.exists())),
                    "count": int(_info.get("count") or 0),
                    "items": (_info.get("items") or [])[:50]})
    except Exception as _e:  # noqa: BLE001
        self._json({"ok": False, "error": str(_e)[:200]}, 500)


def _api_self_check(self, path, data):
    """灵枢自检（action: due / fix / 空=跑检查）。v6.41.71 补 POST 注册。"""
    try:
        import self_check as _sc
        _act = str((data or {}).get("action") or "").strip().lower()
        if _act == "due":
            self._json(_sc.due_for_check())
            return
        if _act == "fix":
            _rep = _sc.run_checks()
            _only = (data or {}).get("only")
            _r = _sc.apply_patches(
                _rep.get("checks"),
                only=[str(x) for x in _only] if isinstance(_only, list) and _only else None,
                dry_run=bool((data or {}).get("dry_run")))
            _sc.mark_checked()
            self._json({"ok": True, "patches": _r,
                        "summary": _sc.run_checks().get("summary")})
            return
        _rep = _sc.run_checks()
        _rep["due"] = _sc.due_for_check()
        _sc.mark_checked()
        self._json(_rep)
    except Exception as _e:  # noqa: BLE001
        self._json({"ok": False, "error": str(_e)[:200]}, 500)


def _api_persona_snapshot_delete(self, path, data):
    """删一条人格快照（移垃圾桶）。v6.41.71：原来只在 GET 路由里，POST 404。"""
    try:
        _ver = (data or {}).get("version")
        _r = brain.delete_persona_snapshot(_ver)
        _r["snapshots"] = brain.list_persona_snapshots(50)
        _r["keep"] = brain._snapshot_keep() if hasattr(brain, "_snapshot_keep") else 0
        self._json(_r)
    except (ValueError, PermissionError) as _e:
        self._json({"ok": False, "error": str(_e)}, 400)
    except Exception as _e:  # noqa: BLE001
        self._json({"ok": False, "error": str(_e)[:200]}, 500)


def _api_persona_snapshot_trim(self, path, data):
    """裁剪人格快照到上限。v6.41.71：原来只在 GET 路由里，POST 404。"""
    try:
        _keep = (data or {}).get("keep")
        _dry = bool((data or {}).get("dry_run"))
        _r = brain.trim_persona_snapshots(
            int(_keep) if _keep not in (None, "") else None, dry_run=_dry)
        _r["snapshots"] = brain.list_persona_snapshots(50)
        self._json(_r)
    except (ValueError, PermissionError) as _e:
        self._json({"ok": False, "error": str(_e)}, 400)
    except Exception as _e:  # noqa: BLE001
        self._json({"ok": False, "error": str(_e)[:200]}, 500)


def _api_persona_mind(self, path, data):
    if data.get("mode") == "tune":
        cur, rsn = _to_int(data.get("curiosity")), _to_int(data.get("reason"))
        if cur is None or rsn is None:
            self._json({"error": "curiosity / reason 必须是数字"}, 400)
            return
        dr = brain.mind_tune(cur, rsn,
                             why=data.get("why") or "面板调节")
    else:
        dr = brain.mind_set(data.get("curiosity"), data.get("reason"), why="面板设定")
    self._json({"ok": True, "drives": dr, "mind": brain.mind_state(),
                "persona": brain.load_persona()})



def _api_mind_weigh(self, path, data):
    r = brain.mind_weigh(data.get("topic", ""), data.get("benefit", 5),
                         data.get("cost", 5), data.get("confidence", 0.6),
                         data.get("urgency", 0.5))
    self._json({"ok": True, "result": r})



def _api_emotion(self, path, data):
    act = data.get("action", "now")
    if act == "check":
        r = brain.emotion_consistency_check(data.get("text", ""))
        self._json({"ok": True, "result": r,
                    "alerts": brain.emotion_checks_recent(10)})
        return
    if act == "feel":
        intensity = _to_num(data.get("intensity"), 0.6)
        if intensity is None:
            self._json({"error": "intensity 必须是数字"}, 400)
            return
        brain.feel(data.get("emotion", ""), intensity,
                   why=data.get("why", ""), about=data.get("about", ""),
                   decay_hours=data.get("decay_hours"))
        self._json({"ok": True, "mood": brain.mood_now(),
                    "rationality": brain.rationality(),
                    "emotion_arc": brain.emotion_arc(7),
                    "desires": brain.desire_state()})
        return
    if act == "evaluate":
        r = brain.emotion_evaluate(data.get("event", ""), data.get("polarity", "auto"),
                                   data.get("importance", 0.6),
                                   why=data.get("why", ""), about=data.get("about", ""))
        self._json({"ok": True, "result": r, "mood": brain.mood_now(),
                    "rationality": brain.rationality(),
                    "emotion_arc": brain.emotion_arc(7),
                    "desires": brain.desire_state()})
        return
    if act == "mirror":
        r = brain.emotion_mirror(data.get("emotion", ""), data.get("intensity", 0.5))
        self._json({"ok": True, "result": r, "mood": brain.mood_now(),
                    "rationality": brain.rationality(),
                    "emotion_arc": brain.emotion_arc(7),
                    "desires": brain.desire_state()})
        return
    if act == "config":
        updates = {}
        if data.get("empathy"):
            updates["empathy"] = {"level": data["empathy"]}
        if data.get("gain") is not None:
            gain = _to_num(data["gain"], 0.5)
            if gain is None:
                self._json({"error": "gain 必须是数字"}, 400)
                return
            updates["empathy"] = dict(updates.get("empathy", {}),
                                      gain=max(0.0, min(1.0, gain)))
        if data.get("max_intensity") is not None:
            mi = _to_num(data["max_intensity"], 0.5)
            if mi is None:
                self._json({"error": "max_intensity 必须是数字"}, 400)
                return
            updates["empathy"] = dict(updates.get("empathy", {}),
                                      max_intensity=max(0.0, min(1.0, mi)))
        if data.get("suppressed") is not None:
            updates["suppressed"] = data.get("suppressed") or []
        if data.get("notes") is not None:
            updates["notes"] = data.get("notes")
        cfg = brain.save_emotion_cfg(updates)
        self._json({"ok": True, "emotion_cfg": cfg, "mood": brain.mood_now(),
                    "rationality": brain.rationality()})
        return
    if act == "desire":
        amount = _to_num(data.get("amount"), 15)
        if amount is None:
            self._json({"error": "amount 必须是数字"}, 400)
            return
        brain.desire_satisfy(data.get("emotion", ""), amount)
        self._json({"ok": True, "mood": brain.mood_now(),
                    "rationality": brain.rationality(),
                    "emotion_arc": brain.emotion_arc(7),
                    "desires": brain.desire_state()})
        return
    # 走到这里只允许 now（或缺省不传）→ 返回当前心情快照；拼错/未知 action 明确报错，
    # 别"假成功"让人以为写进去了
    if act not in ("", "now"):
        self._json({"error": f"未知操作：{act}"}, 400)
        return
    self._json({"ok": True, "mood": brain.mood_now(),
                "rationality": brain.rationality(),
                "emotion_arc": brain.emotion_arc(7),
                "desires": brain.desire_state()})



def _api_link(self, path, data):
    act = data.get("action", "link")
    if act == "link":
        weight = _to_num(data.get("weight", 1.0), 1.0)
        if weight is None:
            self._json({"error": "weight 必须是数字"}, 400)
            return
        r = brain.link_memory(data.get("a", ""), data.get("b", ""),
                              data.get("relation", "相关"),
                              weight, data.get("why", ""))
    elif act == "unlink":
        r = {"ok": brain.unlink_memory(data.get("a", ""), data.get("b", ""))}
    elif act == "auto":
        r = brain.assoc_auto(dry_run=bool(data.get("dry_run")))
    else:
        self._json({"error": "未知操作"}, 400)
        return
    self._json({"ok": True, "result": r, "graph": brain.assoc_graph()})



def _api_daily(self, path, data):
    dry = bool(data.get("dry_run"))
    # 真跑会整理/归档记忆：必须显式 confirm，避免空 body 的误触/重放直接写盘
    if not dry and data.get("confirm") is not True:
        self._json({"error": "真跑每日整理需要显式传 confirm: true（或用 dry_run 先预演）"}, 400)
        return
    r = brain.daily(dry_run=dry, force=bool(data.get("force")))
    self._json({"ok": True, "result": r, "overview": overview() if not dry else None,
                "workspace": workspace() if not dry else None})



def _api_skill_self_review(self, path, data):
    # LS-078 (v5.63): 只读模式下禁止通过 self-review 写入历史！
    if brain.READONLY:
        self._json({"error": "数据目录当前只读，无法执行 self-review 写历史"}, 403)
        return
    # P2-4：自审也记一笔（成长阶段要用"self-review 次数"）
    try:
        growth.record_doctor_run(0, 0, 0, kind="self-review")
    except Exception:  # noqa: BLE001
        pass
    r = growth.self_review(force=bool(data.get("force")),
                           days=_to_int(data.get("days", 3) or 3, 3) or 3)
    self._json({"ok": True, "result": r})



def _api_seed(self, path, data):
    self._json({"error": "人格不再由预写种子生成，请用 /api/persona/edit"}, 410)



def _api_dream(self, path, data):
    # 做梦会重放/巩固/遗忘记忆：必须显式 confirm，空 body 不触发真实写盘
    if data.get("confirm") is not True:
        self._json({"error": "开始做梦需要显式传 confirm: true"}, 400)
        return
    report = brain.dream(trigger="panel")
    self._json({"ok": True, "report": report, "overview": overview()})



def _api_dream_auto(self, path, data):
    # 一键自动做梦：机器重放 → 启发式压缩 → 直接沉淀（不需要再人工审核
    # pending）。产出照旧标 review="pending"，仍可在记忆页复核。
    if data.get("confirm") is not True:
        self._json({"error": "自动做梦需要显式传 confirm: true"}, 400)
        return
    if brain.READONLY:
        self._json({"error": "记忆库当前只读，无法自动做梦沉淀"}, 403)
        return
    r = brain.auto_dream(trigger="panel")
    self._json({"ok": True, "result": r, "overview": overview()})



def _api_dream_instruction(self, path, data):
    # 生成给 AI 的深度做梦指令：面板拿到现成文本，一键复制发给 AI，
    # AI 读 pending.json → 压缩成 apply.json → dream --apply。
    # AI 产出的记忆仍标待审核，人工在记忆页过目——这道闸不绕开。
    # 「现在做梦」按钮已改为 auto_dream（直接沉淀、不留 pending），
    # 所以这里没有 pending 时就先跑一次深度做梦把碎片攒成任务。
    if brain.READONLY:
        self._json({"error": "记忆库当前只读，无法生成做梦任务"}, 403)
        return
    pend = brain.load_dream_pending()
    if not pend:
        brain.dream(trigger="panel")
        pend = brain.load_dream_pending()
    if not pend:
        self._json({"error": "梦很安静：没有可整理的记忆碎片"}, 400)
        return
    c = len(pend.get("clusters") or [])
    instr = (
        f"请帮我完成一次深度做梦整理（任务 {pend.get('task_id')}）：\n"
        f"1. 运行 `python scripts/brain.py dream` 查看 {c} 组碎片（或直接读 "
        f"{(brain.HOME / 'dreams' / 'pending.json')}）；\n"
        "2. 把每组碎片压缩成更抽象、更持久的长期记忆（不要逐条复述原文），"
        "按 pending.json 里的 apply_schema 填写 memories / persona_updates / forget；\n"
        "3. 把结果写成 apply.json 并执行 `python scripts/brain.py dream --apply apply.json`。\n"
        "注意：不要编造记忆里没有的细节；人格 traits 改动只给小幅增量；"
        "产出会进入待审核，用户会在面板记忆页复核。"
    )
    self._json({"ok": True, "instruction": instr, "task_id": pend.get("task_id"),
                "clusters": c})



def _api_dream_apply(self, path, data):
    result = data.get("result") or {}
    if isinstance(result, str):
        result = json.loads(result)
    applied = brain.apply_dream(result)
    self._json({"ok": True, "applied": applied, "overview": overview()})



def _api_dream_draft(self, path, data):
    draft = data.get("draft")
    if draft is None:
        brain.clear_dream_draft()  # 传 null = 清空草稿
        self._json({"ok": True, "draft": None})
        return
    if isinstance(draft, str):
        try:
            draft = json.loads(draft)  # 允许前端直接传 JSON 文本
        except json.JSONDecodeError as exc:
            self._json({"error": f"草稿 JSON 解析失败：{exc}"}, 400)
            return
    if not isinstance(draft, dict):
        self._json({"error": "草稿必须是 JSON 对象"}, 400)
        return
    brain.save_dream_draft(draft)
    self._json({"ok": True, "draft": brain.load_dream_draft()})


def _api_dream_verify_done(self, path, data):
    """标记梦抽检样本已复核（FEAT-01）。"""
    if brain.READONLY:
        self._json({"error": "当前只读，无法完成复核"}, 403)
        return
    res = brain.mark_verify_reviewed()
    brain.log_event("panel", "梦抽检样本标记为已复核")
    self._json({"ok": True, "verify_sample": res})



def _api_conflict_resolve(self, path, data):
    """一键裁决冲突（FEAT-04）：winner 取代 loser。"""
    winner = str(data.get("winner") or "").strip()
    loser = str(data.get("loser") or "").strip()
    if not winner or not loser:
        self._json({"error": "缺少 winner 或 loser 参数"}, 400)
        return
    try:
        res = brain.resolve_conflict_pair(winner, loser)
        self._json(res)
    except Exception as exc:
        self._json({"error": str(exc)}, 400)


def _api_memory_edit(self, path, data):
    mid = data.get("id")
    # 读-改-写整体加锁：save_all 是整库快照覆写，不加锁会覆盖掉并发写入
    with brain._locked(brain.HOME / "hippocampus.jsonl"):
        records = brain.load_all()
        target = next((m for m in records if m["id"] == mid), None)
        if not target:
            self._json({"error": "没有这条记忆"}, 404)
            return
        for key in ("text", "gist", "pinned"):
            if key in data:
                target[key] = data[key]
        # v6.41.41：pinned_mode（permanent/review）随 pinned 一起可改。
        # 之前只收 pinned → 单条/批量 pin 全部落成 review，而前端 toast
        # 说的是"已置顶为永久记忆"——谎报。白名单校验防手滑写脏值。
        if "pinned_mode" in data:
            _pm = str(data["pinned_mode"] or "review").strip().lower()
            if _pm not in ("permanent", "review"):
                self._json({"error": "pinned_mode 只能是 permanent / review"}, 400)
                return
            target["pinned_mode"] = _pm
            # 置顶时才允许带模式；取消置顶时模式跟着清掉，避免残留旧值
            if data.get("pinned") is False:
                target["pinned_mode"] = "review"
        if "kind" in data:
            kind = str(data["kind"] or "").strip()
            if kind not in brain.KINDS:  # 白名单：防恶意/手滑写入怪异类型
                self._json({"error": f"kind 只能是：{'、'.join(brain.KINDS)}"}, 400)
                return
            target["kind"] = kind
        if "importance" in data:
            imp = _to_num(data["importance"])
            if imp is None:
                self._json({"error": "importance 必须是数字"}, 400)
                return
            target["importance"] = round(max(0.0, min(1.0, imp / 10 if imp > 1 else imp)), 3)
        if "tags" in data:
            tags = data["tags"]
            if not isinstance(tags, list):
                self._json({"error": "tags 必须是数组"}, 400)
                return
            target["tags"] = [str(t).strip() for t in tags if str(t).strip()]
        brain.save_all(records)
    self._json({"ok": True, "memory": memory_view(target)})



def _api_forget(self, path, data):
    ok = brain.forget(data.get("id", ""))
    self._json({"ok": ok})



def _api_diag_fix_links(self, path, data):
    # 自诊断配套的一键修复：摘除断链引用（只清链不删记忆，零数据损失）
    self._json(brain.fix_dead_links())



def _api_memory_dust(self, path, data):
    # 淡忘可逆通道：fold 折叠（原文收起）/ unfold 解压还原 / revive 彻底复活 / fold-all 一键批量折叠释放
    act = data.get("action", "fold")
    mid = data.get("id", "")
    if act == "fold-all":
        # IDEA-05: 一键批量折叠淡忘区未折叠记录
        dust_rows = [m for m in brain.load_all() if m.get("layer") == "dust" and not m.get("folded")]
        folded_cnt = 0
        for m in dust_rows:
            try:
                brain.fold(m["id"])
                folded_cnt += 1
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        self._json({"ok": True, "action": "fold-all", "folded_count": folded_cnt})
        return
    if act == "fold":
        m = brain.fold(mid)
    elif act == "unfold":
        m = brain.unfold(mid)
    elif act == "revive":
        layer = data.get("layer") or "cortex"
        m = brain.revive(mid, layer=layer)
    else:
        self._json({"error": "action 只能是 fold / unfold / revive / fold-all"}, 400)
        return
    self._json({"ok": True, "action": act, "memory": memory_view(m)})



def _api_memory_purge(self, path, data):
    # #34 物理删除：双重确认在 memory.purge 内强制校验（dust 冷静期 7 天 + confirm=id 前 8 位）
    try:
        result = brain.purge(str(data.get("id", "")), str(data.get("confirm", "")))
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
        return
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, **result})



def _api_knowledge(self, path, data):
    act = data.get("action", "add")
    if act in ("add", "update"):
        bad = _bad_list(data, "points", "tags", "entities")
        if bad:
            self._json({"error": bad}, 400)
            return
    if act == "add":
        # 面板是本机人工操作 → source=user 直接 confirmed；
        # 前端若标明 AI 产出（source=ai）则落为待审核，走 review 流程。
        rec, how = growth.add_knowledge(
            data.get("title", ""), data.get("body", ""), data.get("topic", ""),
            data.get("points"), data.get("tags"), data.get("entities"),
            source=data.get("source", "user"))
        self._json({"ok": True, "how": how, "knowledge": rec, "workspace": workspace()})
    elif act == "update":
        rec = growth.update_knowledge(
            data.get("id", ""), title=data.get("title"), topic=data.get("topic"),
            body=data.get("body"), points=data.get("points"),
            tags=data.get("tags"), entities=data.get("entities"),
            pinned=data.get("pinned"))
        self._json({"ok": True, "knowledge": rec, "workspace": workspace()})
    elif act == "delete":
        self._json({"ok": growth.delete_knowledge(data.get("id", "")), "workspace": workspace()})
    elif act == "review":
        rec = growth.set_knowledge_status(data.get("id", ""), "confirmed")
        self._json({"ok": bool(rec), "knowledge": rec, "workspace": workspace()})
    elif act == "discard":
        rec = growth.set_knowledge_status(data.get("id", ""), "discarded")
        self._json({"ok": bool(rec), "knowledge": rec, "workspace": workspace()})
    elif act == "verify":
        # 记一次验证：证据等级自动+1（E0→E4 封顶），验证过的结论检索时优先
        try:
            rec = growth.knowledge_verify(data.get("id", ""),
                                          note=str(data.get("note") or ""),
                                          level=data.get("level"))
        except (KeyError, ValueError) as exc:
            self._json({"error": str(exc)}, 400)
            return
        self._json({"ok": True, "knowledge": rec, "workspace": workspace()})
    elif act == "tidy":
        self._json({"ok": True, "report": growth.tidy_knowledge(), "workspace": workspace()})
    elif act == "tidy/apply":
        result = data.get("result") or {}
        if isinstance(result, str):
            result = json.loads(result)
        self._json({"ok": True, "applied": growth.apply_tidy(result), "workspace": workspace()})
    else:
        self._json({"error": "未知操作"}, 400)



def _api_note(self, path, data):
    act = data.get("action", "write")
    if act in ("write", "update"):
        bad = _bad_list(data, "tags", "memory_ids")
        if bad:
            self._json({"error": bad}, 400)
            return
    if act == "write":
        rec, how = growth.write_note(
            data.get("type", "journal"), data.get("title", ""), data.get("body", ""),
            data.get("mood", ""), data.get("tags"), data.get("memory_ids"),
            append_same_day=bool(data.get("append", True)))
        self._json({"ok": True, "how": how, "note": rec, "workspace": workspace()})
    elif act == "update":
        rec = growth.update_note(data.get("id", ""), title=data.get("title"),
                                 body=data.get("body"), mood=data.get("mood"),
                                 tags=data.get("tags"))
        self._json({"ok": True, "note": rec, "workspace": workspace()})
    elif act == "delete":
        self._json({"ok": growth.delete_note(data.get("id", "")), "workspace": workspace()})
    else:
        self._json({"error": "未知操作"}, 400)



def _api_skill(self, path, data):
    act = data.get("action", "list")
    if act == "new":
        res = growth.create_skill(data.get("name", ""), data.get("description", ""),
                                  data.get("body", ""), bool(data.get("force")))
        self._json({"ok": True, "skill": res, "workspace": workspace()})
    elif act == "edit":
        res = growth.edit_skill(data.get("name", ""), data.get("body"),
                                data.get("append"), data.get("description"))
        self._json({"ok": True, "skill": res, "workspace": workspace()})
    elif act == "enable":
        res = growth.set_skill_enabled(data.get("name", ""), True)
        self._json({"ok": True, "result": res, "workspace": workspace()})
    elif act == "disable":
        res = growth.set_skill_enabled(data.get("name", ""), False)
        self._json({"ok": True, "result": res, "workspace": workspace()})
    elif act == "install":
        _name = data.get("name", "")
        _src_pref = str(data.get("source") or "").strip().lower()
        _from = None
        if _src_pref in ("npm", "git") and _name:
            try:
                _dir, _kind = growth.resolve_source(_name, force_pull=True, prefer=_src_pref)
                _from = str(_dir)
            except KeyError as exc:
                self._json({"error": f"{_src_pref} 下载源不可用：{exc}"}, 502)
                return
        # LS-086 & LS-087 (v5.63): 统一风险确认字段（兼容 accept_risk、accepted_risk 与 yes）
        # 并统一技能安装结果包装字段：返回 {"ok": True, "result": res, "skill": res} 双键对齐前端契约
        risk_ok = bool(data.get("accept_risk") or data.get("accepted_risk") or data.get("yes"))
        res = growth.install_skill(_name, force=bool(data.get("force")), from_dir=_from,
                                   accept_risk=risk_ok)
        self._json({"ok": True, "result": res, "skill": res, "workspace": workspace()})
    elif act == "uninstall" or act == "delete":
        # LS-085（v5.71）：统一技能操作的 action 协议——delete 是前端实际发送的名字
        res = growth.uninstall_skill(data.get("name", ""), managed_only=True)
        self._json({"ok": True, "skill": res, "workspace": workspace()})
    elif act == "check":
        # LS-085: 自检 = 列出技能区 + 全局根目录状态（前端"自检"按钮走这条）
        res = growth.scan_skills()
        self._json({"ok": True, "skills": res, "workspace": workspace()})
    elif act == "show":
        # LS-085: show = locate（前端查看/编辑入口用它定位技能）
        res = growth.locate_skill(data.get("name", ""), data.get("root"))
        self._json({"ok": True, "skill": res})
    elif act == "use":
        res = growth.locate_skill(data.get("name", ""), data.get("root"))
        self._json({"ok": True, "skill": res})
    elif act == "borrow":
        sk = growth.locate_skill(data.get("name", ""), data.get("root"))
        res = growth.create_skill(sk["name"], sk["meta"].get("description", ""), sk["body"])
        self._json({"ok": True, "skill": res, "workspace": workspace()})
    elif act == "root_add":
        res = growth.add_skill_root(data.get("path", ""))
        self._json({"ok": True, "result": res, "workspace": workspace()})
    elif act == "root_remove" or act == "root_rm":
        # LS-085: root_rm 是前端实际发送的名字（与 root_remove 同义）
        res = growth.remove_skill_root(data.get("path", ""))
        self._json({"ok": True, "result": res, "workspace": workspace()})
    elif act == "scan":
        res = growth.scan_skills()
        self._json({"ok": True, "skills": res, "workspace": workspace()})
    else:
        self._json({"error": f"未知 action: {act}"}, 400)

def _api_skill_dsh_repair(self, path, data):
    """修复 DSH 里残缺的 lingshu-skill 副本（空壳目录 + 被移除的声明）。"""
    profile = data.get("profile") or None
    res = growth.repair_dsh_lingshu_copy(profile)
    brain.log_event("panel",
                    f"DSH 副本修复请求 profile={profile or 'all'} → "
                    f"repaired={res.get('repaired')} errors={res.get('errors')}")
    self._json({"ok": bool(res.get("ok")), "result": res,
                "workspace": workspace()})


def _kill_lingshu_children() -> list:
    """杀掉占用灵枢文件的 python 后台子进程（AUD-01 规范收敛）。

    DSH 运行时 pnpm 无法 rename 被占用的目录，强制更新前先停掉这些子进程。
    排除面板自身进程；严格限定命令行包含 brain.py，淘汰过时的 wmic，
    采用 PowerShell CIM 作为标准跨平台 Windows 路径。单条失败不影响其余。
    返回 [{pid, cmd}]（cmd 为截断摘要）。
    """
    me = os.getpid()
    procs = []  # (pid, cmdline)
    try:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
              "Where-Object {$_.CommandLine -like '*brain.py*'} | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json")
        p = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        out = (p.stdout or "").strip()
        if out:
            items = json.loads(out)
            if isinstance(items, dict):
                items = [items]
            for it in items:
                try:
                    procs.append((int(it.get("ProcessId") or 0),
                                  str(it.get("CommandLine") or "")))
                except (TypeError, ValueError):
                    continue
    except Exception as e2:
        brain.log_event("panel", f"PowerShell 枚举灵枢子进程失败：{e2}", level="warn")
    killed = []
    for pid, cmd in procs:
        if not pid or pid == me:
            continue
        low = (cmd or "").lower()
        if "brain.py" not in low:
            continue
        try:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            if r.returncode == 0:
                killed.append({"pid": pid, "cmd": (cmd or "")[:120]})
            else:
                brain.log_event("panel", f"taskkill {pid} 失败：{(r.stderr or r.stdout or '').strip()[:120]}",
                                level="warn")
        except Exception as e:
            brain.log_event("panel", f"taskkill {pid} 异常：{e}", level="warn")
    if killed:
        brain.log_event("panel",
                        f"强制更新前停止灵枢子进程 {len(killed)} 个："
                        + ", ".join(str(k['pid']) for k in killed))
    return killed


def _api_skill_dsh_force_update(self, path, data):
    """强制在线更新 DSH 副本：停灵枢子进程 → 拉最新源 → 原地覆盖所有 DSH profile。"""
    import traceback
    killed, profiles, install_res = [], [], None
    try:
        # a) 先检查是否真的需要更新：所有副本已最新就免杀进程
        try:
            chk = growth.update_check("lingshu", force_pull=False, auto=True)
        except Exception:
            chk = {}
        src_ver = str(chk.get("source_version") or chk.get("version") or "")
        states = growth.dsh_lingshu_copy_state()
        need = any(
            (c["state"] != "ok" and c["state"] != "not_installed")
            or (src_ver and c.get("version") and str(c["version"]) != src_ver)
            for c in states)
        if not need:
            self._json({"ok": True, "killed": [], "profiles": [],
                        "note": "所有 DSH 副本已是最新，无需更新"})
            return
        # b) 停掉占用文件的灵枢 python 子进程
        killed = _kill_lingshu_children()
        # c) 走既有安装链路拉最新版到本地全局副本（远程源由 install_skill 内部解析）
        install_res = growth.install_skill("lingshu", True, None, accept_risk=True)
        brain.log_event("panel", f"DSH 强制更新：全局副本安装 → {install_res.get('state')}")
        # d) 对每个有 lingshu 目录的 profile 强制覆盖（内容不一致才写）
        before = {c["profile"]: c["state"] for c in states}
        rep = growth.repair_dsh_lingshu_copy(None, force=True)
        after_states = {c["profile"]: c for c in growth.dsh_lingshu_copy_state()}
        for prof in (rep.get("repaired") or []) + [e["profile"] for e in (rep.get("errors") or [])]:
            if prof in profiles:
                continue
            a = after_states.get(prof) or {}
            profiles.append({
                "profile": prof,
                "state_before": before.get(prof),
                "state_after": a.get("state"),
                "updated_files": (rep.get("updated_files") or {}).get(prof, 0),
            })
        brain.log_event("panel", f"DSH 副本强制更新完成：killed={len(killed)} "
                                 f"profiles={[(p['profile'], p['state_after']) for p in profiles]}")
        self._json({"ok": bool(rep.get("ok")), "killed": killed,
                    "profiles": profiles,
                    "install": {"state": install_res.get("state")},
                    "note": "已原地更新 DSH 副本，重启 DSH 生效"})
    except Exception as e:
        brain.log_event("panel", "DSH 副本强制更新失败："
                        + traceback.format_exc()[-500:], level="warn")
        self._json({"ok": False, "error": str(e), "killed": killed,
                    "profiles": profiles}, 500)



def _api_evolve(self, path, data):
    row = growth.log_evolution(data.get("kind", "self"), data.get("title", ""),
                               data.get("detail", ""), data.get("refs") or [])
    self._json({"ok": True, "evolution": row, "workspace": workspace()})



def _api_persona_interview(self, path, data):
    p = brain.persona_interview(data.get("name", ""), data.get("traits", ""),
                                data.get("style", ""), data.get("values", ""),
                                data.get("callme", ""), data.get("self_name", ""),
                                bool(data.get("unsure")))
    self._json({"ok": True, "persona": p, "onboarding": brain.onboarding_state()})



def _api_persona_self(self, path, data):
    p = brain.persona_self_author(data.get("name", ""), data.get("traits", ""),
                                  data.get("likes", ""), data.get("dislikes", ""),
                                  data.get("habits", ""), data.get("insights", ""),
                                  data.get("style", ""), data.get("values", ""),
                                  data.get("callme", ""), data.get("self_name", ""))
    self._json({"ok": True, "persona": p, "onboarding": brain.onboarding_state()})



def _api_persona_rollback(self, path, data):
    idx = _to_int(data.get("index"))
    if idx is None:
        self._json({"error": "index 必须是数字"}, 400)
        return
    try:
        p = brain.persona_rollback(idx)
    except (ValueError, IndexError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, "persona": p})


def _api_persona_snapshot_rollback(self, path, data):
    """按自动快照 version 回滚 persona.json（回滚前自动再存一份"回滚前"快照，可再回回）。"""
    version = _to_int(data.get("version"))
    if version is None or version <= 0:
        self._json({"error": "version 必须是正整数"}, 400)
        return
    p = brain.rollback_persona_snapshot(int(version))
    if p is None:
        self._json({"error": f"找不到快照 version={version}，或快照文件损坏"}, 404)
        return
    self._json({"ok": True, "persona": p, "rolled_back_to": int(version)})



def _api_memory_review(self, path, data):
    mid, act = data.get("id", ""), data.get("action", "")
    if act not in ("confirm", "discard"):
        self._json({"error": "action 只能是 confirm / discard"}, 400)
        return
    try:
        r = brain.set_memory_review(mid, act)
    except (ValueError, PermissionError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, "memory": r, "review_counts": brain.review_counts()})



def _api_memory_bulk(self, path, data):
    try:
        r = brain.bulk_memory_action(data.get("ids") or [],
                                     data.get("action", ""), data.get("value"))
    except (ValueError, PermissionError) as exc:
        self._json({"error": str(exc)}, 400)
        return
    self._json({"ok": True, "result": r, "review_counts": r.get("review_counts")})



def _api_memory_boost(self, path, data):
    """遗忘纠正：把一条记忆的稳定度×1.5、刷新访问时间。"""
    mid = str(data.get("id") or "")
    if not mid:
        self._json({"error": "缺记忆 id"}, 400)
        return
    try:
        r = brain.boost(mid)
    except LookupError:
        self._json({"error": "找不到这条记忆（可能已删除或已归档）"}, 400)
        return
    except PermissionError:
        self._json({"error": "只读模式不能纠正遗忘"}, 403)
        return
    self._json({"ok": True, "result": r})


def _api_memory_rebuild_embeds(self, path, data):
    """一键重建全库 embedding 向量（force=true 全量重算，false 只补缺失/模型不符）。"""
    force = bool(data.get("force"))
    try:
        r = brain.memory.rebuild_embeddings(force=force)
    except PermissionError:
        self._json({"error": "当前数据目录只读，无法重建 embedding"}, 403)
        return
    except RuntimeError as exc:
        self._json({"error": str(exc)}, 502)
        return
    self._json({"ok": True, "result": r})


def _api_mode(self, path, data):
    mode = str(data.get("mode", "") or "").lower()
    if mode not in ("work", "human", "auto"):
        self._json({"error": "mode 只能是 work / human / auto"}, 400)
        return
    brain.config_set("mode", mode)
    self._json({"ok": True, "mode": mode})



def _api_logs_post(self, path, data):
    act = str(data.get("action") or "clear")
    if act == "clear":
        n = brain.clear_logs()
        self._json({"ok": True, "cleared": n,
                    "logs": brain.read_logs(200)})
        return
    if act == "delete":
        n = brain.clear_logs(ts=data.get("ts"), kind=data.get("kind"),
                             msg=data.get("msg"))
        self._json({"ok": True, "deleted": n,
                    "logs": brain.read_logs(200)})
        return
    self._json({"error": "action 只能是 clear / delete"}, 400)



def _api_panels(self, path, data):
    # 自定义面板管理：全部转发给 panels.py，统一中文错误消息回给前端
    act = str(data.get("action") or "")
    try:
        if act == "activate":
            pname = str(data.get("name") or "")
            panels.activate(pname)
            self._json({"ok": True, "active": panels._active_name() or "default"})
            return
        if act == "deactivate":
            panels.deactivate()
            self._json({"ok": True, "active": "default"})
            return
        if act == "delete":
            # source: installed=已安装目录 / market=市场目录
            panels.delete(str(data.get("name") or ""),
                          str(data.get("source") or "installed"))
            self._json({"ok": True})
            return
        if act == "open-folder":
            p = panels.open_folder(str(data.get("which") or "installed"))
            self._json({"ok": True, "path": p})
            return
        if act == "upload":
            # 上传 = 把已安装面板剪切移动到市场目录；同名冲突 → 409
            r = panels.upload(str(data.get("name") or ""))
            self._json(r)
            return
        if act == "install":
            # 从市场安装（市场源复制保留）；zip 形式现场解压校验
            r = panels.install(str(data.get("name") or ""))
            self._json(r)
            return
        self._json({"error": "action 只能是 activate / deactivate / delete / "
                             "open-folder / upload / install"}, 400)
    except FileExistsError as exc:
        self._json({"error": f"{exc}（请改个名字后重试）"}, 409)
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
    except Exception as exc:
        self._log_write_failure(f"panels {act}", exc, 500)
        self._json({"error": "面板操作失败，详情见运行日志"}, 500)



def _fish_soul_import(dry_run: bool = True) -> dict:
    """把肥鱼 soul.db 的活跃记忆导回灵枢（面板按钮用）。dry_run 只统计不写。"""
    import fish_soul_bridge as _fsb
    rep = _fsb.import_from_fish_soul(limit=500, dry_run=dry_run)
    cands = rep.get("candidates") or []
    try:
        have = {str(m.get("text") or "").strip() for m in brain.load_all()}
    except Exception:
        have = set()
    new = [c for c in cands if c["content"] not in have]
    written = 0
    if not dry_run:
        alias = {"feeling": "emotion", "event": "episode", "diary": "episode"}
        for c in new:
            k = alias.get(c.get("kind") or "", c.get("kind") or "fact")
            if k not in brain.KINDS:
                k = "fact"
            try:
                imp = min(1.0, max(0.3, (float(c.get("importance")) / 5.0)
                                   if c.get("importance") is not None else 0.5))
            except (TypeError, ValueError):
                imp = 0.5
            try:
                brain.remember(c["content"], kind=k, importance=imp,
                               tags=["肥鱼", "导入"], source="ai")
                written += 1
            except Exception:
                pass
    return {"ok": True, "found": len(cands), "new": len(new), "written": written,
            "dry_run": dry_run,
            "hint": "已把肥鱼聊天里的记忆导回灵枢" if not dry_run
                    else "预览：加动作 --apply（面板点「导入」）才真写"}


def _api_extensions(self, path, data):
    # 拓展商店操作：install=导出内置适配插件到 extensions/installed/
    act = str(data.get("action") or "")
    try:
        if act == "install":
            r = panels.export_extension(str(data.get("id") or ""))
            brain.log_event("panel", f"导出拓展 {r.get('id')} → {r.get('installed_dir')}")
            self._json(r)
            return
        if act == "open-folder":
            p = panels.open_folder("extensions")
            self._json({"ok": True, "path": p})
            return
        if act == "cloud-download":
            # 从云端商店拉 extensions/<id>.zip 单独下载安装（不拉整个仓库）
            r = panel_cloud.cloud_extension_download(str(data.get("id") or ""))
            brain.log_event("panel", f"云端下载拓展 {r.get('id')}")
            self._json(r)
            return
        if act == "fish-soul-export":
            # 把灵枢人格+记忆导出成 dsh-fish-soul 能导入的格式（人格卡 + 记忆文件）
            import fish_soul_bridge as _fsb
            _per = brain.load_persona()
            try:
                _mems = brain.load_all()
            except Exception:
                _mems = []
            r = _fsb.export_for_fish_soul(_per, _mems, limit=int(data.get("limit") or 500))
            brain.log_event("panel", f"导出给肥鱼：人格卡+{r.get('memory_count')}条记忆")
            self._json(r)
            return
        if act == "fish-soul-import":
            _dry = bool(data.get("dry_run", True))
            r = _fish_soul_import(_dry)
            self._json(r)
            return
        if act == "fish-soul-character":
            # 把灵枢人格（人格卡/成长/世界书）同步到肥鱼「角色」页
            import fish_soul_sync as _fss
            r = _fss.push_character()
            if r.get("changed"):
                brain.log_event("panel", "角色同步给肥鱼：" + ",".join(r["changed"]))
            self._json(r)
            return
        if act == "fish-soul-status":
            # 鱼外设总览：让鱼成为灵枢的附属——在灵枢面板一眼看清它的状态
            import fish_soul_sync as _fss
            self._json(_fss.peripheral_status())
            return
        self._json({"error": "action 只能是 install / cloud-download / open-folder / fish-soul-export / fish-soul-import / fish-soul-character / fish-soul-status"}, 400)
    except FileExistsError as exc:
        self._json({"error": str(exc)}, 409)
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
    except Exception as exc:
        self._log_write_failure(f"extensions {act}", exc, 500)
        self._json({"error": "拓展操作失败，详情见运行日志"}, 500)



def _api_panels_cloud(self, path, data):
    # 云端市场操作：publish=发布到云端（可带截图 base64）、
    # download=从云端装到本机、save-config=配置 Gitee/GitHub 仓库与 token
    act = str(data.get("action") or "")
    try:
        if act == "publish":
            pname = str(data.get("name") or "")
            shot_b64 = str(data.get("screenshot") or "")
            shot = None
            ext = ".png"
            if shot_b64:
                if "," in shot_b64:  # data:image/png;base64,xxx 前缀剥掉
                    head, shot_b64 = shot_b64.split(",", 1)
                    for e in (".png", ".jpg", ".jpeg", ".webp"):
                        if e in head:
                            ext = e
                            break
                import base64 as _b64
                shot = _b64.b64decode(shot_b64)
            r = panel_cloud.cloud_publish(pname, shot, ext)
            self._json(r)
            return
        if act == "download":
            r = panel_cloud.cloud_download(str(data.get("name") or ""))
            self._json(r)
            return
        if act == "clear-config":
            r = panel_cloud.set_config(gitee_repo="", gitee_token="",
                                       github_repo="", github_token="")
            self._json(r)
            return
        if act == "save-config":
            r = panel_cloud.set_config(
                gitee_repo=str(data.get("gitee_repo") or ""),
                gitee_token=str(data.get("gitee_token") or ""),
                github_repo=str(data.get("github_repo") or ""),
                github_token=str(data.get("github_token") or ""),
                branch=str(data.get("branch") or ""))
            self._json(r)
            return
        self._json({"error": "action 只能是 publish / download / save-config / clear-config"}, 400)
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
    except PermissionError as exc:
        self._json({"error": str(exc)}, 403)
    except Exception as exc:  # noqa: BLE001
        self._log_write_failure(f"panels cloud {act}", exc, 502)
        self._json({"error": str(exc) or "云端操作失败，详情见运行日志"}, 502)



def _api_panels_scaffold(self, path, data):
    # 生成最小面板骨架：方便 AI/用户起步（AI 创建自定义面板的落地入口）
    pname = str(data.get("name") or "").strip()
    ptitle = str(data.get("title") or "").strip()
    try:
        self._json(panels.scaffold(pname, ptitle))
    except FileExistsError as exc:
        self._json({"error": str(exc)}, 409)
    except ValueError as exc:
        self._json({"error": str(exc)}, 400)
    return


# --------------------------------------------------------------- 扩展：Ollama 一键安装
# 下载 URL 固定常量：绝不接受前端传入 URL，避免被当成任意下载代理滥用
_OLLAMA_URL = "https://ollama.com/download/ollama-windows-amd64.zip"
_OLLAMA_INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA")
                           or str(Path.home() / "AppData/Local")) / "Programs/Ollama"
_OLLAMA_PORT = 11434
_OLLAMA_MODEL = "nomic-embed-text"
# 探测用地址写死 127.0.0.1，不要用 localhost：Windows 上 localhost 先解析成 ::1、
# 失败再试 IPv4，端口没人听时每次探测要等满两倍超时才返回（实测 4.0s vs 2.0s）。
# 面板打开「本地能力」页的第一屏就卡在这上面，所以这里只要 1 秒。
_OLLAMA_PROBE_URL = f"http://127.0.0.1:{_OLLAMA_PORT}/api/tags"
_OLLAMA_PROBE_TIMEOUT = 1.0


def _ollama_state_path() -> Path:
    return brain.HOME / "downloads" / "ollama_state.json"


def _ollama_zip_path() -> Path:
    return brain.HOME / "downloads" / "ollama-windows-amd64.zip"


_OLLAMA_STATE_LOCK = threading.Lock()   # state 文件多线程读写互斥（setup/download/probe/status 三处同时碰）
_OLLAMA_DOWNLOAD_LOCK = threading.Lock()  # 下载 zip 互斥：sync + async 不能同时写同一个文件


# Ollama zip SHA256 清单（键 = 文件名，值 = 官方 hex）。ollama.com 版本更新后哈希会变，
# 键匹配不上时不阻断（只 warn + 沿用启发式校验）；键匹配上则必须严格比对。
# 占位空 dict：官方发布页（github.com/ollama/ollama/releases）未公开稳定 sha256 清单，
# 待维护者从 release 页核实后填入，如 "ollama-windows-amd64.zip": "<64位hex>"。
_OLLAMA_ZIP_SHA256: dict = {}

_OLLAMA_ZIP_NAME = Path(_OLLAMA_URL).name


def _ollama_validate_zip(path: Path) -> None:
    """下载后校验：先比对 SHA256（清单里有该文件名时），再做启发式校验
    （拒绝半截 / 非 zip / 不含 ollama.exe 的归档）。"""
    expected = _OLLAMA_ZIP_SHA256.get(_OLLAMA_ZIP_NAME)
    if expected:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        actual = h.hexdigest()
        if actual.lower() != str(expected).lower():
            raise RuntimeError(f"zip SHA256 校验失败：期望 {expected}，实际 {actual}")
    else:
        brain.log_event("ollama", f"{_OLLAMA_ZIP_NAME} 不在 SHA256 清单中，仅做启发式校验", level="warn")
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"zip 内部成员损坏：{bad}")
            names = zf.namelist()
            exe_names = [n for n in names
                         if n.lower().endswith("ollama.exe") and not n.endswith("/")]
            if not exe_names:
                raise RuntimeError("zip 内未找到 ollama.exe（可能非官方归档或已损坏）")
            # 顺手再扫一遍 zip slip（_ollama_safe_extractall 里也会扫，这里早失败早报警）
            dest_r = path.parent.resolve()
            for member in names:
                try:
                    if not (path.parent / member).resolve().is_relative_to(dest_r):
                        raise RuntimeError(f"zip 含越界路径：{member}")
                except RuntimeError:
                    raise
                except Exception as exc:
                    raise RuntimeError(f"zip 成员解析失败：{member}") from exc
    except RuntimeError:
        raise
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"zip 文件损坏：{exc}") from exc


def _ollama_state_write(stage: str, **extra) -> None:
    """分阶段状态落盘：前端轮询 /api/extensions/ollama/status 时读这份。
    阶段名（状态机）：idle → downloading(带 percent) → downloaded
    → extracting → starting → pulling → done；任何一步失败 → error(带 detail)。
    加锁防止 setup 并发时 write 半截 JSON 被 read 读到。"""
    try:
        with _OLLAMA_STATE_LOCK:
            p = _ollama_state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            payload = {"stage": stage, "ts": time.time()}
            payload.update(extra)
            brain.atomic_json(p, payload)
    except OSError:
        pass  # 状态文件写失败只影响进度展示，不中断安装流程


def _ollama_state_read() -> dict:
    try:
        with _OLLAMA_STATE_LOCK:
            obj = json.loads(_ollama_state_path().read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _ollama_registry_dirs() -> list[Path]:
    """从 Windows 注册表读 Ollama 的安装目录（Inno Setup 卸载项）。

    Ollama 官方安装器（OllamaSetup.exe，含 /DIR=D:\\xxx 自定义盘符）用 Inno Setup，
    会把 InstallLocation / UninstallString 写进卸载注册表。这是发现"装在别的硬盘"
    最可靠的来源——官方 install.ps1 自己也用 Find-InnoSetupInstall 找它。
    非 Windows 或无 winreg 时静默返回空列表，不影响其它平台。
    """
    out: list[Path] = []
    if os.name != "nt":
        return out
    try:
        import winreg  # stdlib，仅 Windows
    except ImportError:
        return out
    roots = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        i = 0
        while True:
            try:
                child_name = winreg.EnumKey(key, i)
            except OSError:
                break
            i += 1
            try:
                child = winreg.OpenKey(key, child_name)
                try:
                    display, _ = winreg.QueryValueEx(child, "DisplayName")
                except OSError:
                    continue
                if "ollama" not in str(display).lower():
                    continue
                # 优先 InstallLocation；没有就从 UninstallString 里的 unins000.exe 反推目录
                loc = ""
                try:
                    loc, _ = winreg.QueryValueEx(child, "InstallLocation")
                except OSError:
                    pass
                if not loc:
                    try:
                        uninst, _ = winreg.QueryValueEx(child, "UninstallString")
                        uninst = str(uninst).strip().strip('"')
                        if uninst:
                            loc = str(Path(uninst).parent)
                    except OSError:
                        pass
                if loc:
                    p = Path(loc.strip().strip('"'))
                    if p.is_dir():
                        out.append(p)
            except OSError:
                continue
            finally:
                try:
                    winreg.CloseKey(child)
                except Exception as _e:
                    brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
        try:
            winreg.CloseKey(key)
        except Exception as _e:
            brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    return out


def _ollama_candidate_dirs() -> list[Path]:
    """所有可能的 ollama.exe 所在目录，按可信度排序（去重）。"""
    dirs: list[Path] = []
    # 1) 显式环境变量（用户/安装脚本指定的自定义位置，最高优先级）
    env_dir = os.environ.get("OLLAMA_INSTALL_DIR")
    if env_dir and Path(env_dir).is_dir():
        dirs.append(Path(env_dir))
    # 2) 注册表 Inno Setup（能找到 /DIR= 自定义盘符的安装）
    dirs.extend(_ollama_registry_dirs())
    # 3) 默认安装目录
    dirs.append(_OLLAMA_INSTALL_DIR)
    # 4) 常见非默认位置兜底（用户手动搬过、注册表又没写的情况）
    for base in (Path("C:\\"), Path("D:\\"), Path("E:\\")):
        for rel in ("Ollama", "Program Files\\Ollama", "Program Files (x86)\\Ollama"):
            dirs.append(base / rel)
    # 去重保序
    seen: set[str] = set()
    uniq: list[Path] = []
    for d in dirs:
        k = str(d).lower().rstrip("\\/")
        if k and k not in seen:
            seen.add(k)
            uniq.append(d)
    return uniq


def _ollama_exe() -> Path | None:
    """找 ollama.exe（多来源，兼容装在别的硬盘）。

    优先级：PATH（where.exe）→ OLLAMA_INSTALL_DIR 环境变量 → 注册表 Inno Setup
    → 默认目录 → 常见非默认路径。原来只查 PATH + 默认目录，装在 D:/E: 盘且没进
    PATH 时就误报"未安装"，即使用户已经装好了。
    """
    try:
        out = subprocess.run(["where.exe", "ollama"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=5).stdout.strip()
        first = out.splitlines()[0].strip() if out else ""
        if first.lower().endswith(".exe") and Path(first).is_file():
            return Path(first)
    except Exception as _e:
        brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    for d in _ollama_candidate_dirs():
        exe = d / "ollama.exe"
        if exe.is_file():
            return exe
    return None


def _ollama_probe() -> tuple[bool, set]:
    """一次探测 11434：返回 (服务是否在跑, 已拉取的模型名集合)。

    只发一次 HTTP：以前 status 里 serving / model_ready 各探一次、外加一个独立
    `/api/tags` 读取，本地没起 Ollama 时三连超时，面板「本地能力」要等 8 秒才出结果。
    连接失败和“起来了但没模型”必须区分开，所以用返回值而不是空列表表达。
    """
    try:
        with urllib.request.urlopen(_OLLAMA_PROBE_URL,
                                    timeout=_OLLAMA_PROBE_TIMEOUT) as resp:
            if resp.status != 200:
                return False, set()
            data = json.loads(resp.read().decode("utf-8"))
        names = {str(m.get("name") or "") for m in data.get("models") or []}
        return True, names
    except Exception:
        return False, set()


def _ollama_serving() -> bool:
    """11434 是否已有服务在跑（1 秒超时）。"""
    return _ollama_probe()[0]


def _ollama_tags() -> list:
    try:
        with urllib.request.urlopen(_OLLAMA_PROBE_URL,
                                    timeout=_OLLAMA_PROBE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [str(m.get("name") or "") for m in data.get("models") or []]
    except Exception:
        return []


def _ollama_model_names() -> set:
    """已拉取的模型名集合（精确匹配，避免子串误判）。"""
    return _ollama_probe()[1]


def _ollama_safe_extractall(zf: zipfile.ZipFile, dest: Path) -> None:
    """解压 zip 到 dest，拒绝 zip slip（成员名含 ../ 或绝对路径一律抛异常）。
    照搬 growth.py 同款防护逻辑。"""
    dest_r = dest.resolve()
    for member in zf.namelist():
        try:
            p = (dest / member).resolve()
        except Exception as exc:
            raise RuntimeError(f"zip 归档含非法成员名：{member}") from exc
        if not p.is_relative_to(dest_r):
            raise RuntimeError(f"zip 归档含越界路径成员：{member}")
    zf.extractall(dest)


def _ollama_embed_configured() -> bool:
    try:
        embed = brain.load_config().get("embed") or {}
        return ("11434" in str(embed.get("url") or "")
                and str(embed.get("model") or "") == _OLLAMA_MODEL)
    except Exception:
        return False


def _fallback_embed_enabled() -> bool:
    try:
        import fallback_embed
        return fallback_embed.cfg() is not None
    except Exception:
        return False


def ollama_status() -> dict:
    """状态汇总（GET）：installed/serving/model_ready/embed_configured + 下载安装进度。
    附带降级向量兜底（fallback_embed）开关状态：无 Ollama 时语义召回靠它兜底。"""
    state = _ollama_state_read()
    # 只探一次 11434：serving 与 model_ready 共用同一次结果（见 _ollama_probe）
    serving, models = _ollama_probe()
    exe = _ollama_exe()
    # v3.65：`ollama list` 里是 `nomic-embed-text:latest`，而 _OLLAMA_MODEL 不带 tag，
    # 精确匹配永远 False。比较时去掉 :tag 后缀（无 tag 视为 :latest）。
    def _bare(name: str) -> str:
        return name.split(":", 1)[0] if name else ""
    model_ready = any(_bare(m) == _bare(_OLLAMA_MODEL) for m in models)
    st = {
        "ok": True,
        "installed": exe is not None,
        "exe_path": str(exe) if exe else "",   # v3.65：让用户看到"在哪发现的"，便于核对非默认盘
        "serving": serving,
        "model_ready": model_ready,
        "embed_configured": _ollama_embed_configured(),
        "zip_exists": _ollama_zip_path().is_file(),
        "stage": str(state.get("stage") or "idle"),
        "percent": int(state.get("percent") or 0),
        "detail": str(state.get("detail") or ""),
    }
    st["fallback_enabled"] = _fallback_embed_enabled()
    # 语义召回综合状态：Ollama 就绪（服务+模型+已接入）或降级兜底开启，都算可用
    st["semantic_ready"] = (
        st["serving"] and st["model_ready"] and st["embed_configured"]
    ) or st["fallback_enabled"]
    return st


def _ollama_write_embed_cfg() -> None:
    """在 `config.json` 写锁内把 Ollama 的 embed 配置写进去。

    审计 panel_server.py:2599：Ollama 的 enable / setup / install / auto_probe
    原来都是 `brain.load_config()` → 改 `embed` → `brain.atomic_json(config.json)`
    **整份回写**，绕开了 `config_set` / `_set_cfg_path` 用的
    `_locked(HOME / "config.json")`。与设置页保存或 CLI `config set` 并发时，
    后写者会把对方刚设的 token / 阈值 / 档位静默覆盖掉——用户改完设置发现又变回去，
    却找不到原因。

    统一走这里：读-改-写在同一个锁内完成，和 `_set_cfg_path` 同一互斥口径。
    `_locked` 可重入，所以外层若已持锁也不会死锁。
    """
    with brain._locked(brain.HOME / "config.json"):
        cfg = brain.load_config()
        embed = cfg.get("embed") if isinstance(cfg.get("embed"), dict) else {}
        embed["url"] = f"http://localhost:{_OLLAMA_PORT}/api/embeddings"
        embed["model"] = _OLLAMA_MODEL
        cfg["embed"] = embed
        brain.atomic_json(brain.HOME / "config.json", cfg)


def _api_ollama_enable(self, path, data):
    """自动探测接管：Ollama 已在跑但没接入灵枢时，一键写好 embed 配置。
    模型没拉则先拉（同步，拉模型耗时可观但属于用户显式点按钮）。"""
    try:
        if not _ollama_serving():
            self._json({"ok": False, "error": "Ollama 服务未运行（11434 无响应）"}, 400)
            return
        # v3.65：去掉 :tag 比较，避免 `nomic-embed-text:latest` 被误判成没拉
        if not any(m.split(":", 1)[0] == _OLLAMA_MODEL.split(":", 1)[0]
                   for m in _ollama_model_names()):
            if not _ollama_pull_model():
                self._json({"ok": False, "error": f"模型 {_OLLAMA_MODEL} 拉取失败"}, 502)
                return
        _ollama_write_embed_cfg()
        self._json({"ok": True, "stage": "done"})
    except Exception as exc:
        self._log_write_failure("ollama enable", exc, 500)
        self._json({"ok": False, "error": "接入失败，详情见运行日志"}, 500)


def _api_ollama_setup(self, path, data):
    """一键开启向量记忆（v2.99 ②）：串联「已装跳过 → 未装复用 download/install
    → 起 serve → 拉模型 → 写 embed 配置」。所有长耗时步骤都丢进后台线程，
    HTTP 只负责启动任务并立即返回（前端轮询 status 看进度，规避 15s 超时）。"""
    try:
        # 幂等：上一轮流水线还在飞就直接拒绝，避免两个线程同时 pull/写 config
        stage = str(_ollama_state_read().get("stage") or "idle")
        if stage in ("downloading", "extracting", "starting", "pulling"):
            self._json({"ok": True, "already": True, "stage": stage})
            return
        threading.Thread(target=_ollama_setup_async,
                         name="ollama-setup", daemon=True).start()
        self._json({"ok": True, "stage": "started"})
    except Exception as exc:
        self._log_write_failure("ollama setup", exc, 500)
        self._json({"ok": False, "error": "一键任务启动失败，详情见运行日志"}, 500)


def _ollama_setup_async() -> None:
    """一键流水线（后台线程）：每一步前先探测，能用现成的绝不重复折腾。"""
    try:
        # ① 已装 Ollama → 跳过下载/解压；未装但 zip 已在 → 只解压；都没有 → 先下载
        if _ollama_exe() is None:
            zip_path = _ollama_zip_path()
            if not zip_path.is_file():
                _ollama_state_write("downloading", percent=0, detail="下载 Ollama（约1GB）")
                _ollama_download_sync()
                if not _ollama_zip_path().is_file():
                    _ollama_state_write("error", detail="Ollama 下载失败（网络问题），降级向量兜底仍在生效")
                    return
            _ollama_state_write("extracting", detail="解压到程序目录")
            _OLLAMA_INSTALL_DIR.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(_ollama_zip_path()) as zf:
                _ollama_safe_extractall(zf, _OLLAMA_INSTALL_DIR)
            if _ollama_exe() is None:
                _ollama_state_write("error", detail="解压后找不到 ollama.exe")
                return
        # ② 确保 serve 在跑（已在跑则 _ollama_start_serve 直接返回 True）
        _ollama_state_write("starting", detail="启动 ollama serve")
        if not _ollama_start_serve():
            _ollama_state_write("error", detail="ollama serve 启动失败（可稍后在面板重试）")
            return
        # ③ 拉模型（tags 里已有 → 跳过，避免重复下载）
        if _OLLAMA_MODEL not in _ollama_model_names():
            _ollama_state_write("pulling", detail=f"拉取模型 {_OLLAMA_MODEL}（首次较慢）")
            if not _ollama_pull_model():
                _ollama_state_write("error", detail=f"模型 {_OLLAMA_MODEL} 拉取失败（网络或磁盘问题）")
                return
        # ④ 写 embed 配置启用向量（与 enable/install 同款读-改-写）
        _ollama_write_embed_cfg()
        _ollama_state_write("done", percent=100, detail="语义召回已就绪（真模型向量）")
    except Exception as exc:
        _ollama_state_write("error", detail=f"一键流程失败：{exc}")


def _ollama_download(dest: Path, on_progress=None) -> None:
    """共享下载实现：流式分块写盘 + 进度回调 + 下载完立即校验（坏的就删掉防误装）。
    on_progress(percent, got_mb) 由调用方决定进度去向（sync 写 state、async 也写 state）。
    异常时删掉半截文件并 raise，调用方负责状态落盘与锁。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(_OLLAMA_URL,
                                 headers={"User-Agent": "lingshu-panel"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                pct = int(got * 100 / total) if total > 0 else 0
                if on_progress:
                    on_progress(pct, got // (1024 * 1024))
        _ollama_validate_zip(dest)   # 下载完立即校验（坏的就删掉防误装）
    except Exception:
        try:
            dest.unlink(missing_ok=True)   # 半截 zip / 校验失败 → 删掉防误装
        except OSError:
            pass
        raise


def _ollama_download_run(quiet_busy: bool = False) -> None:
    """下载主流程（#5 重构：sync/async 共用，不再两份重复代码）。
    持 _OLLAMA_DOWNLOAD_LOCK 防两个线程同时写同一个 zip；
    锁被占用时 quiet_busy=True（setup 线程里静默退出），
    False（面板触发）写状态提示等待复用现有 zip。
    在调用者所在线程内阻塞执行——调用方决定是否丢进后台线程。"""
    dest = _ollama_zip_path()
    if not _OLLAMA_DOWNLOAD_LOCK.acquire(blocking=False):
        if quiet_busy:
            return  # 另一个线程在下，不重复下载
        _ollama_state_write("downloading", detail="已有下载在进行中，等待复用现有 zip")
        return
    try:
        _ollama_download(dest, on_progress=lambda pct, mb: _ollama_state_write(
            "downloading", percent=pct, detail=f"{mb}MB"))
        _ollama_state_write("downloaded", percent=100, detail=str(dest))
    except Exception as exc:
        _ollama_state_write("error", detail=f"下载失败：{exc}")
    finally:
        _OLLAMA_DOWNLOAD_LOCK.release()


def _ollama_download_sync() -> None:
    """同步下载 zip（只在 setup 后台线程里调）。"""
    _ollama_download_run(quiet_busy=True)


def _ollama_download_async() -> None:
    """后台线程流式下载 zip，进度写状态文件（约 1GB，绝不阻塞 HTTP 线程）。"""
    threading.Thread(target=_ollama_download_run, name="ollama-download",
                     daemon=True).start()


# --------------------------------------------------------------- ① 自动探测接管
# 面板启动/状态轮询时静默探测 127.0.0.1:11434：本机已有 Ollama 在跑 → 无感接入；
# 在跑但模型没拉 → 后台自动 pull（只拉一次）；探测失败（没装/没跑）→ 静默退出，
# 降级向量兜底照常工作，绝不弹窗、绝不阻塞、绝不报错打扰用户。
_AUTO_PROBE_STATE = {"pulled": False, "lock": threading.Lock()}


def _ollama_auto_probe() -> None:
    """一次探测接管（探测 + 后台 pull + 写 config）。任何异常吞掉，不留痕也不崩。"""
    if not _AUTO_PROBE_STATE["lock"].acquire(blocking=False):
        return  # 已有探测在飞：不重复，也不排队
    try:
        if not _ollama_serving():
            return  # 没装/没跑：静默退出，降级向量兜底照常
        # 服务在跑但灵枢还没接入 → 接管写配置
        if not _ollama_embed_configured():
            if _OLLAMA_MODEL in _ollama_model_names():
                _ollama_write_embed_cfg()
                return
            # 模型没拉：整个生命周期只自动 pull 一次（避免反复打扰/重复下载）
            if _AUTO_PROBE_STATE["pulled"]:
                return
            _AUTO_PROBE_STATE["pulled"] = True
            if _ollama_pull_model():
                _ollama_write_embed_cfg()
    except Exception:
        pass  # 探测接管是锦上添花：任何失败都静默，降级兜底照常
    finally:
        _AUTO_PROBE_STATE["lock"].release()


def _ollama_auto_probe_async() -> None:
    """后台线程跑探测：绝不阻塞 HTTP 请求（探测失败还会等 2s 网络超时）。"""
    try:
        threading.Thread(target=_ollama_auto_probe,
                         name="ollama-auto-probe", daemon=True).start()
    except Exception as _e:
        brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass


def _ollama_start_serve() -> bool:
    """启动 ollama serve（DETACHED）；端口已被占用（服务已在跑）则直接算成功。"""
    if _ollama_serving():
        return True
    exe = _ollama_exe()
    if exe is None:
        return False
    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：脱离面板进程，面板关了它也不死
    flags = 0x00000008 | 0x00000200
    # LS2-146（v5.92）：面板自启子进程为常驻服务（发射后不管），无 timeout 语义
    subprocess.Popen([str(exe), "serve"], creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, close_fds=True)
    for _ in range(20):    # 最多等 10 秒，轮询 tags 而不是死等固定时间
        if _ollama_serving():
            return True
        time.sleep(0.5)
    return False


def _ollama_pull_model() -> bool:
    """ollama pull nomic-embed-text（首次下载模型可能要几分钟，超时 600s）。
    CREATE_NO_WINDOW：面板进程拉模型不弹黑窗（Windows 控制台程序默认会开窗）。"""
    try:
        exe = _ollama_exe()
        if exe is None:
            return False
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        r = subprocess.run([str(exe), "pull", _OLLAMA_MODEL], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=flags)
        return r.returncode == 0
    except Exception:
        return False


def _ollama_install_async() -> None:
    """后台安装流水线：解压 → 起 serve → 拉模型 → 写 embed 配置 → done。"""
    global _OLLAMA_INSTALL_RUNNING
    try:
        zip_path = _ollama_zip_path()
        if not zip_path.is_file():
            _ollama_state_write("error", detail="zip 不存在，请先下载")
            return
        _ollama_state_write("extracting", detail="解压到程序目录")
        _OLLAMA_INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            _ollama_safe_extractall(zf, _OLLAMA_INSTALL_DIR)
        if _ollama_exe() is None:
            _ollama_state_write("error", detail="解压后找不到 ollama.exe")
            return
        _ollama_state_write("starting", detail="启动 ollama serve")
        if not _ollama_start_serve():
            _ollama_state_write("error", detail="ollama serve 启动失败（进程异常，可稍后手动重试）")
            return
        _ollama_state_write("pulling", detail=f"拉取模型 {_OLLAMA_MODEL}（首次较慢）")
        if not _ollama_pull_model():
            _ollama_state_write("error", detail=f"模型 {_OLLAMA_MODEL} 拉取失败（网络或磁盘问题）")
            return
        # 写 embed 配置：config_set 是扁平键，embed 是嵌套对象，读-改-写整段 config.json
        _ollama_write_embed_cfg()
        _ollama_state_write("done", percent=100, detail="语义召回已就绪")
    except Exception as exc:
        _ollama_state_write("error", detail=f"安装失败：{exc}")
    finally:
        # LS-081: 安装完成或异常后释放在飞锁
        _OLLAMA_INSTALL_RUNNING = False
        _OLLAMA_INSTALL_FLYING.release()


def _api_ollama_status(self, path, data):
    self._json(ollama_status())


def _api_ollama_download(self, path, data):
    try:
        if _ollama_serving():
            # 服务已在跑就不必再折腾 zip：跳到安装/配置阶段
            self._json({"ok": True, "skipped": True, "stage": "serving"})
            return
        if _ollama_zip_path().is_file():
            self._json({"ok": True, "skipped": True, "stage": "downloaded"})
            return
        if _ollama_state_read().get("stage") == "downloading":
            self._json({"ok": True, "skipped": True, "stage": "downloading"})
            return
        threading.Thread(target=_ollama_download_async,
                         name="ollama-download", daemon=True).start()
        self._json({"ok": True, "stage": "downloading"})
    except Exception as exc:
        self._log_write_failure("ollama download", exc, 500)
        self._json({"ok": False, "error": "下载任务启动失败，详情见运行日志"}, 500)


# LS-081（v5.67）：Ollama install 在飞任务保护——重复请求复用状态或返回 409
_OLLAMA_INSTALL_FLYING = threading.Lock()
_OLLAMA_INSTALL_RUNNING = False

def _api_ollama_install(self, path, data):
    global _OLLAMA_INSTALL_RUNNING
    try:
        if not _ollama_zip_path().is_file() and _ollama_exe() is None:
            self._json({"ok": False, "error": "尚未下载 Ollama，请先点「下载安装」"}, 400)
            return
        # LS-081（v5.67）：检查是否已有安装任务在飞，防止多线程写同一安装目录
        if not _OLLAMA_INSTALL_FLYING.acquire(blocking=False):
            self._json({"ok": False, "error": "安装任务已在进行中，请等待完成"}, 409)
            return
        _OLLAMA_INSTALL_RUNNING = True
        threading.Thread(target=_ollama_install_async,
                         name="ollama-install", daemon=True).start()
        self._json({"ok": True, "stage": "extracting"})
    except Exception as exc:
        _OLLAMA_INSTALL_RUNNING = False
        _OLLAMA_INSTALL_FLYING.release()
        self._log_write_failure("ollama install", exc, 500)
        self._json({"ok": False, "error": "安装任务启动失败，详情见运行日志"}, 500)


# POST 分发表：路由 -> Handler 处理方法（参数统一为 handler(self, path, data)）
# 按路由家族分组：首页/记忆写入 → 人格/心智/情绪 → 关联/整理/模式 → 做梦
# → 记忆管理/知识/笔记 → 技能/种子 → 日志 → 面板与拓展商店 → 扩展（Ollama）
_POST_ROUTES = {
        # 首页与记忆写入
        "/api/home/migrate": _api_home_migrate,
        "/api/panel-shortcut": _api_panel_shortcut,
        "/api/panel-icon": _api_panel_icon,
        "/api/remember": _api_remember,
        # 数据页
        "/api/data/backup": _api_data_backup,
        "/api/data/restore": _api_data_restore,
        "/api/data/legacy/purge": _api_data_legacy_purge,
        # 生命周期：面板自退（页面「退出服务」按钮）
        "/api/shutdown": _api_shutdown,
        # 设置页
        "/api/config": _api_config,
        # Owner 白名单管理（设置页「主人白名单」卡片）
        "/api/owners": _api_owners,
        # 人格 / 心智 / 情绪
        "/api/persona": _api_persona_update,
        "/api/persona/changes-viewed": _api_persona_changes_viewed,
        "/api/persona/suggest": _api_persona_suggest,
        "/api/persona/state": _api_persona_state,
        "/api/persona/edit": _api_persona_edit,
        "/api/persona/mind": _api_persona_mind,
        "/api/persona/interview": _api_persona_interview,
        "/api/persona/self": _api_persona_self,
        "/api/persona/rollback": _api_persona_rollback,
        "/api/persona/snapshots/rollback": _api_persona_snapshot_rollback,
        "/api/persona/snapshots/create": _api_persona_snapshot_create,
        # v6.41.71：前端一直用 POST 调、但只写在 GET 分支 → 全部 404 / NameError
        "/api/persona/snapshots/delete": _api_persona_snapshot_delete,
        "/api/persona/snapshots/trim": _api_persona_snapshot_trim,
        "/api/trash": _api_trash,
        "/api/self-check": _api_self_check,
        "/api/persona/self-model": _api_persona_self_model,
        "/api/mind/weigh": _api_mind_weigh,
        "/api/emotion": _api_emotion,
        # 关联 / 整理 / 模式
        "/api/link": _api_link,
        "/api/daily": _api_daily,
        "/api/evolve": _api_evolve,
        "/api/mode": _api_mode,
        "/api/conflicts/resolve": _api_conflict_resolve,
        # 做梦
        "/api/dream": _api_dream,
        "/api/dream/auto": _api_dream_auto,
        "/api/dream/instruction": _api_dream_instruction,
        "/api/dream/apply": _api_dream_apply,
        "/api/dream/draft": _api_dream_draft,
        "/api/dream/verify/done": _api_dream_verify_done,
        # 记忆管理 / 知识 / 笔记
        "/api/memory": _api_memory_edit,
        "/api/forget": _api_forget,
        "/api/diagnostics/fix-links": _api_diag_fix_links,
        "/api/memory/dust": _api_memory_dust,
        "/api/memory/purge": _api_memory_purge,
        "/api/memory/review": _api_memory_review,
        "/api/memory/bulk": _api_memory_bulk,
        "/api/memory/boost": _api_memory_boost,
        "/api/memory/rebuild-embeds": _api_memory_rebuild_embeds,
        "/api/knowledge": _api_knowledge,
        "/api/note": _api_note,
        # 技能 / 种子
        "/api/skill": _api_skill,
        "/api/skill/self-review": _api_skill_self_review,
        "/api/skill/dsh-repair": _api_skill_dsh_repair,
        "/api/skill/dsh-force-update": _api_skill_dsh_force_update,
        "/api/seed": _api_seed,
        # 日志
        "/api/logs": _api_logs_post,
        # 面板与拓展商店
        "/api/pair/pin-new": _api_pair_pin_new,
        "/api/pair/ticket": _api_pair_ticket,
        "/api/pair/revoke": _api_pair_revoke,
        "/api/panels": _api_panels,
        "/api/panels/cloud": _api_panels_cloud,
        "/api/panels/scaffold": _api_panels_scaffold,
        "/api/extensions": _api_extensions,
        # 扩展：Ollama 一键下载/安装（下载 URL 固定在服务端，不接受外部传入）
        "/api/extensions/ollama/status": _api_ollama_status,
        "/api/extensions/ollama/download": _api_ollama_download,
        "/api/extensions/ollama/install": _api_ollama_install,
        "/api/extensions/ollama/enable": _api_ollama_enable,
        "/api/extensions/ollama/setup": _api_ollama_setup,
}


def _startup_update_check() -> None:
    """服务启动时后台检测一次更新并写入缓存（失败静默，不影响面板启动）。

    浏览器刷新面板只读这份缓存，绝不联网——只有重启面板服务才会真正
    拉远程源检测最新版本。
    """
    def _job():
        import traceback
        try:
            # auto=False 才能真正走 _update_check_live 联网检测并写缓存；
            # auto=True 只在读缓存模式，会被 early-return 拦截
            growth.update_check("lingshu", force_pull=True, auto=False)
        except Exception:
            try:
                brain.log_event("panel", "启动时更新检测失败", level="warn",
                                trace=traceback.format_exc()[-500:])
            except Exception as _e:
                brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    threading.Thread(target=_job, name="startup-update-check", daemon=True).start()


class _ExclusiveServer(ThreadingHTTPServer):
    """禁止端口复用。

    Python 的 HTTPServer 默认 `allow_reuse_address = True` → 它会设 SO_REUSEADDR，
    而 **Windows 上 SO_REUSEADDR 的语义是"允许抢占已占用端口"**（Unix 是"允许
    TIME_WAIT 上重绑"，完全不同）。实测后果：连点两次快捷方式 → 两个独立面板
    **同时监听同一端口**，请求随机落到其中一个，两个进程都常驻不退。

    置 False 后第二次 bind 直接 EADDRINUSE，启动器据此判定"已有实例"并静默退出。
    """

    allow_reuse_address = False


def _detach_from_code_dir() -> None:
    """把面板进程的工作目录从「技能目录」搬到「数据目录」（v6.42 P0）。

    为什么必须搬：面板是常驻进程（launcher 用 DETACHED 起、空闲自退），
    Windows 会把「当前工作目录」算作对该目录的占用。cwd 停在技能目录时，
    卸载/更新/删除技能目录一律报「正由另一进程使用」，重启 DSH 也没用——
    面板不随 DSH 退出，而任务管理器里它的名字只有 python.exe，看不出来。

    搬之前先把原 cwd 记进环境变量：会话定位（app_context.find_session）靠
    "当前工作目录"认工作区，chdir 之后若不补偿，水位会找不到会话、
    退化成全局取样。所以这一步不能省。
    """
    if not os.environ.get("LINGSHU_STARTUP_CWD"):
        try:
            os.environ["LINGSHU_STARTUP_CWD"] = os.getcwd()
        except OSError:
            pass
    try:
        target = str(brain.HOME)
        if os.path.isdir(target):
            os.chdir(target)
    except OSError:
        pass


def serve(port: int = 8765, open_browser: bool = True) -> None:
    brain.ensure_home()
    _detach_from_code_dir()
    brain._resolve_readonly(False)   # 面板也要探测只读：数据目录不可写时 POST 写接口返回 403
    _startup_update_check()
    # ① 自动探测接管（启动即探一次，后台线程、失败静默）：本机已有 Ollama 在跑
    # → 无感接入 embed 配置；模型没拉 → 后台自动 pull（整个生命周期只一次）。
    _ollama_auto_probe_async()
    try:
        # v6.33.15：默认只听回环（行为不变）。显式开 panel_lan 且配了固定
        # panel_token 才绑 0.0.0.0 —— 手机才能从同一 Wi-Fi 访问。
        _host = "127.0.0.1"
        if _lan_mode():
            if _lan_token_ok():
                _host = "0.0.0.0"
                print(f"[面板] 局域网模式已开（0.0.0.0:{port}）——"
                      f"手机可访问：{' / '.join(lan_addresses(port)) or '未检测到局域网地址'}")
            else:
                # 拒绝开局域网而不是悄悄放行：没有固定 token 时同一 Wi-Fi 下
                # 任何人都能读走整库记忆。
                print("[面板] 已忽略 panel_lan：未配置 panel_token。"
                      "局域网模式必须配固定 token，否则等同把记忆库公开在同一网络。",
                      file=sys.stderr)
        httpd = _ExclusiveServer((_host, port), Handler)
    except OSError as exc:
        # 启动器（panel_launcher）会先探测再启动，竞态下这里的"端口被占"是**预期**的
        # ——它拿到 EADDRINUSE 后会重试探、发现是同伴就静默退出。所以由它设
        # LINGSHU_QUIET_PORT=1 把这条压掉，避免往日志里写假警报。
        if os.environ.get("LINGSHU_QUIET_PORT", "").strip() not in ("1", "true", "yes"):
            print(f"[错误] 端口 {port} 被占用或不可用：{exc}", file=sys.stderr)
            print("换一个端口试试：python scripts/panel_server.py --port 8766",
                  file=sys.stderr)
        raise SystemExit(1) from exc
    httpd.daemon_threads = True   # 退出时不等挂住的请求线程，防止 Ctrl+C 后进程残留
    # v6.41.58：写 PID 文件，供 `brain.py panel-restart` 精确定位本进程。
    # 没有它就只能靠端口猜进程，容易误杀（同一个 python.exe 可能在跑别的东西）。
    try:
        import panel_control as _pc
        _pc.write_pid(os.getpid(), int(port))
    except Exception:
        pass
    url = f"http://127.0.0.1:{port}"
    print(f"灵枢 · 记忆面板：{url}")
    print(f"记忆库：{brain.HOME}")
    print("Ctrl+C 停止")

    # 空闲自退（借 Jupyter shutdown_no_activity_timeout 的思路）：
    # 页面每 30 秒发一次 /api/ping 保活；用户关掉网页后心跳停，
    # 超过 panel_idle_minutes（默认 30，0=永不退）没任何请求就优雅退出——
    # 这样"关了网页服务还在后台跑"的问题就不存在了。
    def _idle_watch():
        idle = _idle_minutes()
        if idle <= 0:
            return
        limit = idle * 60
        while True:
            time.sleep(10)
            idle_for = time.time() - _LAST_ACTIVITY[0]
            # 还有标签页挂着长轮询 → 页面明明开着，绝不退（防定时器节流误杀）
            if _OPEN_ALIVE[0] > 0:
                continue
            if idle_for > limit:
                try:
                    brain.log_event(
                        "panel", f"面板空闲 {int(idle_for // 60)} 分钟（>{idle}），自动退出")
                except Exception as _e:
                    brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
                print(f"\n空闲 {int(idle_for // 60)} 分钟，自动退出")
                try:
                    httpd.shutdown()
                except Exception as _e:
                    brain.log_event("panel_server", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    pass
                return

    threading.Thread(target=_idle_watch, name="panel-idle", daemon=True).start()
    # 2026-12-31：灵枢 ↔ 肥鱼（dsh-fish-soul）实时同步线程。默认开（配置项
    # fish_soul_sync=0/false 可关）。每 fish_soul_sync_interval 秒跑一轮双向增量同步，
    # 让灵枢的长期记忆实时进入肥鱼的共享灵魂层、肥鱼聊出的记忆实时回流灵枢。
    def _fish_soul_sync_loop():
        try:
            cfg = brain.load_config()
            on = cfg.get("fish_soul_sync", True)
            if str(on).lower() in ("0", "false", "no", "off"):
                return
            try:
                interval = float(cfg.get("fish_soul_sync_interval", 30) or 30)
            except (TypeError, ValueError):
                interval = 30.0
            interval = max(10.0, min(600.0, interval))
        except Exception:
            interval = 30.0
        import fish_soul_sync as _fss
        time.sleep(5)   # 等面板起来
        while True:
            try:
                r = _fss.sync_once()
                _p = (r.get("push") or {}).get("pushed", 0)
                _l = (r.get("pull") or {}).get("pulled", 0)
                if _p or _l:
                    try:
                        brain.log_event("fish-soul-sync", f"实时同步：推 {_p} / 拉 {_l}")
                    except Exception:
                        pass
            except Exception as _e:  # noqa: BLE001
                try:
                    brain.log_event("fish-soul-sync", f"同步异常（继续）：{_e}", level="warn")
                except Exception:
                    pass
            time.sleep(interval)

    threading.Thread(target=_fish_soul_sync_loop, name="fish-soul-sync", daemon=True).start()
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()


def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows 控制台（cp1252/cp936）编不了中文就崩。

    CI 的 windows-latest stdout 是 cp1252：脚本一 print 中文就 UnicodeEncodeError
    直接退出（实测 sync_engine.py / make_checksums.py 都因此挂过，Ubuntu 同期正常）。
    这不是业务 bug，是"中文输出 + 非 UTF-8 控制台"的必然结果。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        fn = getattr(stream, "reconfigure", None)
        if callable(fn):
            try:
                fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        try:
            import io
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                setattr(sys, name,
                        io.TextIOWrapper(buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:  # noqa: BLE001
            pass


def _clear_pid_on_exit() -> None:
    try:
        import panel_control as _pc
        _pc.clear_pid()
    except Exception:
        pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    import atexit as _atexit
    _atexit.register(_clear_pid_on_exit)
    import argparse
    ap = argparse.ArgumentParser()
    # 端口优先取 config.json 的 panel_port（设置页可改），再退回 8765。
    # 原来 default 硬编码 8765，设置页改 panel_port 完全无效——是个假开关。
    ap.add_argument("--port", type=int, default=None,
                    help="监听端口；缺省读 config.json 的 panel_port，再退回 8765")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--home", help="测试用：指定数据目录（透传给 brain，不影响正式数据）")
    a = ap.parse_args()
    if a.home:
        brain._override_home(["--home", a.home])
    port = a.port
    if port is None:
        try:
            port = int(brain.load_config().get("panel_port") or 8765)
        except Exception:
            port = 8765
        if not (1 <= port <= 65535):
            port = 8765
    serve(port, not a.no_browser)
