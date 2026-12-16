# -*- coding: utf-8 -*-
"""可选 embedding / 降级向量（v3.39 从 core.py 拆出）。

零依赖铁律：配了 embed.url（或环境变量 LINGSHU_EMBED_URL）才启用真嵌入；
未配置/不可达时自动退回 fallback_embed.py 的纯 stdlib hash 向量；兜底也关掉
才返回 None，调用方按"无 Dense 能力"降级。网络调用全走标准库 urllib，
任何超时/异常一律静默返回 None，绝不阻断主链路。

依赖约定（与 mem_dialogue.py 一致）：
  - 可变全局（HOME / config / 日志 / 熔断状态）一律走 `core.*` 模块属性，
    不 `from core import xxx` 复制值——core 会 rebind HOME，复制出来的是快照；
  - 熔断状态 _EMBED_DOWN_UNTIL 留在 core：insights 面板与测试都按
    core._EMBED_DOWN_UNTIL 直接读写，必须共享同一份进程内状态；
  - `import core` 延迟到函数调用时（`_core()`），因为 core.py 末尾会
    `from mem_embed import *`——导入期不触碰 core，杜绝循环导入。
"""
from __future__ import annotations

import json
import os
import time

# star-import 导出面：core.py 末尾 `from mem_embed import *` 依赖它。
# 下划线开头的 _embed_cfg 必须显式列出，否则 star-import 不会带过去
# （memory.py / cli.py 等模块 `from core import *` 后要直接调 _embed_cfg()）。
__all__ = ["_embed_cfg", "fallback_encode_cached", "embed_texts"]

_core_mod = None


def _core():
    """延迟拿 core 模块（首次调用后缓存）：避免导入期循环，同时始终读活值。"""
    global _core_mod
    m = _core_mod
    if m is None:
        import core
        m = _core_mod = core
    return m


def _embed_cfg() -> dict | None:
    """读 embed 配置；url 空白（未配置）返回 None。"""
    url = os.environ.get("LINGSHU_EMBED_URL", "").strip()
    try:
        cfg = _core().load_config().get("embed") or {}
    except Exception:
        cfg = {}
    if not url:
        url = str(cfg.get("url") or "").strip()
    if not url:
        return None
    return {
        "url": url,
        "model": str(cfg.get("model") or "nomic-embed-text"),
        "timeout_sec": float(cfg.get("timeout_sec") or 8),
        "max_chars": int(cfg.get("max_chars") or 3000),
        "batch_size": int(cfg.get("batch_size") or 8),
    }


# fallback_embed.encode 的进程内 LRU 缓存（查询/旧记忆在线编码时避免重复 hash）
_FB_EMBED_CACHE: dict = {}
_FB_EMBED_CACHE_MAX = 2000


def fallback_encode_cached(text: str, dims: int) -> list | None:
    """fallback_embed.encode 的进程内 LRU 缓存（查询/旧记忆在线编码时避免重复 hash）。
    任何异常返回 None，不炸。

    v6.41.9（LS3-241）：**这个开关原来是空转的**。
    `embed.fallback.enabled` 在面板上能关，但本函数一直无条件走降级向量——
    也就是"调了没用"。现在真的读它：关掉就返回 None，调用方按"无向量"处理。
    """
    global _FB_EMBED_CACHE
    try:
        # 开关（默认开）。读配置失败按"开"处理（fail-open，别让配置坏掉就丢功能）
        # 注意：不能走 _embed_cfg()——那个函数在**没配 url 时直接返回 None**
        # （它的语义是"嵌入服务配置"，不是"全部 embed 配置"），
        # 而这里要读的是同一层里的 fallback.enabled。第一版就是这样写错的：
        # 没配 Ollama 时 _embed_cfg() 返回 None → {} → 开关被当成"未设置"→ 永远放行。
        try:
            _raw = _core().load_config().get("embed") or {}
            _fb = _raw.get("fallback") or {}
            if isinstance(_fb, dict) and _fb.get("enabled") is False:
                return None
        except Exception:
            pass
        key = (dims, str(text or ""))
        hit = _FB_EMBED_CACHE.get(key)
        if hit is not None:
            return hit
        import fallback_embed
        v = fallback_embed.encode(text, dims)
        if v is not None:
            if len(_FB_EMBED_CACHE) >= _FB_EMBED_CACHE_MAX:
                _FB_EMBED_CACHE.clear()   # 简单粗暴防膨胀；缓存命中是纯优化，丢了不伤正确性
            _FB_EMBED_CACHE[key] = v
        return v
    except Exception:
        return None


