# -*- coding: utf-8 -*-
"""召回与联想图（v6.32.8 从 memory.py 拆出，LS3-191 第 2b 步）。

搬移来源：`recall`（840 行）与 `assoc_graph`（590 行），两个函数都在本模块。

依赖约定：与 mem_inject.py 相同——函数体内对 memory.py 其余名字的引用靠
**函数开头注入的局部别名** `name = _dep("name")` 解决；`_g` 先查 memory、
再查 brain（`EMOTIONS` / `load_persona` 这类在 persona/emotion 模块，
只有 brain 的合并命名空间上才有）。

memory.py 末尾 `from mem_recall import *` 回灌，保留 `memory.recall` /
`memory.assoc_graph` 调用面（面板、CLI、测试全都按这两个名字调）。
"""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

from core import *  # noqa: F401,F403


# 2026-12-31：封存原文（verbatim）在召回里的乘性降权系数。v6.41.92 引入时是 0.65，
# 但实测 QA 回归（expect 是原文片段、源 15/16 是 verbatim）从 10% 掉到 3.6%——
# 说明 0.65 压太狠，把"用户问原话/细节"这类正当召回也压没了。调成 0.85：
# 仍让结论型记忆在同等相关时略微优先，但原文不再被踢出结果。
_VERBATIM_PENALTY = 0.85


def explain_exclusions(query: str, k: int = 8) -> list:
    """借鉴 fish-soul 的 excludedMemories：告诉用户「这句话为什么想不起来某条记忆」。

    返回最多 20 条**与 query 词面沾边、但没进 recall 结果**的记忆，各带一个原因：
    封存未命中/已失效/被取代/冻结/淡忘层/纯聚合条目/低于阈值。给「记忆调试器」用。
    纯只读，不改任何状态。
    """
    try:
        got = {m.get("id") for m, _, _ in recall(query, k=k, strengthen=False)}
    except Exception:
        got = set()
    out = []
    try:
        all_recs = _dep("load_all")()
    except Exception:
        return []
    try:
        q_terms = _dep("terms")(query)
    except Exception:
        q_terms = []
    try:
        now = _dep("now_ts")()
    except Exception:
        now = 0
    for m in all_recs:
        if not isinstance(m, dict) or m.get("id") in got:
            continue
        text = str(m.get("text") or "")
        hay = (text + " " + " ".join(str(x) for x in (m.get("tags") or []))).lower()
        if q_terms and not any(t in hay for t in q_terms):
            continue
        why = None
        if m.get("layer") == "dust":
            why = "在淡忘层（细节已模糊，recall 默认不查，用 --include-dust）"
        elif m.get("frozen"):
            why = "被冻结了（不参与召回）"
        elif m.get("superseded_by"):
            why = "被新的说法取代了（想翻旧账用 --history）"
        elif m.get("valid_to"):
            try:
                if float(m.get("valid_to")) <= now:
                    why = "已失效（valid_to 已过；查旧事实用 --history）"
            except (TypeError, ValueError):
                pass
        if why is None:
            try:
                if _dep("_is_dream_aggregate")(text):
                    why = "机械聚合条目（派生视图，不参与召回）"
            except Exception:
                pass
        if why is None:
            why = "词面沾边但相关度低于阈值（排在 top-k 之外）"
        out.append({"id": m.get("id"), "kind": m.get("kind"),
                    "layer": m.get("layer"), "why": why,
                    "text": text[:80]})
        if len(out) >= 20:
            break
    return out


def _dep(name):
    """调用期取名字：先 memory，再 brain（拆分后全量名字在 brain 上）。

    取名 _dep 而不是 _g：函数体内本来就有局部变量叫 `_g`（`_g = _slurp_json(...)`
    这类），同名会让 _g 变成局部名 → UnboundLocalError（实测踩过）。
    """
    import memory
    if hasattr(memory, name):
        return getattr(memory, name)
    import brain
    return getattr(brain, name)


__all__ = ["recall", "assoc_graph"]