# v3.95（P9 #65）：冷却状态**持久化到磁盘**。原来 core._EMBED_DOWN_UNTIL 只是
# 模块全局，而 brain.py 每次调用都是新进程 → 抑制永远只在本次进程内生效。
# 后果：Ollama 没开/挂了时，每一次 recall/prior 都要白等满 embed.timeout_sec
# （默认 30s）才降级。写盘后新进程也能直接走降级向量。
_EMBED_STATE_FILE = "_embed_state.json"


def _down_until_path():
    try:
        return _core().HOME / _EMBED_STATE_FILE   # core 是惰性获取的模块，不能直接引用
    except Exception:
        return None


def _load_down_until() -> float:
    try:
        p = _down_until_path()
        if p is None or not p.is_file():
            return 0.0
        return float((json.loads(p.read_text(encoding="utf-8")) or {}).get("down_until") or 0)
    except Exception:
        return 0.0


def _save_down_until(ts: float) -> None:
    try:
        p = _down_until_path()
        if p is None:
            return
        if ts <= 0:
            p.unlink(missing_ok=True)          # 恢复成功：清掉冷却标记
        else:
            from core import atomic_json
            atomic_json(p, {"down_until": float(ts)})
    except Exception:
        pass                                    # 状态落盘失败不能影响嵌入主链路


# ---------------------------------------------------------------- v6.42 缓存与批量
#
# 两个实测出来的浪费：
#   ① 同一段文本被反复嵌入（rebuild 重算、召回重试、多轮 recall 区间重叠），
#      而 Ollama 冷加载一次是 10 秒量级——每次都白付一遍网络与加载成本；
#   ② 所谓 batch_size 其实没生效：下面一直是**逐条** POST /api/embeddings，
#      N 条就 N 次往返。Ollama 的 /api/embed 支持 input:[...] 一次拿回整批。
#
# 两者都不改变降级语义：缓存只是"少发请求"，批量失败就回退逐条，
# 逐条也失败才走外层冷却 + fallback_embed，跟原来一模一样。

_EMBED_CACHE: dict = {}
_EMBED_CACHE_MAX = 1024


def _cache_get(cfg: dict, text: str):
    return _EMBED_CACHE.get((cfg.get("url"), cfg.get("model"), text))


def _cache_put(cfg: dict, text: str, vec: list) -> None:
    if len(_EMBED_CACHE) >= _EMBED_CACHE_MAX:
        # 嵌入缓存不需要精确 LRU：按插入顺序淘汰四分之一，够用且 O(1) 摊还。
        for k in list(_EMBED_CACHE)[: _EMBED_CACHE_MAX // 4]:
            _EMBED_CACHE.pop(k, None)
    _EMBED_CACHE[(cfg.get("url"), cfg.get("model"), text)] = vec


def _batch_endpoint(url: str) -> str | None:
    """把 Ollama 的单条端点换成批量端点；不认识的形态返回 None（不猜）。

    /api/embeddings 一次只吃一条 prompt；/api/embed（Ollama 0.4+）接受
    input:[...] 并返回 embeddings:[[...],...]。用户也可能配了第三方服务，
    那种 URL 不匹配就一律走原逐条路径，绝不改写。
    """
    return url.replace("/api/embeddings", "/api/embed") if "/api/embeddings" in url else None


def _finite_vec(vec) -> list | None:
    """结构校验 + 逐元素有限性校验；不合格返回 None。

    LS-043（v5.66）的教训：NaN/Infinity 一旦写进记忆或参与排序，
    相似度会全线污染，且事后极难定位。所以宁可整批降级也不收。
    """
    if not isinstance(vec, list) or not vec:
        return None
    try:
        out = [float(x) for x in vec]
    except (TypeError, ValueError):
        return None
    import math as _math
    return out if all(_math.isfinite(x) for x in out) else None


def embed_texts(texts: list) -> list | None:
    """批量生成 embedding（Ollama /api/embeddings）。

    返回与 texts 等长的 list[list[float]]；未配置/超时/异常/返回结构不符
    一律静默返回 None——调用方按"无 Dense 能力"降级，不做半吊子混合。
    """
    core = _core()
    cfg = _embed_cfg()
    if not texts:
        return None
    # 冷却期：上次连不上远端，这次直接走兜底，不再等满 timeout 也不重复告警
    # 冷却判定：**每个进程只在首次判断时读一次磁盘**，之后以内存为准。
    # 这样既能跨进程继承冷却（新进程读到磁盘上的未来时间），又允许"把内存置 0
    # 当作已过期"的显式重置生效（测试/排障会这么做）。
    if not getattr(core, "_EMBED_STATE_LOADED", False):
        try:
            core._EMBED_DOWN_UNTIL = max(float(getattr(core, "_EMBED_DOWN_UNTIL", 0.0) or 0.0),
                                         _load_down_until())
        except Exception as _e:
            # LS3-245：本模块不做 `from core import *`，没有 log_event 这个名字——
            # 裸调会在异常分支里再抛 NameError。统一走 core.log_event。
            core.log_event("mem_embed", f"静默异常: {_e}", level="warn")
        core._EMBED_STATE_LOADED = True
    if cfg and time.time() < float(getattr(core, "_EMBED_DOWN_UNTIL", 0.0) or 0.0):
        cfg = None
    # 未配置真嵌入服务时，先看降级向量兜底能不能接管（embed.fallback 默认开）；
    # 兜底也关了才真正返回 None（调用方按"无 Dense 能力"降级）。
    if not cfg:
        try:
            import fallback_embed
            fb = fallback_embed.cfg()
        except Exception:
            fb = None
        if not fb:
            return None
        out = []
        for t in texts:
            v = fallback_encode_cached(str(t or "")[:3000], fb["dims"])
            if v is None:
                return None    # 批量里有空文本等坏输入：整体按"无向量"处理
            out.append(v)
        return out
    import urllib.request  # 标准库，延迟 import：不用 Dense 时不付加载成本
    enc = [str(t or "")[: cfg["max_chars"]] for t in texts]
    # 先吃缓存：命中的条目根本不产生网络请求。
    out: list = [None] * len(enc)
    missing: list = []
    for i, t in enumerate(enc):
        hit = _cache_get(cfg, t)
        if hit is not None:
            out[i] = hit
        else:
            missing.append(i)
    if not missing:
        return out
    todo = [enc[i] for i in missing]

    def _post(url: str, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=cfg["timeout_sec"]) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        vecs: list | None = None
        # ① 批量端点：一次 HTTP 拿回整批。只在确实是 Ollama 形态、且不止一条时尝试——
        #    单条走批量的收益为零，多一次失败分支不值得。
        _b = _batch_endpoint(cfg["url"])
        if _b and len(todo) > 1:
            try:
                data = _post(_b, {"model": cfg["model"], "input": todo})
                got = data.get("embeddings")
                if isinstance(got, list) and len(got) == len(todo):
                    _tmp = [_finite_vec(v) for v in got]
                    if all(v is not None for v in _tmp):
                        vecs = _tmp
            except Exception:            # 批量端点不支持/版本老 → 回退逐条，不算冷却
                vecs = None              # 不打日志：老 Ollama 每次都会命中这里，属预期
        # ② 回退：逐条单条端点（老 Ollama，或用户配的第三方实现）。
        if vecs is None:
            _tmp2 = []
            for t in todo:
                data = _post(cfg["url"], {"model": cfg["model"], "prompt": t})
                v = _finite_vec(data.get("embedding"))
                if v is None:
                    core.log_event("embed", "embedding 返回空/NaN/Infinity 向量，已拒绝", level="warn")
                    return None
                _tmp2.append(v)
            vecs = _tmp2
        for i, v in zip(missing, vecs):
            out[i] = v
            _cache_put(cfg, enc[i], v)
        core._EMBED_DOWN_UNTIL = 0.0
        _save_down_until(0)
        return out
    except Exception as exc:
        _cd = 300.0
        try:
            _cd = max(30.0, float((cfg or {}).get("fail_cooldown_sec") or 300))
        except Exception as _e:
            core.log_event("mem_embed", f"静默异常: {_e}", level="warn")
        core._EMBED_DOWN_UNTIL = time.time() + _cd
        _save_down_until(core._EMBED_DOWN_UNTIL)
        # v6.41.0：告警降噪。
        # 背景：本机从没部署 Ollama（用户 2026-12-15 已把它的开机自启也关了），
        # 而 `embed.url` 还留着 http://localhost:11434/api/embeddings 的历史配置，
        # 于是每次召回都连一次、失败、再记一条 warn —— 日志里 "embedding 调用失败"
        # 反复刷，看着像系统坏了，其实「零依赖铁律」下本来就走 fallback_embed，
        # 一切正常。判断依据：
        #   ① 连接类错误（拒绝连接/超时/NameError）
        #   ② 且 fallback 已开启
        # 两条同时成立就只记 debug —— 那是预期行为，不是故障。
        # 真嵌入配好了又临时挂掉（比如 Ollama 起了但模型没拉）仍走 warn，不丢信号。
        _err_txt = f"{type(exc).__name__}: {exc}"
        _conn_err = any(k in _err_txt for k in (
            "10061", "Connection refused", "actively refused", "timed out",
            "URLError", "urlopen error", "Name or service not known",
            "No route to host", "NewConnectionError"))
        _fb_on = False
        try:
            import fallback_embed as _fb_mod
            _fb_on = bool(_fb_mod.cfg())
        except Exception:
            _fb_on = False
        if _conn_err and _fb_on:
            # 预期降级：**完全不写日志**。
            # 查证：core.log_event 不按 level 过滤（源码里没有任何 level 门槛），
            # 所以写 debug 也会照样落盘、照样刷屏 —— 只能不写。
            # 改为进程内只记一次（全局标记），够排查用，又不污染日志。
            global _EMBED_DEGRADED_NOTICED
            try:
                _EMBED_DEGRADED_NOTICED
            except NameError:
                _EMBED_DEGRADED_NOTICED = False
            if not _EMBED_DEGRADED_NOTICED:
                _EMBED_DEGRADED_NOTICED = True
                core.log_event(
                    "embed",
                    "真嵌入不可达且 fallback 已开 —— 后续这类失败不再重复记录"
                    "（零依赖铁律下属预期行为；要恢复语义嵌入请配 config embed.url）",
                    level="info")
        else:
            core.log_event("embed",
                           f"embedding 调用失败，{int(_cd)} 秒内不再重试，先走降级向量：{exc}",
                           level="warn")
    # 降级兜底：真嵌入不可用（未配置/不可达）时用纯 stdlib hash 嵌入接管
    # （config embed.fallback.enabled 默认开）。批量语义：返回等长列表。
    try:
        import fallback_embed  # 同目录模块，零依赖
        fb = fallback_embed.cfg()
        if fb:
            out = []
            for t in texts:
                v = fallback_encode_cached(str(t or "")[:3000], fb["dims"])
                if v is None:
                    return None    # 批量里有空文本等坏输入：整体按"无向量"处理
                out.append(v)
            return out
    except Exception as _e:
        core.log_event("mem_embed", f"静默异常: {_e}", level="warn")
    return None