def recall(query: str, k: int = 8, layers: tuple = ("cortex", "hippo"),
           strengthen: bool = True, include_dust: bool = False,
           include_archive: bool = False,
           channel: str | None = None, group_id: str | None = None,
           user: str | None = None,
           target_user: str | None = None, asker: str | None = None,
           project: str | None = None, agent_id: str | None = None,
           mode: str = "auto", with_evidence: bool = False, _archive_pass: int = 0,
           since: float | None = None, until: float | None = None,
           history: bool = False) -> list:
    # 依赖转发（v6.32.8 拆分）：调用期解析，函数体未改动。
    DAY = _dep("DAY")
    DEFAULT_STABILITY = _dep("DEFAULT_STABILITY")
    GRAPH_GENERIC_RATIO = _dep("GRAPH_GENERIC_RATIO")
    GRAPH_MAX_DEGREE = _dep("GRAPH_MAX_DEGREE")
    HOME = _dep("HOME")
    HOUR = _dep("HOUR")
    MAX_STABILITY = _dep("MAX_STABILITY")
    PrivacyDenied = _dep("PrivacyDenied")
    READONLY = _dep("READONLY")
    STRENGTHEN_GAIN_FIRST = _dep("STRENGTHEN_GAIN_FIRST")
    STRENGTHEN_GAIN_LINKED = _dep("STRENGTHEN_GAIN_LINKED")
    STRENGTHEN_GAIN_REPEAT = _dep("STRENGTHEN_GAIN_REPEAT")
    STRENGTHEN_MULT_MAX = _dep("STRENGTHEN_MULT_MAX")
    _assoc_file = _dep("_assoc_file")
    _branch_memory_on = _dep("_branch_memory_on")
    _cfg_num = _dep("_cfg_num")
    _channel_visible = _dep("_channel_visible")
    _consented = _dep("_consented")
    _dense_recall = _dep("_dense_recall")
    _emo_boost_of = _dep("_emo_boost_of")
    _expand_query_terms = _dep("_expand_query_terms")
    _git_branch = _dep("_git_branch")
    _hay = _dep("_hay")
    _locked = _dep("_locked")
    _memory_polarity = _dep("_memory_polarity")
    _num = _dep("_num")
    _polarity_of = _dep("_polarity_of")
    _slurp_json = _dep("_slurp_json")
    _strengthen_write = _dep("_strengthen_write")
    actr_base_level = _dep("actr_base_level")
    build_idf = _dep("build_idf")
    dereference = _dep("dereference")
    ensure_home = _dep("ensure_home")
    heuristic_gist = _dep("heuristic_gist")
    is_second_order = _dep("is_second_order")
    jaccard = _dep("jaccard")
    json = _dep("json")
    load_all = _dep("load_all")
    load_archive = _dep("load_archive")
    load_assoc = _dep("load_assoc")
    load_config = _dep("load_config")
    log_event = _dep("log_event")
    mood_now = _dep("mood_now")
    now_ts = _dep("now_ts")
    relevance = _dep("relevance")
    rerank_docs = _dep("rerank_docs")
    retention = _dep("retention")
    terms = _dep("terms")
    EMOTIONS = _dep("EMOTIONS")
    _emotion_coord = _dep("_emotion_coord")
    desire_nudge = _dep("desire_nudge")
    load_persona = _dep("load_persona")

    """模糊回忆：相关度 + 近期性 + 重要性 + 联想扩散。返回 [(record, score, parts), ...]

    with_evidence=True（#46 Memex 解引用）：命中带 evidence_ids 指针的记忆（做梦合并/
    蒸馏产物）时，自动取回最多 2 条证据原文，作为 parts["evidence"] 列表附上
    （每条含 id/text，text 截 300 字）。默认 False——注入 prompt 的常规召回保持轻量；
    需要"追原文"的深度整理场景显式开启，或用 dereference(memory_id) 单条按需取。

    mode 三种显式召回模式（#27）：
      * "fast"：只用词面/实体索引匹配——不调 embedding（dense）、不做 rerank 精排、
        不做关联扩散。低延迟，适合高频轻查询。
      * "deep"：词面 + 向量 + 关联扩散 + rerank + 冲突提示，全量手段，
        适合重要回忆/做梦整理。
      * "auto"（默认）：按查询长度/词面命中数自适应——查询短且词面已有足够命中
        走 fast，否则走 deep。等价于旧版的"能省则省"意图。
    实际生效的模式附在每个结果的 parts["mode"] 里，方便调用方/前端透传展示。

    channel/group_id/user 任一给出即进入通道上下文：
      只召回「同群记忆 + 全局记忆 + 该用户自己的记忆」，其他群不可见；
      全部缺省（本机 CLI/面板）保持原行为——所有记忆都可召回。

    隐私保护（可选，向后兼容：target_user/asker 缺省即不启用）：
      target_user = 「查关于某人的记忆」的目标；asker = 发起查询的人。
        * asker == target_user        → 本人可查自己的全部记忆；
        * 目标 _consented(target_user) → 已授权对外分享，放行；
        * 其余一律拒绝 → 返回 PrivacyDenied 异常。
      注意：owner/admin 豁免只适用于系统级命令（forget/dream/backup 等），
      对隐私查询刻意不豁免——主人能删库，但不能替群友决定「我的记忆给谁看」。
      群级记忆（有 group 无 user）属于群公共话题，不受此规则影响。
    """
    if target_user:
        # asker 缺失 ≠ 本人：无身份的调用一律按"第三人"处理，
        # 不能因为拿不到身份就静默放行私密记忆（fail closed）。
        a = str(asker).strip() if asker is not None else ""
        if a != str(target_user).strip() and not _consented(target_user, group_id):
            raise PrivacyDenied(target_user)
    ensure_home()
    cfg = load_config()
    w = cfg["weights"]
    if mode not in ("fast", "deep", "auto"):
        raise ValueError(f"recall mode 只能是 fast/deep/auto，收到：{mode!r}")
    records = [m for m in load_all() if m.get("id") and (m.get("layer") in layers or (include_dust and m.get("layer") == "dust"))]
    # 被取代的记忆默认跳过：观念已更新，回忆里只出现新说法；
    # 需要"翻旧账"时走 show 单条查，沿 superseded_by 链还能回溯到旧观念。
    # LS3-264（M2）：`history=True` 是"翻旧账"开关，必须同时放过 superseded_by 与
    # valid_to 两个维度——旧实现只放过 valid_to，于是"被取代"的旧值在 history 里
    # 也看不到，与 M2「改口后旧值仍可追溯」的约定不符。
    if not history:
        records = [m for m in records if not m.get("superseded_by")]
    # v6.40.1（MQ-002）：时间有效性过滤——**默认只看"当前还算数"的事实**。
    # 与上面的 superseded_by 互补而不是重复：
    #   · superseded_by 回答"被谁取代了"（关系）
    #   · valid_to      回答"从什么时候起不算数了"（时间边界）
    # 只有后者才能回答"他上个月叫什么"——需要的是**时间点**，不是一个指针。
    # 旧记录没有这两个字段（实测 484/484）：缺少按 created 兜底，
    # 等于"一直有效"，行为与改动前一致，不会误伤历史数据。
    # history=True 时不过滤，用于翻旧账（面板/CLI 的 --history）。
    _now_v = now_ts()

    def _still_valid(m: dict) -> bool:
        """LS3-264（M2）：`valid_to` 已到 → 不再参与常规召回。

        与 `superseded_by` 互补而非重复：前者是"何时起不算数"（时间边界），
        后者是"被谁取代"（关系）。两者都不具备的老记录按"一直有效"处理。
        """
        vt = m.get("valid_to")
        if vt is None:
            return True
        try:
            return float(vt) > _now_v
        except (TypeError, ValueError):
            return True   # 坏值当有效，宁可多给也不静默吞掉

    if not history:
        records = [m for m in records if _still_valid(m)]
    # #28 冻结的记忆不参与召回（面板/CLI 解冻后立即恢复），show 仍可单条查
    records = [m for m in records if not m.get("frozen")]
    # 2026-12-31：做梦机械聚合条目（`最近关于「X」的一组事情（N 条）：原文；原文…`）
    # 是派生视图，不是结论——注入层（mem_inject）早已排除，但 recall 一直没排除，
    # 实测「封存 即记」k=5 里 4 条是这种垃圾。它们既占槽位又压掉真正的结论型记忆。
    # 与 _is_dream_aggregate 的语义一致：不进常规召回；show/deref 单条仍可取。
    try:
        _is_agg = _dep("_is_dream_aggregate")
        records = [m for m in records if not _is_agg(m.get("text", ""))]
    except Exception:
        pass
    # LS3-149（v6.20.1）：时间窗过滤——--since/--until 精确范围检索。
    # 用 created 优先，缺失时退回 ts/last_access，都没有就不参与窗口内（保守）。
    if since is not None or until is not None:
        def _in_window(m):
            ts = _num(m.get("created"), 0) or _num(m.get("ts"), 0) or _num(m.get("last_access"), 0)
            if not ts:
                return False
            if since is not None and ts < since:
                return False
            if until is not None and ts > until:
                return False
            return True
        records = [m for m in records if _in_window(m)]
    # 通道上下文的群间隔离：先物理过滤，其他群的记忆根本不进打分
    if channel is not None or group_id is not None or user is not None:
        records = [m for m in records if _channel_visible(m, channel, group_id, user)]
    # agent 维度（阿里云 Memory 最佳实践）：指定 agent_id 时只看"该 agent 的 +
    # 全局的（无 agent_id）"记忆，其它 agent 的专属记忆物理隔离。不指定则不过滤
    # （本机全局查询照旧看全部，向后兼容）。
    if agent_id:
        aid = str(agent_id).strip()
        records = [m for m in records
                   if not str(m.get("agent_id") or "").strip()
                   or str(m.get("agent_id")).strip() == aid]
    if include_archive:
        # LS-019（v5.71）：保留缺少 ID 的旧归档记录！
        # 旧实现 `if m.get("id")` 把无 id 的老归档记录整条丢弃——这些是
        # 早期版本写入的历史，静默丢失。现在按 load_all 同款做法合成稳定
        # 内容哈希 id（仅内存内生效，不写回 archive.jsonl）。
        import hashlib as _hashlib
        _raw_archive = load_archive()
        archive = []
        for m in _raw_archive:
            if not isinstance(m, dict):
                continue
            if not m.get("id"):
                _m = dict(m)
                try:
                    _seed = json.dumps({k: _m.get(k) for k in
                                       ("text", "kind", "created", "layer", "gist")},
                                       ensure_ascii=False, sort_keys=True, default=str)
                    _m["id"] = "m_" + _hashlib.sha1(_seed.encode("utf-8")).hexdigest()[:12]
                except Exception:
                    _m["id"] = "m_archive_noid"
                m = _m
            # LS3-264（M2）：归档记录同样受有效期约束——归档里躺着的往往是
            # "当年对、现在错"的旧事实，恰恰是最该被过滤掉的一批。
            # history=True（翻旧账）时照旧放行。
            if _channel_visible(m, channel, group_id, user) and (history or _still_valid(m)):
                archive.append(m)
        # LS-004（v5.58）：归档召回同样必须执行 agent_id 隔离。
        if agent_id:
            aid = str(agent_id).strip()
            archive = [m for m in archive
                       if not str(m.get("agent_id") or "").strip()
                       or str(m.get("agent_id")).strip() == aid]
        # E-13：归档与现役层同 id 去重——同一记忆既在现役又有归档副本时只计现役一份，
        # 避免重复计分/重复展示。
        seen_ids = {m["id"] for m in records}
        records += [m for m in archive if m["id"] not in seen_ids]
    if target_user:
        records = [m for m in records if str(m.get("user") or "") == str(target_user)]
    # 第四轮#3：项目上下文——同项目记忆加成，不是硬过滤（跨项目的相关结论仍可浮上来，
    # 只是排到同项目之后）。加成幅度对齐 tag/entity 精确命中档（0.12/次，上限 0.25）。
    if project:
        _pj = str(project).strip().lower()
        for m in records:
            mp = str(m.get("project") or "").strip().lower()
            if mp and mp == _pj:
                m["_project_boost"] = 0.25
    # P1-4：当前分支只探一次（带缓存），非 git 目录为 ""，下面整段不生效
    _cur_branch = _git_branch() if _branch_memory_on() else ""
    if not records:
        return []
    now = now_ts()
    q_terms = terms(query)
    # 意图扩展：扩充命中候选词集合，提高模糊召回覆盖率（冲刺 95% 命中率）
    expanded_terms = _expand_query_terms(query, q_terms)
    # IDEA-07 时序推理检索：查询含时间回溯词 → 老记忆获得时序加成（见下方打分循环）
    _TEMPORAL_WORDS = ("上次", "之前", "当时", "历史", "以前", "过去", "记得吗",
                       "上回", "早先", "曾经", "之前说", "上次说", "上次聊", "翻旧账")
    _temporal_query = any(w in query for w in _TEMPORAL_WORDS)
    dense_scores = {}   # P1 Dense 召回结果（id -> cosine）；无 embed 服务/无向量时恒空
    # 无查询词（startup 注入）时不做 mode 裁决：没有词面证据可判断，
    # 后续 dense/关联扩散本就因 q_terms 为空不会触发；这里只定个有效值防 NameError。
    eff_mode = "deep" if mode == "auto" else mode
    # 第一道预筛：带查询词时先做廉价的子串包含测试，只对可能相关的记忆做正则分词与打分。
    # 上万条记忆时这一刀把"全量 terms + 全量 idf"砍成"候选集 terms"；数学上不丢召回
    # （relevance>0 ⇔ 共享 term，而共享 term 必是本文档文本的连续子串）。
    if q_terms:
        cand = []
        # LS2-001（v5.77）：预筛候选集加锁保护，防止并发 save_all 写入时产生半截记录错位
        with _locked(HOME / "hippocampus.jsonl"):
            for m in records:
                h = _hay(m)
                if any(t in h for t in expanded_terms):
                    cand.append(m)
            full_index = {m["id"]: m for m in records}
        records = cand
        # —— mode 自适应裁决（#27）——
        # 短查询（<= 8 个词面 term）且词面候选已足够（>= k 条直接命中）时走 fast：
        # 词面证据已经充足，向量捞回的语义近似多半挤不进 Top-K，不值得付 embedding 调用；
        # 否则（长查询/词面命中稀薄）升 deep，补上 dense/rerank/关联扩散的完整链路。
        # 显式 mode=fast / mode=deep 则跳过裁决，完全按调用方意图执行。
        eff_mode = mode
        if mode == "auto":
            eff_mode = ("fast" if len(q_terms) <= 8 and len(records) >= max(k, 1)
                        else "deep")
        # —— P1-1c Dense 召回：把"词面不重叠但语义相关"的记忆捞回候选集 ——
        # 关键词子串预筛是召回瓶颈：稀疏词面没交集的记忆（"之前那个并发方案"）
        # 会被上面一刀切掉。有 embedding 的记忆与 query 向量算 cosine，Top-N 并回
        # 候选集参与后续打分；未配置 embed 服务/无向量数据/调用失败时
        # dense_scores 为空，行为与纯关键词版本完全一致。
        # mode=fast 时跳过：低延迟模式不付 embedding 调用的延迟（#27）。
        if eff_mode != "fast":
            try:
                dense_scores = _dense_recall(query, full_index, top_n=max(k * 2, 10))
                if dense_scores:
                    have = {m["id"] for m in records}
                    for mid in dense_scores:
                        if mid not in have:
                            records.append(full_index[mid])
            except Exception as e:
                log_event("recall", f"Dense 召回失败，退回纯关键词：{e}", level="warn")
                dense_scores = {}
        if not records:
            # 热集一个候选都没有时，冷集补召分支（下方 avg<0.1）永远到不了——
            # 纯关键词模式下"只有 archive 里有匹配"的查询会整条漏掉。这里先递归
            # 捞一次冷集（补召同款门槛：一次、非隐私场景），捞不着才真的空手而归。
            if (not include_archive and _archive_pass < 1 and q_terms
                    and not target_user):
                try:
                    return recall(query, k, layers, strengthen, include_dust, True,
                                  channel, group_id, user, target_user, asker,
                                  project=project, agent_id=agent_id,
                                  mode=mode, _archive_pass=_archive_pass + 1,
                                  history=history)
                except Exception as e:
                    log_event("recall", f"冷集兜底（热集空候选）失败：{e}", level="warn")
            return []
    # 无查询词（startup 注入等场景）不构建 terms/idf：relevance 恒为 0，省掉上万条的整库分词
    all_terms = {m["id"]: terms(_hay(m)) for m in records} if q_terms else {}
    idf = build_idf(list(all_terms.values())) if q_terms else {}

    scored = []
    _dropped_persona = 0
    # —— persona core 关键词：永久规则加权——
    # persona.traits 里每条 trait 的 name（如"专注"、"耐心"）+ drives 的 key，
    # 形成一个"核心规则关键词集"。记忆 tags/entities/kind 命中这些关键词时，
    # 追加 (1 + w.core_bias) 加权，让核心规则不被临时记录挤下去。
    # 懒加载：只读 persona.json 的 traits keys 和 drives keys，不做深拷贝。
    try:
        _p = load_persona()
        _core_terms = set()
        for t in (_p.get("traits") or {}).keys():
            _core_terms.add(str(t).lower())
        for d in (_p.get("drives") or {}).keys():
            _core_terms.add(str(d).lower())
        for e in (_p.get("identity") or {}).values():
            if e and isinstance(e, str):
                _core_terms.add(e.lower())
        # 底线/价值观/关系等 persona 顶层字段
        for key in ("values", "likes", "dislikes"):
            for v in (_p.get(key) or []) if isinstance(_p.get(key), list) else []:
                if v and isinstance(v, str):
                    _core_terms.add(v.lower())
        _has_core_bias = bool(_core_terms) and w.get("core_bias", 0) > 0
    except Exception:
        _core_terms = set()
        _has_core_bias = False

    # 首因效应：同一片记忆里最早留下的印象占权更高（第一次的印象比后来补的更深）
    oldest = max((now - _num(m.get("created"), now) for m in records), default=0)
    # §2 do-now #3（BM25）：长度归一要用到平均文档长度——取本次候选集的词数均值。
    # 拿不到具体数时传 None，relevance 会自动退回按单文档长度归一（不报错）。
    try:
        # LS2-004（v5.92）：avgdl 全局落盘优先——save_all 时把候选集词数均值
        # 写入 _meta.json 的 global_avgdl；召回时优先读全局值（大库更稳定），
        # 读不到再退回本次候选集临时计算。
        _lens = [len(t) for t in all_terms.values() if t]
        _avgdl = (sum(_lens) / len(_lens)) if _lens else None
        try:
            _meta_p = HOME / "_meta.json"
            if _meta_p.exists():
                _g = _slurp_json(_meta_p, {}).get("global_avgdl")
                if _g and 10 < float(_g) < 100000:
                    _avgdl = float(_g)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    except Exception:
        _avgdl = None
    # §2 do-later #1（RRF）：配了 embed 之后，两路分数量纲不可比（cosine 0.7~0.9 vs
    # 词法 0.1~0.4）。原来 `rel = max(rel, dense)` 让向量单方面压过词法，**精确关键词命中
    # 被语义近邻淹没**。有向量分时改用**名次融合**（Reciprocal Rank Fusion, k=60）：
    # 只看两路各自的名次、不看绝对分，量纲问题自然消失。
    # 没有向量分（未配 embed）时保持原词法余弦，行为完全不变。
    # LS2-009（v5.77）：暴露可配 rrf_k 参数（默认 60.0），支持精细调节排名融合
    _rrf_k = float(_cfg_num(cfg, "rrf_k", 60.0, float))
    _lex_rank: dict = {}
    _dense_rank: dict = {}
    _rrf_max = 1.0
    # 默认开启 RRF (Reciprocal Rank Fusion)：消除词法分与向量分的量纲失真
    _use_rrf = bool(dense_scores) and bool(cfg.get("rrf_fusion", True))
    if _use_rrf:
        _lex_scored = {}
        for m in records:
            try:
                _lr = relevance(q_terms, all_terms[m["id"]], idf, _avgdl) if q_terms else 0.0
            except Exception:
                _lr = 0.0
            if _lr > 0:
                _lex_scored[m["id"]] = _lr
        for i, (mid, _v) in enumerate(sorted(_lex_scored.items(), key=lambda kv: -kv[1])):
            _lex_rank[mid] = i
        for i, (mid, _v) in enumerate(sorted(dense_scores.items(), key=lambda kv: -kv[1])):
            if _v and _v > 0:
                _dense_rank[mid] = i
        _rrf_max = (1.0 / (_rrf_k + 0.0)) * (1.0 + (1.0 if _dense_rank else 0.0))

    def _fuse_rel(mid: str, lex_rel: float) -> float:
        if not _use_rrf:
            return lex_rel
        if mid not in _lex_rank and mid not in _dense_rank:
            return 0.0
        _r = 0.0
        if mid in _lex_rank:
            _r += 1.0 / (_rrf_k + _lex_rank[mid])
        if mid in _dense_rank:
            _r += 1.0 / (_rrf_k + _dense_rank[mid])
        return min(1.0, _r / _rrf_max) if _rrf_max else 0.0

    # §2 do-later #48（亲和度漂移，opt-in）：人格变了，检索排序自然跟着变。
    # 近似做法：记忆的 tags/entities 命中当前人格 traits 越多的，给一点亲和加成。
    # 默认关闭——它改的是召回秩序，属调优项（和 RRF/MMR 同一理由）。
    _aff_on = bool(cfg.get("affinity_drift"))
    _ptraits = set()
    if _aff_on:
        try:
            _ptraits = {str(k) for k in ((load_persona() or {}).get("traits") or {})}
        except Exception:
            _ptraits = set()

    for m in records:
        # LS3-197（v6.29.0）：_ds 每轮都先置 None。
        # 原来它只在 _use_rrf 为假的分支里赋值，但下面 L3295 无条件读它——
        # 一旦 _use_rrf 为真（启用向量/重排），第一次迭代就 UnboundLocalError，
        # recall 直接崩。这是个潜伏的崩溃点，靠"平时走的是 else 分支"才没暴露。
        _ds = None
        rel = relevance(expanded_terms, all_terms[m["id"]], idf, _avgdl) if expanded_terms else 0.0
        # 有向量分时用 RRF 名次融合（替代原来的 max 抢占）；否则保持纯词法分
        if _use_rrf:
            rel = _fuse_rel(m["id"], rel)
        else:
            _ds = dense_scores.get(m["id"]) if dense_scores else None
            if _ds is not None and _ds > rel:
                rel = _ds
        rec = retention(m, now)
        imp = _num(m.get("importance"), 0.5)
        score = w["relevance"] * rel + w["recency"] * rec + w["importance"] * imp
        # 2026-12-30（数据审查）：封存原文（verbatim）是"保命"的对话原文，不是结论——
        # 它占活跃池 ~85%，同等相关时会把真正的 fact/insight 挤掉（实测 6/20 查询的
        # top-8 含封存原文，11/160 槽位）。给个乘性降权：强相关时仍能排前（查原话），
        # 一般相关时让位给结论型记忆。
        if m.get("verbatim"):
            score *= _VERBATIM_PENALTY
        if _aff_on and _ptraits:
            try:
                _hit = {str(t) for t in (m.get("tags") or [])} | {str(e) for e in (m.get("entities") or [])}
                _aff = len(_hit & _ptraits) / max(1, len(_ptraits))
                if _aff:
                    score *= (1.0 + 0.15 * _aff)   # 最多 +15%，属"轻微偏好"，不抢相关性
            except Exception as _e:
                log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        # §2 do-later（ACT-R 基础激活）：让**频次**参与决策，但权重刻意很小——
        # 它的作用是"同样相关、同样新鲜时，想过 5 次的比想过 1 次的略靠前"，
        # 不是让高频记忆霸榜（那会把注入包塞满老生常谈）。
        try:
            _act = actr_base_level(m, now)
            if _act:
                score += min(0.08, 0.05 * _act)
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        # 首因：最早创建的那批（年龄接近最大）给一点额外权重
        age = now - _num(m.get("created"), now)
        if oldest > 0 and age >= oldest * 0.85:
            score += w.get("primacy", 0.03)
        # 标签/实体精确命中，显著加分
        hits = 0
        if query:
            q_low = query.lower()
            hits += sum(1 for t in m.get("tags", []) if str(t).lower() in q_low)
            hits += sum(1 for e in m.get("entities", []) if str(e).lower() in q_low)
        score += min(0.30, 0.12 * hits)
        # 第四轮#3：同项目记忆加成（recall(project=...) 时生效）
        if project and m.pop("_project_boost", None):
            score += 0.25
        # 群规（SocialMemBench）：本群的 norm 类记忆在群聊召回里优先命中——
        # 群体规范是硬约束，比普通记忆/项目记忆都该先被看到。个人例外
        # （带 user 的 preference）由 _channel_visible 保证只本人可见，两者不冲突；
        # 展示层再标注"个人习惯优先于群规"，让模型知道覆盖关系。
        if group_id and str(m.get("kind") or "") == "norm" \
                and str(m.get("group_id") or "") == str(group_id):
            score += 0.30
        # —— persona core 加权——
        # 记忆 kind=identity 或 tags/entities/kind 命中 persona 核心关键词时，
        # 追加 core_bias 比例加权；identity 是核心身份类，权重更高一点。
        if _has_core_bias:
            m_tags = set(str(t).lower() for t in (m.get("tags") or []))
            m_ents = set(str(e).lower() for e in (m.get("entities") or []))
            m_kind = str(m.get("kind") or "").lower()
            hits_core = m_tags & _core_terms or m_ents & _core_terms
            if m_kind in ("identity", "preference") or hits_core:
                boost = 1.0 + (w.get("core_bias", 0.20) * (1.5 if m_kind == "identity" else 1.0))
                score *= boost
        # —— 模块4：独立感情状态机 (A/T/C) 记忆索引加权 ——
        # 亲和高(A)优先调取正向经历与情感记忆；冲突态(C=1)优先调取过往共识与确凿事实，避免激化
        try:
            import emotion as _emo
            _aff = _emo.affection_state(now)
            _c = _aff.get("conflict", False)
            _a = _aff.get("affinity", 60.0)
            if _c:
                # 冲突态：加权共识事实与规则，降权主观猜测
                if m.get("kind") in ("fact", "preference", "rule") or not m.get("emotion"):
                    score *= 1.15
            elif _a >= 75:
                # 高亲和态：加权共鸣记忆与带正面情绪的记忆
                if m.get("emotion") or m.get("kind") in ("episode", "insight"):
                    score *= 1.10
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

        # —— 永久记忆：不再做"时间半衰"压分——
        # 原 score *= max(0.5, 0.5 ** (age_days / 30.0)) 让 3 个月前的核心偏好被压到
        # 50%，每月衰减、没有底板。永久记忆的"这件事本身过去多久"不该直接压分：
        # 语义匹配、重要性、重要标签命中、persona core 加权——这几样足够。
        # 原 age_boost 字段保留在 debug 里，但不再参与乘法压分。
        age_days = (now - _num(m.get("created"), now)) / DAY

        # IDEA-07 时序推理检索：
        # LS2-018（v5.80）：时序推理检索 _temporal_boost 支持相对年份换算！
        _temporal_boost = 0.0
        if rel > 0.02 and _temporal_query and age_days > 2:
            _temporal_boost = min(0.10, 0.03 * (age_days / 7.0))
            _target_years_ago = None
            if "去年" in query: _target_years_ago = 1
            elif "前年" in query: _target_years_ago = 2
            elif "大前年" in query: _target_years_ago = 3
            if _target_years_ago is not None:
                mem_years_ago = round(age_days / 365.0)
                if mem_years_ago == _target_years_ago:
                    _temporal_boost += 0.15
            score += _temporal_boost

        # （以上保留 age_days 只是给下方 age_boost debug 用，不乘进 score）
        # P2-3 情绪权重：被"有分量的负面情绪"牵动过的记忆，按影响均值给 importance 加成
        # （老记忆没有该字段 → 加成 0，行为完全不变）。
        _emo = _emo_boost_of(m)
        if _emo > 0:
            score *= (1.0 + _emo)
        # P1-4 分支感知：跨分支记忆降权 50%（不硬过滤——别的分支的结论仍可能有用，
        # 只是排在当前分支之后）。两边都有分支才比，任一侧为空就不动。
        if _cur_branch:
            _mb = str(m.get("branch") or "")
            if _mb and _mb != _cur_branch:
                score *= 0.5
        _parts = {"relevance": round(rel, 3), "recency": round(rec, 3),
                  "importance": imp, "hits": hits,
                  "age_boost": 1.0}
        # LS3-143（v6.23.1）：二阶记忆加权——反思/蒸馏产物压了多条记忆的共性，
        # 信息密度高于单条原文，与原文同权会被"具体琐事"淹没。
        # 注意必须放在 _parts 建好之后，否则引用未定义变量。
        if is_second_order(m):
            _rb = 1.15
            _cv = (cfg or {}).get("reflection_boost")
            if isinstance(_cv, (int, float)) and _cv > 0:
                _rb = float(_cv)
            score *= _rb
            _parts["reflection"] = round(_rb, 3)
        if _temporal_boost:
            _parts["temporal"] = round(_temporal_boost, 3)   # IDEA-07 透明化：时序回溯加成
        if _ds is not None:
            _parts["dense"] = round(_ds, 3)   # 透明化：这条是向量语义捞回来的
        # 记忆投递策略（#44/#47/#50）：人格池默认不进任务上下文；触发/钩子命中才加权。
        # 只读判断、纯函数；出任何问题都放行（fail-open），绝不因为策略把召回搞崩。
        try:
            import delivery as _dlv
            _keep, _fac, _why = _dlv.decide(m, set(q_terms or ()), query, cfg)
            if not _keep:
                _dropped_persona += 1
                continue
            if _fac != 1.0:
                score *= _fac
                _parts['delivery'] = _why
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        scored.append([m, score, _parts])

    # 情绪一致性提取（mood-congruent recall）：心情会偏向勾起同调性的记忆
    # ——难过时更容易想起难过的事，开心时更容易想起开心的事（Bower 1981）。
    mv = mood_now().get("valence", 0.0)
    if abs(mv) >= 0.2:
        for item in scored:
            e = item[0].get("emotion")
            if e and e in EMOTIONS:
                if _emotion_coord(e)[0] * mv > 0:
                    item[1] += 0.06

    # 有查询词时，只保留真正沾边的记忆（否则会污染注入包）
    if q_terms:
        scored = [x for x in scored if x[2]["relevance"] > 0.02 or x[2]["hits"] > 0]

    scored.sort(key=lambda x: x[1], reverse=True)
    top = scored[: max(k, 1)]

    # 联想扩散：与已选记忆共享实体/标签的获得小幅加成（像海马回放带动关联）
    top_ids = {x[0]["id"] for x in top}
    chosen_entities = set()
    chosen_tags = set()
    for m, _, _ in top:
        chosen_entities.update(m.get("entities", []))
        chosen_tags.update(m.get("tags", []))
    for item in scored[len(top):]:
        m = item[0]
        overlap = len(set(m.get("entities", [])) & chosen_entities) + 0.5 * len(set(m.get("tags", [])) & chosen_tags)
        if overlap >= 1:
            item[1] += min(0.10, 0.04 * overlap)

    # IDEA-06 多信号融合·实体链接跨记忆加权：查询词直接命中某实体、且该实体
    # 出现在多条记忆里时，命中该实体的记忆获得"实体中心性"加成——
    # 一个被反复提及的实体是记忆网络枢纽，提及它的记忆彼此更相关。
    # 三路融合语义：本加分与词面（BM25）、关联边扩散并行，最终线性合并。
    if q_terms:
        _q_low = {q.strip().lower() for q in q_terms}
        _ent_central: dict = {}
        for m, _, dbg in scored:
            for e in (m.get("entities") or []):
                _e = str(e).strip().lower()
                if _e in _q_low:
                    _ent_central[_e] = _ent_central.get(_e, 0) + 1
        if _ent_central:
            for item in scored:
                m = item[0]
                boost = 0.0
                for e in (m.get("entities") or []):
                    if str(e).strip().lower() in _ent_central:
                        # 实体出现次数越多（枢纽性越强），提及它的记忆加成越高，封顶 0.08
                        boost += min(0.08, 0.02 * _ent_central[str(e).strip().lower()])
                if boost:
                    item[1] += boost

    # 显式联想：记忆之间已有的关联边把邻居也带起来（"提到 A 就想起 B"）
    # mode=fast 跳过关联扩散：低延迟模式只认词面直接命中（#27）。
    if (not READONLY or _assoc_file().exists()) and eff_mode != "fast":
        # 优化（2026-11-30）：load_assoc 提到循环外，且把待加分项索引化
        # 避免在 assoc 循环里套 O(n) 的 ID 查找。
        _rest_map = {x[0]["id"]: x for x in scored[len(top):]}
        for r in load_assoc():
            sid, did = r.get("src"), r.get("dst")
            target_id = None
            if sid in top_ids and did in _rest_map:
                target_id = did
            elif did in top_ids and sid in _rest_map:
                target_id = sid
            
            if target_id:
                w = _num(r.get("weight"), 1)
                _rest_map[target_id][1] += min(0.12, 0.04 * w)

    scored.sort(key=lambda x: x[1], reverse=True)

    # —— P1-2 rerank 可插拔：粗排 Top-N 交外部 reranker 精排 ——
    # 配了 rerank.url 才调用；未配置/失败/返回为空都保持加权合并原顺序。
    # 重排语义：reranker 返回的索引序作为新顺序，没返回的条目按原加权序跟在后面，
    # 绝不丢条——精排只影响顺序，不影响召回集合。
    if q_terms and len(scored) > 1 and eff_mode != "fast":
        try:
            _n = min(len(scored), max(k * 3, 10))
            _head = scored[:_n]
            _pairs = rerank_docs(
                query,
                [str(x[0].get("text") or x[0].get("gist") or "") for x in _head],
                top_n=_n)
            if _pairs:
                _used = {i for i, _ in _pairs}
                scored = ([_head[i] for i, _ in _pairs]
                          + [x for j, x in enumerate(_head) if j not in _used]
                          + scored[_n:])
        except Exception as e:
            log_event("recall", f"rerank 精排失败，保持加权序：{e}", level="warn")

    result = scored[: max(k, 1)]

    # —— 永久记忆：热集空了自动捞冷集（archive）——
    # 如果热集 Top-K 的均分普遍很低（relevance/importance 都没沾边），说明当前
    # 会话窗口里根本没有相关记录——但 archive 里可能躺着很久以前的、永久保存
    # 的、语义完全正确的旧记忆。自动补召 1 次，不递归。
    if (not include_archive and _archive_pass < 1 and result and q_terms
            and not target_user):          # 隐私/通道过滤的场景不走自动补召，留给显式开关
        avg = sum(x[1] for x in result) / max(1, len(result))
        if avg < 0.10:                      # 热集里 Top-K 均分 < 0.1，普遍没沾边
            try:
                return recall(query, k, layers, strengthen, include_dust, True,
                              channel, group_id, user, target_user, asker,
                              project=project, agent_id=agent_id,
                              mode=mode, _archive_pass=_archive_pass + 1,
                              history=history)
            except Exception as e:
                log_event("recall", f"冷集自动补召失败：{e}", level="warn")

    # 沿 links 显式联想扩散一跳：命中的记忆通过 relink/裁决挂上的关联边，
    # 把直接邻居追加成"关联记忆"（linked: true），上限 5 条。
    # RET-01: 时序因果链路追溯（Causality Chain Trace）
    # 当关联边或记忆显式包含 causes / leads_to / solved_by 等前因后果时，给邻居注入 causality 标记
    if result:
        # LS3-144（v6.21.1）：多跳扩散参数。默认 hops=1/hop_max=5 —— 与改造前完全一致。
        _hp = {}
        try:
            _hp = (cfg or {}).get("recall_hops") or {}
        except Exception:
            _hp = {}
        try:
            _hops = max(1, int(_hp.get("hops", 1)))
        except (TypeError, ValueError):
            _hops = 1
        try:
            _hop_max = max(0, int(_hp.get("hop_max", 5)))
        except (TypeError, ValueError):
            _hop_max = 5
        try:
            _hop_decay = float(_hp.get("hop_decay", 0.6))
        except (TypeError, ValueError):
            _hop_decay = 0.6
        if not (0.0 < _hop_decay <= 1.0):
            _hop_decay = 0.6
        direct_ids = {m["id"] for m, _, _ in result}
        linked_out, seen = [], set(direct_ids)
        id_map = full_index if (q_terms and full_index) else {m["id"]: m for m in records}
        # 建立因果边映射
        causal_edges = {}
        try:
            for ed in load_assoc():
                rel_type = str(ed.get("rel") or ed.get("type") or "").lower()
                if any(k in rel_type for k in ("cause", "lead", "solve", "because", "result", "因果", "导致", "解决")):
                    s, d = ed.get("src"), ed.get("dst")
                    if s and d:
                        causal_edges[(s, d)] = rel_type
                        causal_edges[(d, s)] = rel_type
        except Exception:
            causal_edges = {}

        # LS3-144（v6.21.1）：BFS 多跳扩散。hops=1 时与原逻辑等价。
        _frontier = [m for m, _, _ in result]
        for _depth in range(1, _hops + 1):
            _next = []
            for _src in _frontier:
                for _nid in (_src.get("links") or []):
                    if _nid in seen:
                        continue
                    _nb = id_map.get(_nid)
                    if _nb is None:
                        continue
                    seen.add(_nid)
                    _nb = dict(_nb)
                    _nb["linked"] = True
                    _nb["hop"] = _depth
                    # 深度惩罚：第一跳是 1.0（保持原行为），之后每跳乘 hop_decay
                    _nb["hop_weight"] = 1.0 if _depth == 1 else (_hop_decay ** (_depth - 1))
                    _c_rel = causal_edges.get((_src["id"], _nid))
                    if _c_rel:
                        _nb["causality"] = _c_rel
                    linked_out.append(_nb)
                    _next.append(_nb)
                    if len(linked_out) >= _hop_max:
                        break
                if len(linked_out) >= _hop_max:
                    break
            if len(linked_out) >= _hop_max or not _next:
                break
            _frontier = _next
        if linked_out:
            result = result + [
                (m, 0.0, {"linked": True, "causality": m.get("causality"),
                             "hop": m.get("hop"), "hop_weight": m.get("hop_weight")})
                for m in linked_out
        ]

    # LS3-155（v6.23.1）：跨项目引用双向解引用。
    # 命中任一端时，把另一端作为关联记忆带出来（标 cross_ref=True）——
    # 这样"项目 A 的结论依赖项目 B 的那条证据"在召回时能一起看到。
    if result and not _archive_pass:
        try:
            _hit_ids = {m["id"] for m, _, _ in result}
            # LS3-155：必须用**全库**建索引——records 在中途已被裁剪成"参与本次打分的
            # 子集"，被引用的另一端往往不在其中（所以之前一直解引用不出来）。
            try:
                _all_for_xref = load_all()
            except Exception:
                _all_for_xref = records
            _id_map = {m["id"]: m for m in _all_for_xref if m.get("id")}
            # 反向索引：谁引用了我
            _cited_by = {}
            for _m in _all_for_xref:
                for _t in (_m.get("cross_refs") or []):
                    _cited_by.setdefault(str(_t), []).append(_m.get("id"))
            _xr_out = []
            for _m, _s, _p in result:
                # ① 我引用的
                for _rid in (_m.get("cross_refs") or []):
                    if _rid in _hit_ids:
                        # LS3-155：两端都命中时不清空信息——标注这层引用关系，
                        # 免得用户看不出"这两条之间有跨项目依赖"。
                        _p["cross_ref_linked"] = _rid
                        continue
                    _tgt = _id_map.get(_rid) or _id_map.get(str(_rid))
                    if _tgt is None:
                        continue
                    _x = dict(_tgt)
                    _x["cross_ref"] = True
                    _x["cross_ref_from"] = _m.get("id")
                    _xr_out.append(_x)
                    _hit_ids.add(_rid)
                # ② 引用我的
                for _sid in (_cited_by.get(_m.get("id"), [])[:3]):
                    if not _sid:
                        continue
                    if _sid in _hit_ids:
                        _p["cross_cited_by"] = _sid
                        continue
                    _src = _id_map.get(_sid)
                    if _src is None:
                        continue
                    _x = dict(_src)
                    _x["cross_ref"] = True
                    _x["cross_ref_to"] = _m.get("id")
                    _xr_out.append(_x)
                    _hit_ids.add(_sid)
            if _xr_out:
                result = result + [
                    (m, 0.0, {"cross_ref": True,
                              "from": m.get("cross_ref_from"),
                              "to": m.get("cross_ref_to")})
                    for m in _xr_out[:5]
                ]
        except Exception as _e:
            log_event("memory", f"cross_refs 解引用失败（不影响主召回）：{_e}", level="warn")

    # 侧抑制去冗余（lateral inhibition）：近似重复的痕迹只留最强一条。
    # 大脑不会同时点亮两份"同一件事"，弱的那份被压下去。
    # 判重两种：字面高度重合，或一句是另一句的子串（同一件事的详略两版）。
    if len(result) > 1:
        kept, kept_terms, kept_texts = [], [], []
        for item in result:
            m = item[0]
            t = all_terms.get(m["id"]) or terms(m.get("text", ""))
            txt = (m.get("text") or "").strip()
            # LS2-024（v5.80）：侧抑制去冗余阈值自适应——短文本阈值下调防漏抑制，长文本保持 0.85
            _jacc_th = 0.70 if len(txt) < 30 else 0.85
            dup = any(jaccard(t, kt) >= _jacc_th for kt in kept_terms)
            if not dup and txt:
                for ot in kept_texts:
                    a, b = (txt, ot) if len(txt) <= len(ot) else (ot, txt)
                    _contain_th = 0.50 if len(a) < 30 else 0.60
                    if a and a in b and len(a) >= _contain_th * len(b):
                        dup = True
                        break
            if dup:
                continue
            kept.append(item)
            kept_terms.append(t)
            kept_texts.append(txt)
        result = kept

    # §2 do-later #2（MMR）：侧抑制只砍 jaccard≥0.85 的近重复；**0.6~0.85 的
    # "同一件事换个说法"仍会占满 800 token 注入预算**。这里对已选结果做一次
    # 最大边际相关重排：MMR = λ·score归一 − (1−λ)·与已选的最大 jaccard。
    # λ 取 config `mmr_lambda`（默认 0.75：偏相关性，但明显罚重复）。
    if len(result) > 2 and q_terms and cfg.get("mmr_diversity"):
        try:
            _lam = _cfg_num(cfg, "mmr_lambda", 0.75, float)
            _lam = min(1.0, max(0.0, _lam if _lam is not None else 0.75))
            _smax = max((x[1] for x in result), default=0.0) or 1.0
            _tmap = {m["id"]: (all_terms.get(m["id"]) or terms(m.get("text", "")))
                     for m, _s, _p in result}
            _pool, _picked = list(result), []
            while _pool:
                _best, _best_v = None, None
                for _it in _pool:
                    _t = _tmap[_it[0]["id"]]
                    _sim = max((jaccard(_t, _tmap[p[0]["id"]]) for p in _picked),
                               default=0.0)
                    _v = _lam * (_it[1] / _smax) - (1.0 - _lam) * _sim
                    if _best_v is None or _v > _best_v:
                        _best, _best_v = _it, _v
                _pool.remove(_best)
                _picked.append(_best)
            result = _picked
        except Exception as _e:
            log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    # 错卦（v5.1）：标注"查询方向"与"记忆极性"的冲突。
    # 只在**方向相反**时打标（查询肯定↔记忆禁止，或反之），一致时不打扰。
    try:
        _qp = _polarity_of(query)
        if _qp:
            for _m, _s, _p in result:
                _mp = _memory_polarity(_m)
                if _mp and _mp != _qp and isinstance(_p, dict):
                    _p["polarity"] = _mp
                    _p["polarity_conflict"] = True
    except Exception as _e:
        log_event("memory", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    if strengthen and not READONLY:
        touched = [m for m, _, _ in result]
        for m in touched:
            ac = int(_num(m.get("access_count"), 0))
            first = ac == 0
            m["access_count"] = ac + 1
            # 首次提取巩固更强：头一回想起来的事，印记打得比反复想起更深
            # （首因效应 + 首次测试效应：第一次回忆本身就是一次强巩固）
            # linked 项是"顺带想起"，巩固倍率低一档（1.2 / 1.1）
            #
            # §2 do-now #2：倍率不再固定，按 **retrievability** 缩放（FSRS 式）。
            # 原来固定 ×2.6/×1.8，连刷 10 次和隔 30 天想起一次奖励相同——间隔效应被抹平，
            # Ebbinghaus 曲线只用了后半条：编码期反复触碰的过度加固（挤占注入），
            # 久别重逢的得不到强化。改成 mult = base × (1 + g·(1-R))：
            #   R→1（刚见过）只按基础倍率；R→0（快忘了）加成最大。
            _R = 0.0
            try:
                _R = float(retention(m, now))
            except Exception:
                _R = 0.0
            _R = min(1.0, max(0.0, _R))
            if m.get("linked"):
                _base = 1.2 if first else 1.1
                _g = STRENGTHEN_GAIN_LINKED
            else:
                _base = 2.6 if first else 1.8
                _g = STRENGTHEN_GAIN_FIRST if first else STRENGTHEN_GAIN_REPEAT
            mult = _base * (1.0 + _g * (1.0 - _R))
            mult = min(STRENGTHEN_MULT_MAX, max(1.0, mult))
            m["stability"] = min(MAX_STABILITY, _num(m.get("stability"), DEFAULT_STABILITY) * mult + 4 * HOUR)
            m["last_access"] = now
            # detail 的落盘交给 _strengthen_write 在锁内以盘上现值重算巩固
            # （见 core._strengthen_write），这里只改内存快照供本次展示用。
            m["detail"] = min(1.0, _num(m.get("detail"), 1.0) * 0.9 + 0.1)
        # 只写回被"想起"的这条，别把没加载进来的层（如 dust）覆盖清空；没想起就不动盘
        # 定向写回：只重写命中记忆所在层，避免整库覆写（上万条时省掉大头 I/O）
        if touched:
            _strengthen_write(touched)

    # —— 回忆牵动六欲：真想起点什么了，求知欲得到一点满足（自动微调，冷却节流）——
    # 只在有查询词且确实命中时触发，startup 注入（无 query）不算"回忆"。
    if q_terms and result and not READONLY:
        try:
            desire_nudge({"求知欲": 3.0})   # v3.68：1.5 → 3.0
        except Exception:
            pass          # 锦上添花，失败不影响回忆本身
    # —— mode=deep 冲突提示（#27）：命中记忆带未裁决冲突时在 parts 里提醒 ——
    # fast/auto 付不起 detect 级别的额外注意力，只有 deep（重要回忆/做梦整理）给提示。
    if eff_mode == "deep" and result:
        for m, _, parts in result:
            if m.get("conflict_flag") or m.get("conflicts"):
                parts["conflict_hint"] = ("该记忆存在未裁决的冲突说法（conflict_flag/conflicts），"
                                          "旧说法可能已过时——brain.py detect-conflicts 查看")
    # 实际生效模式写进每条 parts：调用方/前端可透传展示，不用猜到底走了哪条路
    for m, s, parts in result:
        parts["mode"] = eff_mode
    # #46 Memex 解引用（可选）：带证据指针的命中自动附最多 2 条证据原文，
    # 让"概括 → 细节"两级可导航；失败/无指针静默降级，不影响召回主链路。
    if with_evidence and result:
        for m, s, parts in result:
            ev_ids = [str(x) for x in (m.get("evidence_ids") or []) if str(x).strip()]
            if not ev_ids:
                continue
            try:
                ev = dereference(m["id"], channel=channel, group_id=group_id, user=user, target_user=target_user, asker=asker)[:2]
                if ev:
                    parts["evidence"] = [{"id": e["id"], "text": (e.get("text") or "")[:300]}
                                         for e in ev]
            except Exception as e:
                log_event("recall", f"证据解引用失败（{m.get('id')}）：{e}", level="warn")
                # LS2-005（v5.77）：自动清理孤儿证据引用，避免反复报错
                if "找不到" in str(e) or "not found" in str(e).lower():
                    m["evidence_ids"] = [eid for eid in m.get("evidence_ids", []) if eid != str(e).split("：")[-1].strip()]
    return [(m, round(s, 4), parts) for m, s, parts in result]





def _eff_imp(m: dict) -> float:
    """图谱用的"实际重要度" = 原始重要度 × 强度折扣（v6.41.33）。

    用户反馈：强度掉了就该把重要程度也改低——不然联想图谱全是红色
    （`imp >= 0.8` 判高，而实测有 26 条强度 0.07~0.35 的仍挂着 0.8+）。
    算法见 `mem_score.effective_importance`。
    """
    try:
        import mem_score as _ms
        return _ms.effective_importance(m)
    except Exception:
        return float(m.get("importance") or 0.5)


def assoc_graph(limit: int = 300, generic_ratio: float | None = None,
                max_degree: int | None = None, hide_isolated: bool = False,
                include_dust: bool = False, include_archive: bool = False,
                min_importance: float | None = None) -> dict:
    # v6.41.36（用户反馈「联想的层数分类有问题」）：原来 `records` 里**永远排除 dust**，
    # 而前端下拉却有「淡忘」这一档 → 选了必然空白（分类对不上）。
    # 现在按需纳入；另外 archive 一直进不来（load_all 不含它），现在可显式打开
    # （默认关：归档 900+ 条，进来会明显变卡）。
    # 依赖转发（v6.32.8 拆分）：调用期解析，函数体未改动。
    DAY = _dep("DAY")
    DEFAULT_STABILITY = _dep("DEFAULT_STABILITY")
    GRAPH_GENERIC_RATIO = _dep("GRAPH_GENERIC_RATIO")
    GRAPH_MAX_DEGREE = _dep("GRAPH_MAX_DEGREE")
    HOME = _dep("HOME")
    HOUR = _dep("HOUR")
    MAX_STABILITY = _dep("MAX_STABILITY")
    PrivacyDenied = _dep("PrivacyDenied")
    READONLY = _dep("READONLY")
    STRENGTHEN_GAIN_FIRST = _dep("STRENGTHEN_GAIN_FIRST")
    STRENGTHEN_GAIN_LINKED = _dep("STRENGTHEN_GAIN_LINKED")
    STRENGTHEN_GAIN_REPEAT = _dep("STRENGTHEN_GAIN_REPEAT")
    STRENGTHEN_MULT_MAX = _dep("STRENGTHEN_MULT_MAX")
    _assoc_file = _dep("_assoc_file")
    _branch_memory_on = _dep("_branch_memory_on")
    _cfg_num = _dep("_cfg_num")
    _channel_visible = _dep("_channel_visible")
    _consented = _dep("_consented")
    _dense_recall = _dep("_dense_recall")
    _emo_boost_of = _dep("_emo_boost_of")
    _expand_query_terms = _dep("_expand_query_terms")
    _git_branch = _dep("_git_branch")
    _hay = _dep("_hay")
    _locked = _dep("_locked")
    _memory_polarity = _dep("_memory_polarity")
    _num = _dep("_num")
    _polarity_of = _dep("_polarity_of")
    _slurp_json = _dep("_slurp_json")
    _strengthen_write = _dep("_strengthen_write")
    actr_base_level = _dep("actr_base_level")
    build_idf = _dep("build_idf")
    dereference = _dep("dereference")
    ensure_home = _dep("ensure_home")
    heuristic_gist = _dep("heuristic_gist")
    is_second_order = _dep("is_second_order")
    jaccard = _dep("jaccard")
    json = _dep("json")
    load_all = _dep("load_all")
    load_archive = _dep("load_archive")
    load_assoc = _dep("load_assoc")
    load_config = _dep("load_config")
    log_event = _dep("log_event")
    mood_now = _dep("mood_now")
    now_ts = _dep("now_ts")
    relevance = _dep("relevance")
    rerank_docs = _dep("rerank_docs")
    retention = _dep("retention")
    terms = _dep("terms")
    EMOTIONS = _dep("EMOTIONS")
    _emotion_coord = _dep("_emotion_coord")
    desire_nudge = _dep("desire_nudge")
    load_persona = _dep("load_persona")

    """联想图谱数据：面板 3D 空间用的节点与关联边。

    v2.32 起三处升级（均为自动，无需手动连线）：
      * 人格中心：虚构一个 __persona__ 中心节点，与所有非淡忘记忆自动连边——
        图谱以人格为星核呈放射状，一眼看出"哪些记忆离我最近"。
      * 自动联想：共享实体/标签的记忆对之间补自动边（复用 assoc_auto 的
        计划逻辑但只读不落盘），图谱显示的关联远多于手工 link 的存量边。
      * **边密度闸门**（v3.48）：泛标签（覆盖 >15% 节点，如「封存」「即记」）
        不参与配对；单节点自动边只留最强 6 条。没有这道闸，几百条记忆就会把
        图连成 9000+ 边的毛球，既看不出结构也画不动。

    节点上限 limit（默认 300，太多画不动）；边只保留两端都在图里的。
    返回里的 `pruned`/`generic_buckets` 是给面板显示"为什么边这么少"用的，
    不隐藏事实：关掉闸门会是什么规模，一眼可见。
    """
    ratio = GRAPH_GENERIC_RATIO if generic_ratio is None else float(generic_ratio)
    maxdeg = GRAPH_MAX_DEGREE if max_degree is None else int(max_degree)

    records = load_all()
    if not include_dust:
        records = [m for m in records if m.get("layer") != "dust"]
    if include_archive:
        # v6.41.36：归档层显式开关（默认关 —— 实测 900+ 条，进图会很卡）
        try:
            records = records + [m for m in load_archive()
                                if isinstance(m, dict) and m.get("id")]
        except Exception as _e:  # noqa: BLE001
            log_event("graph", f"读归档层失败（忽略）：{_e}", level="warn")
    # v6.41.57（用户要求「不重要的太多了有点卡，默认不显示」）：
    # 实测 84% 的活跃记忆 importance < 0.5（p50=0.45/p75=0.45/p90=0.75），
    # 全进图又密又卡。给一个 min_importance 闸门，默认由调用方决定（面板默认隐藏）。
    _hidden_unimportant = 0
    if min_importance is not None:
        _th = float(min_importance)
        _before_n = len(records)
        records = [m for m in records
                   if _num(m.get("importance"), 0.5) >= _th]
        _hidden_unimportant = max(0, _before_n - len(records))
    records.sort(key=lambda m: (_num(m.get("importance"), 0.5),
                                float(retention(m))), reverse=True)
    nodes = records[:limit]
    ids = {n["id"] for n in nodes}
    edges = []
    for r in load_assoc():
        if r.get("src") in ids and r.get("dst") in ids:
            edges.append({"src": r["src"], "dst": r["dst"],
                          "relation": r.get("relation", "相关"),
                          "weight": float(r.get("weight", 1))})
    manual_edges = len(edges)   # 手工连线永远保留，不受下面两道闸影响
    seen_edges = {(e["src"], e["dst"]) for e in edges}

    # 倒排索引：实体/标签 -> 记忆 id 集合。两两组合只发生在同一桶内，
    # 复杂度从 O(P×(E+T)) 降到 Σ(桶内两两)，记忆多了不再卡面板。
    by_ent, by_tag = {}, {}
    for m in nodes:
        for e in m.get("entities", []):
            by_ent.setdefault(e, set()).add(m["id"])
        for t in m.get("tags", []):
            by_tag.setdefault(t, set()).add(m["id"])

    n_nodes = max(1, len(nodes))
    generic_buckets = []      # 被判为元数据的标签/实体（附覆盖数，便于排错）
    buckets = []              # (显示名, id_set) —— 名字留着给"边证据"用
    for kind, table in (("标签", by_tag), ("实体", by_ent)):
        for name, bucket in table.items():
            if len(bucket) < 2:
                continue
            if len(bucket) / n_nodes > ratio:
                generic_buckets.append({"kind": kind, "name": name,
                                        "count": len(bucket),
                                        "ratio": round(len(bucket) / n_nodes, 3)})
                continue
            buckets.append((f"{kind}·{name}", bucket))
    generic_buckets.sort(key=lambda x: -x["count"])

    # 每条候选边的权重 = 两端共享的桶数（共享的标签/实体越多越相关）
    # pair_names 记下**具体共享了哪些**——边证据可视化要用（"为什么连这一条"）
    pair_weight: dict[tuple, int] = {}
    pair_names: dict[tuple, list] = {}
    owner: dict[str, set] = {}          # id -> 命中的桶下标集合（算共享数用）
    for bi, (bname, bucket) in enumerate(buckets):
        bl = sorted(bucket)
        for i, a in enumerate(bl):
            owner.setdefault(a, set()).add(bi)
            for b in bl[i + 1:]:
                owner.setdefault(b, set()).add(bi)
                key = (a, b) if a < b else (b, a)
                if key in seen_edges:
                    continue
                pair_weight[key] = pair_weight.get(key, 0) + 1
                names = pair_names.setdefault(key, [])
                if len(names) < 4:
                    names.append(bname)

    # 度数闸：优先保留"共享桶多（更相关）+ 两端总度数低（更稀缺）"的边，
    # 贪心填到每个节点 maxdeg 为止——避免大节点吃掉所有名额。
    degree_seen: dict[str, int] = {}
    kept = []
    for (a, b), w in sorted(pair_weight.items(),
                            key=lambda kv: (-kv[1], kv[0])):
        if maxdeg and (degree_seen.get(a, 0) >= maxdeg or degree_seen.get(b, 0) >= maxdeg):
            continue
        kept.append((a, b, w))
        degree_seen[a] = degree_seen.get(a, 0) + 1
        degree_seen[b] = degree_seen.get(b, 0) + 1
    for a, b, w in kept:
        edges.append({"src": a, "dst": b, "relation": "相关",
                      "weight": min(3.0, 0.8 * max(1, w)),
                      "auto": True, "shared": w,
                      "shared_names": pair_names.get((a, b), [])})

    # 人格中心节点：星核。**不连全部记忆**——那是另一条"必成毛球"的路：
    # 300 个节点各连一根，中心点的视觉权重会盖过一切，且弹簧把全图拽向一点。
    # 改为只连"重要度高 + 自身已出现在联想里"的那一小撮（最多 GRAPH_MAX_DEGREE×2），
    # 星核仍然是视觉中心，但不再主导力学。
    persona_id = "__persona__"
    import persona as _persona_mod  # 延迟导入避免循环依赖
    p = _persona_mod.load_persona()

    # 孤立记忆闸（v3.48）：没有真实关联的记忆只留一个点，但它的**斥力还在**——
    # 137 个孤立节点会把 32 个有结构的节点挤成一坨，视觉上还是那个毛球。
    # 所以默认把它们整批排除出图（前端可一键「显示全部」重新拉）。
    isolated_hidden = 0
    if hide_isolated:
        linked = set()
        for a, b, _w in kept:
            linked.add(a)
            linked.add(b)
        for e in edges:
            if not e.get("auto"):
                linked.add(e["src"])
                linked.add(e["dst"])
        before = len(nodes)
        nodes = [m for m in nodes if m["id"] in linked]
        isolated_hidden = before - len(nodes)

    nodes.insert(0, {"id": persona_id, "gist": "人格 · " + (p.get("name") or "砚"),
                     "kind": "persona", "layer": "persona",
                     "importance": 1.0, "emotion": "", "recency": 1.0})

    # ---------------------------------------------------------------- 孤立自举
    # v3.50：**不再用「人格连所有记忆」的星形假连通**。
    # 星形能让每点都有边，但那些边不表达任何关系——记忆彼此之间仍然是散的，
    # 用户看到的是"中间一个核 + 一圈互不相干的点"，不是记忆网络。
    #
    # 改成业界做法（参考 dsh-memory-nebula 的 orphan bootstrap）：
    #   对「剪枝后度数仍为 0」的记忆，连一条**真实成立**的弱边——与它在
    #   稀有词上重叠最多的那条记忆。这样连通性来自内容，不是来自中心。
    # 细节三处（都是踩过的坑）：
    #   ① 只用**稀有词**（df 低的词）判相似：高频词（"用户""记忆"）人人都重叠，
    #      按它连边等于随机连；
    #   ② 每个孤岛留 **2 条**候选：唯一邻居若在别处被过滤（stale/归档），
    #      这条边等于白连；
    #   ③ 自举边权重压 0.32，不参与主图排序，也不会盖住真实关联。
    BOOT_WEIGHT = 0.32
    BOOT_MAX = 80          # 自举边上限，防极端库把图撑爆
    RARE_DF = 0.22         # 词频高于这个比例就不算"稀有词"
    RARE_KEEP = 26         # 每节点保留最稀有的若干个词做签名
    boot_edges = []
    orphan_ids = []
    anchors = []          # 人格接入点（真实度数最高的那几条记忆）
    try:
        import fallback_embed as _fe
        n_all = max(1, len(nodes))
        # 稀有词签名：每节点取 df 最低的若干个 token
        sig = {}
        df = {}
        for m in nodes[1:]:
            toks = set(_fe.tokenize(m.get("text") or m.get("gist") or ""))
            sig[m["id"]] = toks
            for t in toks:
                df[t] = df.get(t, 0) + 1
        rare_cut = max(2, int(n_all * RARE_DF))
        sig_rare = {k: {t for t in v if df.get(t, 0) <= rare_cut}
                    for k, v in sig.items()}
        sig_rare = {k: v for k, v in sig_rare.items() if v}

        # 现有度数（不含人格）
        deg = {}
        for e in edges:
            if e["src"] == persona_id or e["dst"] == persona_id:
                continue
            deg[e["src"]] = deg.get(e["src"], 0) + 1
            deg[e["dst"]] = deg.get(e["dst"], 0) + 1
        orphan_ids = [m["id"] for m in nodes[1:] if not deg.get(m["id"])]

        # 倒排：稀有词 -> 命中节点。只算"孤岛 × 已有邻居"这一小片，不做 N²
        inv = {}
        for mid, toks in sig_rare.items():
            for t in toks:
                inv.setdefault(t, []).append(mid)
        for oid in orphan_ids:
            if len(boot_edges) >= BOOT_MAX:
                break
            toks_o = sig_rare.get(oid) or set()
            if not toks_o:
                continue
            hit = {}
            for t in toks_o:
                for other in inv.get(t, ()):
                    if other != oid:
                        hit[other] = hit.get(other, 0) + 1
            if not hit:
                continue
            # 共享稀有词越多越优先；同分时偏好重要度高、非归档的邻居
            # （v5.36：重要性查 id 索引，别在 sort key 里线性扫全表）
            _imp_idx = {m["id"]: _num(m.get("importance"), 0.5) for m in nodes}
            scored = sorted(
                hit.items(),
                key=lambda kv: (-kv[1], -_imp_idx.get(kv[0], 0.5)),
            )
            for other, cnt in scored[:2]:          # 留 2 条候选
                w = BOOT_WEIGHT if cnt >= 2 else BOOT_WEIGHT * 0.7
                boot_edges.append({
                    "src": oid if oid < other else other,
                    "dst": other if oid < other else oid,
                    "relation": "稀有词重叠",
                    "weight": round(w, 3), "auto": True, "boot": True,
                    "shared_rare": cnt,
                })
    except Exception as exc:  # noqa: BLE001 —— 自举失败不能拖垮整个图
        log_event("growth", f"联想图孤立自举失败：{exc}", level="warn")

    # v6.41.35：**boot 边去重**。
    # 实测 446 条边里有 11 组完全重复（同 src/dst、同 why、同 shared_rare），
    # 根因是自举按**节点**跑：处理 A 时 B 是候选 → 加 (A,B)；
    # 处理 B 时 A 也是候选 → 又加一条 (A,B)，最后 extend 从不比对。
    # 去重规则：已有边优先（boot 只是补救手段，不该覆盖真实关联）。
    _seen = set()
    for _e in edges:
        if _e.get("src") and _e.get("dst"):
            _seen.add(tuple(sorted((str(_e["src"]), str(_e["dst"])))))
    _boot_kept = []
    for _e in boot_edges:
        _k = tuple(sorted((str(_e["src"]), str(_e["dst"]))))
        if _k in _seen:
            continue
        _seen.add(_k)
        _boot_kept.append(_e)
    edges.extend(_boot_kept)

    # 人格只连"最有资格当根"的那几条：真实关联度数最高的记忆（不是全部）。
    # 这样人格稳在中心，但它是**接入**了记忆网络，而不是用放射线假装连通。
    real_deg = {}
    for e in edges:
        if e["src"] == persona_id or e["dst"] == persona_id:
            continue
        real_deg[e["src"]] = real_deg.get(e["src"], 0) + 1
        real_deg[e["dst"]] = real_deg.get(e["dst"], 0) + 1
    anchors = sorted(real_deg.items(), key=lambda kv: -kv[1])[:max(3, min(8, len(real_deg)))]
    for aid, _d in anchors:
        edges.append({"src": persona_id, "dst": aid, "relation": "自我",
                      "weight": 0.9, "auto": True, "anchor": True})
    # 兜底：若整库一条边都没有（全新库），人格直连重要度最高的几条，
    # 否则画面上只有一个人格孤点，会被当成"面板坏了"。
    if not anchors:
        for m in sorted(nodes[1:], key=lambda x: -_num(x.get("importance"), 0.5))[:5]:
            edges.append({"src": persona_id, "dst": m["id"], "relation": "自我",
                          "weight": 0.6, "auto": True, "anchor": True})

    kept_ids = {n["id"] for n in nodes}
    edges = [e for e in edges if e["src"] in kept_ids and e["dst"] in kept_ids]

    # ---------------------------------------------------------------- 连通分量合并
    # 自举只保证"每个孤岛至少有一条边"，但**两条孤岛互相连**仍是一块接不进主图的
    # 小陆地块。用户要的是"最终肯定能连到人格"，所以再补一道：找出所有不含人格的
    # 连通分量，把每个分量挂到主图上——优先挂给稀有词重叠最多的主图节点，
    # 没有任何重叠时才退回人格（这条一定成立，是最后兜底）。
    def _components():
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for e in edges:
            union(e["src"], e["dst"])
        groups = {}
        for m in nodes:
            groups.setdefault(find(m["id"]), []).append(m["id"])
        return list(groups.values())

    merged = 0
    try:
        import fallback_embed as _fe2
        # v5.36 性能：这段原来在双层循环里用 `next((m for m in nodes if m["id"]==mid))`
        # 线性扫全表找节点——实测 73,526 次生成器调用、占 assoc_graph 一半耗时。
        # 改为一次性建 id 索引 + 一次性预分词，复杂度从 O(轮 × 分量 × 主图 × 节点)
        # 降到 O(节点)。
        _by_id = {m["id"]: m for m in nodes}
        _imp_of = {mid: _num((_by_id.get(mid) or {}).get("importance"), 0.5) for mid in _by_id}
        _toks_of: dict = {}
        for mid, m in _by_id.items():
            try:
                _toks_of[mid] = set(_fe2.tokenize(m.get("text") or m.get("gist") or ""))
            except Exception:
                _toks_of[mid] = set()
        for _ in range(4):                     # 最多四轮，正常一轮就收敛
            comps = _components()
            main = next((c for c in comps if persona_id in c), [persona_id])
            main_set = set(main)
            others = [c for c in comps if persona_id not in c]
            if not others:
                break
            for comp in others:
                # 分量里最该代表它的节点：重要度最高的
                head = max(comp, key=lambda mid: _imp_of.get(mid, 0.5))
                toks_head = _toks_of.get(head) or set()
                best, best_cnt = None, 0
                for mid in main_set:
                    cnt = len(toks_head & (_toks_of.get(mid) or set()))
                    if cnt > best_cnt:
                        best, best_cnt = mid, cnt
                target = best if (best and best_cnt >= 2) else persona_id
                a, b = (head, target) if head < target else (target, head)
                edges.append({
                    "src": a, "dst": b,
                    "relation": "稀有词重叠" if target != persona_id else "自我",
                    "weight": 0.28 if target != persona_id else 0.5,
                    "auto": True, "boot": True, "merge": True,
                })
                merged += 1
                main_set.add(head)
    except Exception as exc:  # noqa: BLE001
        log_event("growth", f"联想图连通分量合并失败：{exc}", level="warn")

    # 连通性自检：从人格出发 BFS，任何不可达的记忆都要报出来（不静默）
    adj = {}
    for e in edges:
        adj.setdefault(e["src"], set()).add(e["dst"])
        adj.setdefault(e["dst"], set()).add(e["src"])
    seen = {persona_id}
    stack = [persona_id]
    while stack:
        u = stack.pop()
        for v in adj.get(u, ()):
            if v not in seen:
                seen.add(v)
                stack.append(v)
    orphan = [n["id"] for n in nodes if n["id"] not in seen]

    # ---------------------------------------------------------------- 主题簇
    # 为什么要有：稀疏图（平均度 2.7）画出来是"一片散点 + 几根线"，看不出主题。
    # 社区检测把"互相连得紧"的记忆分成簇，簇就能当**语义分区**：同色=同一主题，
    # 缩放时聚成气泡，一眼看出"我的记忆分成哪几块"。
    #
    # 参考两种做法：
    #   · Microsoft GraphRAG —— Leiden 分层社区 + 每簇生成报告（最完整，但要装 igraph，
    #     且分层报告要调 LLM，对本地零依赖技能太重）；
    #   · dsh-memory-nebula —— 对 w≥0.34 的**强边**做并查集，留 ≥3 成员的簇（O(E)、零依赖）。
    # 这里取后者：171 条记忆 / 231 条边，并查集毫秒级，效果足够。
    #
    # 一个必须遵守的细节：**人格边不参与聚类**。它是全图根，若参与聚类会把所有簇
    # 并成一坨（nebula 同样把 mentions 来源节点排除在簇外，是同一个道理）。
    CLUSTER_MIN_W = 0.34      # 只有"强关联"才参与聚类
    CLUSTER_MIN_SIZE = 3      # 小于 3 个成员不成簇（噪声）
    communities = []
    cluster_of = {}
    try:
        import hashlib as _hl

        def _stable(s) -> int:
            return int(_hl.md5(str(s).encode("utf-8", "ignore")).hexdigest()[:8], 16)

        # ---- Louvain 单层（模块度最大化）----
        # 为什么不用并查集：连通分量在"图本来就连通"时必然收敛成一个巨型簇，
        # 实测把 132 条记忆并成一块、标签还退化成一个毫无信息量的词。模块度不同——
        # 它衡量"簇内比随机更密"，所以能在连通图上切出真正的主题分区。
        # 这也正是 GraphRAG 用 Leiden 而非连通分量的原因（Leiden = Louvain + 精修）。
        adjw = {}
        for e in edges:
            if e["src"] == persona_id or e["dst"] == persona_id:
                continue                      # 根不参与聚类
            w = float(e.get("weight") or 0)
            if w < CLUSTER_MIN_W:
                continue
            adjw.setdefault(e["src"], {})
            adjw.setdefault(e["dst"], {})
            adjw[e["src"]][e["dst"]] = adjw[e["src"]].get(e["dst"], 0.0) + w
            adjw[e["dst"]][e["src"]] = adjw[e["dst"]].get(e["src"], 0.0) + w

        ids = [m["id"] for m in nodes[1:]]
        deg_w = {i: sum(adjw.get(i, {}).values()) for i in ids}
        m2 = sum(deg_w.values()) or 1.0
        comm = {i: i for i in ids}
        tot = dict(deg_w)                     # 社区 -> 内部度数之和
        # 按度数降序处理：高度节点先定型，结果更稳、也更快收敛
        order_ids = sorted(ids, key=lambda x: -deg_w[x])
        for _pass in range(15):
            moved = 0
            for i in order_ids:
                if not adjw.get(i):
                    continue
                ci = comm[i]
                tot[ci] = tot.get(ci, 0.0) - deg_w[i]
                nb = {}
                for j, w in adjw[i].items():
                    cj = comm[j]
                    nb[cj] = nb.get(cj, 0.0) + w
                best_c, best_gain = ci, 1e-12
                for c, w in nb.items():
                    gain = w - tot.get(c, 0.0) * deg_w[i] / m2
                    if gain > best_gain:
                        best_c, best_gain = c, gain
                comm[i] = best_c
                tot[best_c] = tot.get(best_c, 0.0) + deg_w[i]
                if best_c != ci:
                    moved += 1
            if not moved:
                break

        groups = {}
        for mid in ids:
            groups.setdefault(comm[mid], []).append(mid)
        by_id = {m["id"]: m for m in nodes}
        # 泛标签不参与命名（它们描述"怎么存的"，不是"关于什么"）
        generic_names = {g["name"] for g in generic_buckets if g["kind"] == "标签"}
        for root, members in groups.items():
            if len(members) < CLUSTER_MIN_SIZE:
                continue
            # 簇名要有信息量。实测退化有三种：① `episode`/`fact` 这类 kind 兜底值
            # （每条记忆都有，等于没名字）；② 纯数字标签（`3`、`77`）；③ 单字标签。
            # 所以先只在"像人话"的标签里挑，挑不到就用**簇内最重要的那条记忆**的
            # 摘要命名——那至少能让用户认出"这一簇讲的是什么"。
            cnt = {}
            for mid in members:
                for t in (by_id[mid].get("tags") or []):
                    t = str(t).strip()
                    if t in generic_names:
                        continue
                    if len(t) < 2 or t.isdigit():
                        continue
                    cnt[t] = cnt.get(t, 0) + 1
            label = ""
            if cnt:
                top = max(cnt.values())
                # 同频时取更长的那个（信息量更大），再按字典序保证确定性
                label = sorted([t for t, c in cnt.items() if c == top],
                               key=lambda x: (-len(x), x))[0]
            if not label:
                head = max(members, key=lambda mid: _num(by_id[mid].get("importance"), 0.5))
                gist = (by_id[head].get("gist") or "").strip()
                # 会话摘要类记忆的 gist 常以 "user：" / "assistant：" 开头，
                # 那是来源标记不是内容，当簇名很难看，先剥掉。
                import re as _re2
                gist = _re2.sub(r"^(user|assistant|system|工具)\s*[:：]\s*", "", gist,
                                flags=_re2.IGNORECASE).strip()
                label = (gist[:14] + "…") if len(gist) > 14 else (gist or "记忆簇")
            cid = "c_" + format(_stable(label or root), "x")
            communities.append({
                "id": cid,
                "label": label or "记忆簇",
                "size": len(members),
                "members": members,
                "hue": _stable(label or root) % 360,
            })
            for mid in members:
                cluster_of[mid] = cid
        communities.sort(key=lambda c: -c["size"])
    except Exception as exc:  # noqa: BLE001 —— 聚类失败降级为"没有簇"，不影响出图
        log_event("growth", f"联想图聚类失败：{exc}", level="warn")
        communities, cluster_of = [], {}

    # ---------------------------------------------------------------- 分层社区（第二层）
    # 第一层（Louvain）切出 20+ 个细簇，数量太多、颜色用不过来。再对这些**簇**跑一次
    # Louvain，得到 3~8 个"大类"——这就是语义缩放的骨架：
    #   缩远 → 看大类（"记忆分几块"）；拉近 → 看细簇（"这块里分几组"）。
    super_of = {}
    try:
        if len(communities) >= 3:
            cids = [c["id"] for c in communities]
            node2c = dict(cluster_of)
            cw = {}
            for e in edges:
                if e["src"] == persona_id or e["dst"] == persona_id:
                    continue
                ca, cb = node2c.get(e["src"]), node2c.get(e["dst"])
                if not ca or not cb or ca == cb:
                    continue
                w = float(e.get("weight") or 0)
                if w < CLUSTER_MIN_W:
                    continue
                k = (ca, cb) if ca < cb else (cb, ca)
                cw[k] = cw.get(k, 0.0) + w
            cadj = {c: {} for c in cids}
            for (a, b), w in cw.items():
                cadj[a][b] = cadj[a].get(b, 0.0) + w
                cadj[b][a] = cadj[b].get(a, 0.0) + w
            cdeg = {c: sum(cadj[c].values()) for c in cids}
            cm2 = sum(cdeg.values()) or 1.0
            ccomm = {c: c for c in cids}
            ctot = dict(cdeg)
            for _p in range(10):
                moved = 0
                for a in sorted(cids, key=lambda x: -cdeg[x]):
                    if not cadj.get(a):
                        continue
                    ca = ccomm[a]
                    ctot[ca] = ctot.get(ca, 0.0) - cdeg[a]
                    nb = {}
                    for b, w in cadj[a].items():
                        cb = ccomm[b]
                        nb[cb] = nb.get(cb, 0.0) + w
                    best, bg = ca, 1e-12
                    for cb, w in nb.items():
                        g = w - ctot.get(cb, 0.0) * cdeg[a] / cm2
                        if g > bg:
                            best, bg = cb, g
                    ccomm[a] = best
                    ctot[best] = ctot.get(best, 0.0) + cdeg[a]
                    if best != ca:
                        moved += 1
                if not moved:
                    break
            l2_groups = {}
            for c in cids:
                l2_groups.setdefault(ccomm[c], []).append(c)
            size_of = {c["id"]: c["size"] for c in communities}
            cid2parent = {}
            for root, members in l2_groups.items():
                if len(members) < 2:
                    continue          # 单独成不了大类
                top = max(members, key=lambda c: size_of.get(c, 0))
                pid = "g_" + format(_stable(top), "x")
                for c in members:
                    cid2parent[c] = pid
            for c in communities:
                if c["id"] in cid2parent:
                    c["parent"] = cid2parent[c["id"]]
            for mid, cid in node2c.items():
                if cid in cid2parent:
                    super_of[mid] = cid2parent[cid]
    except Exception as exc:  # noqa: BLE001 —— 第二层失败就只保留第一层
        log_event("growth", f"联想图分层社区失败：{exc}", level="warn")
        super_of = {}

    # ---------------------------------------------------------------- 双时态 + 边证据
    # 双时态（借 Zep / Graphiti 的 bi-temporal 模型）：一条关联不是"永远成立"的，
    # 它有生效窗口。用记忆自己的时间戳推：
    #   t_from = 两端 created 的较大者（两边都写下了，才可能"相关"）
    #   t_to   = 任一端 forgotten_at（被淡忘即失效）；被取代（superseded_by）也算失效
    # 时间轴视图按 t_from/t_to 过滤，就能回答"那个时间点我知道什么、它们怎么连的"。
    by_id_full = {m["id"]: m for m in nodes}
    for e in edges:
        a = by_id_full.get(e["src"]) or {}
        b = by_id_full.get(e["dst"]) or {}
        ca = int(_num(a.get("created"), 0))
        cb = int(_num(b.get("created"), 0))
        e["t_from"] = max(ca, cb) or None
        fa = int(_num(a.get("forgotten_at"), 0))
        fb = int(_num(b.get("forgotten_at"), 0))
        e["t_to"] = ((min(fa, fb) if (fa and fb) else (fa or fb)) or None)
        e["superseded"] = bool(a.get("superseded_by") or b.get("superseded_by"))
        # 默认是真实关联；下面 merge/boot/anchor 分支会改写
        e.setdefault("evidence", "real")
        # ---- 边证据：把"为什么连这一条"写成一句人话 ----
        # v6.41.35：给边标**证据强度**，让用户分清"真关联"与"为连通而补的桥接线"。
        # 实测 446 条边里 181 条（41%）是"连通合并"，它们只说明"这两条被算法连上了"，
        # 并不说明"它们真的相关"——原来的 why 文案容易让人误以为是证据。
        # real = 真实关联（共享实体/标签、手工连线、人格接入）
        # bridge = 桥接补线（merge/boot），前端画得更淡
        if e.get("anchor"):
            e["why"] = "人格接入点：它是联想度最高的记忆之一"
            e["evidence"] = "real"
        elif e.get("merge"):
            e["why"] = "桥接补线（仅为连通性）：这一小簇原本与主图断开，按稀有词最近邻接上，不代表内容相关"
            e["evidence"] = "bridge"
        elif e.get("boot"):
            cnt = e.get("shared_rare")
            e["why"] = ((f"桥接补线（仅为连通性）：与它共享 {cnt} 个稀有词" if cnt
                         else "桥接补线（仅为连通性）：按稀有词最近邻接上"))
            e["evidence"] = "bridge"
        elif e.get("auto"):
            names = e.get("shared_names") or []
            e["why"] = (("共享 " + "、".join(names[:3]) + ("…" if len(names) > 3 else ""))
                        if names else f"共享 {e.get('shared', 1)} 个标签/实体")
        else:
            e["why"] = f"手工连线（{e.get('relation') or '相关'}）"

    return {
        "nodes": [{"id": m["id"], "gist": m.get("gist") or heuristic_gist(m.get("text", "")),
                   "kind": m.get("kind", ""), "layer": m.get("layer", "hippo"),
                   "pinned": bool(m.get("pinned")),   # v6.31.6：图谱「★永久」筛选依赖此字段
                   "importance": _num(m.get("importance"), 0.5),
                   # v6.41.33：图谱上色改读"实际重要度"（原始重要度 × 强度折扣）。
                   # 用户反馈："重要记忆会降记忆强度，降到一定程度就把重要程度改低点，
                   # 不然联想老是红色"。实测 26 条强度 0.07~0.35 的仍按 0.8+ 画成红色。
                   "effective_importance": _eff_imp(m),
                   "emotion": m.get("emotion", ""),
                   "recency": round(retention(m), 2),
                   # 时间轴视图与双时态都用它：这条记忆"什么时候存在的"
                   "created": int(_num(m.get("created"), 0)),
                   "forgotten_at": int(_num(m.get("forgotten_at"), 0)) or None,
                   "superseded": bool(m.get("superseded_by")),
                   # 主题簇 id（不在任何簇里 = None）；前端据此上色 / 画簇标签
                   "community": cluster_of.get(m["id"]),
                   # 分层社区：一层是细簇，二层是它属于哪个大类
                   "community_l1": cluster_of.get(m["id"]),
                   "community_l2": super_of.get(m["id"])} for m in nodes],
        "edges": edges,
        # 簇摘要：前端在簇中心画标签（LOD），点标签可只看该簇
        "communities": [{"id": c["id"], "label": c["label"], "size": c["size"],
                         "hue": c["hue"], "parent": c.get("parent")} for c in communities],
        "connected": len({e["src"] for e in edges} - {persona_id}
                         | {e["dst"] for e in edges} - {persona_id}),
        # 闸门透明化：面板要能说"为什么这么少"，而不是让人以为丢数据了
        "stats": {
            "nodes": len(nodes),
            "edges": len(edges),
            "manual": manual_edges,
            "auto_candidates": len(pair_weight),
            "auto_kept": len(kept),
            "generic_ratio": ratio,
            "max_degree": maxdeg,
            "generic_buckets": generic_buckets[:12],
            "generic_bucket_count": len(generic_buckets),
            "hide_isolated": bool(hide_isolated),
            "isolated_hidden": isolated_hidden,
            # v6.41.57：因 min_importance 闸门被隐藏的条数（面板显示"已隐藏 N 条不重要"）
            "hidden_unimportant": _hidden_unimportant,
            "min_importance": (None if min_importance is None else float(min_importance)),
            # 自举边 = 孤立记忆靠"稀有词重叠"接进网的边；anchor = 人格接入点
            "boot_edges": len(boot_edges),
            "boot_orphans": len(orphan_ids),
            "anchors": len(anchors),
            "merged": merged,
            "communities": len(communities),
            "orphans": orphan[:8],
            "orphan_count": len(orphan),
        },
    }
