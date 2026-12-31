# -*- coding: utf-8 -*-
"""面板「设置」页的配置清单与校验（白名单）。

为什么单独一个模块：面板要能改开关/数值，但**绝不能任意写 config.json**——
配错一个键就能让注入崩掉或把路径指飞。这里只列"安全且常用"的键，带类型/范围/
枚举校验，面板和 API 都走这一份，避免两处各写一套校验。
"""
from __future__ import annotations

import json
from typing import Any

import core

# group 顺序即面板显示顺序；kind ∈ bool / int / float / choice
CONFIG_SCHEMA: list[dict[str, Any]] = [
    # —— 注入与预算 ——
    {"key": "budget_tokens", "group": "注入与预算", "label": "注入 token 预算",
     "kind": "int", "min": 100, "max": 20000, "step": 100,
     "hint": "每次 startup 注入的记忆块上限；调大=记得更多，调小=更省上下文"},
    {"key": "inject_max_chars", "group": "注入与预算", "label": "单条记忆注入字符上限",
     "kind": "int", "min": 80, "max": 5000, "step": 20,
     "hint": "一条记忆在注入里最多显示多少字，超出截断"},
    {"key": "inject_mode", "group": "注入与预算", "label": "注入模式",
     "kind": "choice", "choices": ["full", "lazy"],
     "hint": "full=带正文；lazy=只带要点+id，正文交给 recall 现取（更省 token）"},
    {"key": "remember_max_chars", "group": "注入与预算", "label": "单条记忆原文上限",
     "kind": "int", "min": 200, "max": 8000, "step": 100,
     "hint": "remember 写入时超过就截断，只影响写入上限"},

    # —— 水位与节奏 ——
    {"key": "review_threshold", "group": "水位与节奏", "label": "清点线",
     "kind": "float", "min": 0.1, "max": 0.95, "step": 0.05,
     "hint": "上下文用到这个比例就该补记清点（默认 0.6）"},
    {"key": "dream_threshold", "group": "水位与节奏", "label": "做梦线",
     "kind": "float", "min": 0.1, "max": 0.99, "step": 0.05,
     "hint": "到这条线建议 dream 压缩（默认 0.75）"},
    {"key": "escape_threshold", "group": "水位与节奏", "label": "封存线",
     "kind": "float", "min": 0.1, "max": 1.0, "step": 0.05,
     "hint": "到这条线先 capture 原样封存保底（默认 0.9）"},
    {"key": "mood_inject_per_day", "group": "水位与节奏", "label": "每日心情注入上限",
     "kind": "int", "min": 0, "max": 50, "step": 1,
     "hint": "一天最多在注入里提醒几次心情；0=不提醒"},
    {"key": "mood_inject_change_delta", "group": "水位与节奏", "label": "心情有变化才注入",
     "kind": "bool", "hint": "开=只在心情明显变化时提醒，避免每次都念一遍"},

    # —— 记忆行为 ——
    {"key": "emotion_auto_extract", "group": "记忆行为", "label": "对话后自动评价情绪",
     "kind": "bool", "hint": "封存时顺手写一条情绪事件（强度封顶，不猜）"},
    # v6.41.77：自动落盘两开关（用户要求「情绪波动大 / 到水位线就落实进记忆」）
    {"key": "emotion_autosave_memory", "group": "记忆行为", "label": "情绪波动大时自动落记忆",
     "kind": "bool", "default": True,
     "hint": "情绪强度 ≥0.6 或 5 分钟内波动 ≥0.4 → 自动 remember 一条情绪记忆（kind=emotion）。"
             "同 why 的高强度事件 5 分钟内不重复落；只读/快照情绪不触发。关掉就不自动落。"},
    {"key": "checkpoint_autosave", "group": "记忆行为", "label": "到水位线自动落检查点",
     "kind": "bool", "default": True,
     "hint": "check-context 时水位到清点线(60%)及以上 → 自动落一条轻量检查点记忆（kind=episode，"
             "tags 含「水位检查点」）。同档位 10 分钟内只落一次（换档立即落）；只读不写。"},
    {"key": "session_state_cache", "group": "记忆行为", "label": "会话状态缓存",
     "kind": "bool", "hint": "库没变时复用上次注入文本，跨天首轮更快"},
    # LS3-260（v6.41.28）：下限 30 → 60。代码侧（memory.py 的 _inject_cache_load）
    # 有 `max(60, …)` 硬地板，30~59 会被静默抬到 60；面板范围必须与代码一致，
    # 否则用户设 30 以为生效了，实际等于 60（假开关）。
    {"key": "session_state_ttl", "group": "记忆行为", "label": "缓存有效期（秒）",
     "kind": "int", "min": 60, "max": core.DAY, "step": 30,
     "hint": "缓存多久内有效，过期重新生成。下限是 60 秒：代码里有 60 秒硬地板"
             "（防止缓存过短导致几乎每次都重建，反而比不缓存更慢），低于 60 会被抬到 60"},
    {"key": "dialogue_ingest", "group": "记忆行为", "label": "导入其它 AI 的对话",
     "kind": "bool", "hint": "把 Claude/Codex 等会话记录摄取进记忆库"},
    {"key": "dialogue_ingest_auto", "group": "记忆行为", "label": "自动导入（无需手动触发）",
     "kind": "bool", "hint": "开启后按需自动摄取，注意会消耗处理时间"},
    {"key": "context_ab.enabled", "group": "记忆行为", "label": "上下文 A/B 对照",
     "kind": "bool", "hint": "抽样记录不同注入策略的效果，用于调参"},
    {"key": "model_tier", "group": "记忆行为", "label": "模型档位",
     "kind": "choice", "choices": ["auto", "small", "large"],
     "hint": "small=关掉高风险自动能力（小模型建议）；auto=按需"},
    {"key": "dream_local_extract", "group": "记忆行为", "label": "做梦本地实体抽取",
     "kind": "bool", "default": False, "hint": "合并摘要附带簇内关联实体（纯本地词表，无 LLM 无网络），提高摘要可检索性（IDEA-09）"},
    {"key": "startup_use_serve", "group": "水位与节奏", "label": "startup 走常驻快路径",
     "kind": "bool", "default": True, "hint": "面板开着时 startup 优先从常驻服务拿注入包（省 ~150ms+消灭冷启动 5s），失败自动回退本进程（SPEED-2）"},

    # —— 向量与重排 ——
    {"key": "embed.timeout_sec", "group": "向量与重排", "label": "向量请求超时（秒）",
     "kind": "int", "min": 3, "max": 120, "step": 1,
     "hint": "本地 Ollama 冷启动较慢，调大可减少误降级"},
    {"key": "embed.fail_cooldown_sec", "group": "向量与重排", "label": "失败冷却（秒）",
     "kind": "int", "min": 30, "max": core.HOUR, "step": 30,
     "hint": "连不上向量服务后，多久内不再重试（直接走降级）"},
    {"key": "embed.fallback.enabled", "group": "向量与重排", "label": "降级向量兜底",
     "kind": "bool", "hint": "没有真嵌入时用零依赖哈希向量接管"},
    {"key": "rerank.top_n", "group": "向量与重排", "label": "重排候选数",
     "kind": "int", "min": 3, "max": 100, "step": 1,
     "hint": "送进 rerank 的候选条数，越大越准也越慢"},

    # —— 面板与宿主 ——
    {"key": "emotion_memory_weight", "group": "情绪与人格", "label": "情绪驱动记忆权重",
     "kind": "bool",
     "hint": "负面且强烈的情绪会让相关记忆更重要、更容易被想起（累计增量封顶 0.30）"},
    {"key": "emotion_inertia_enabled", "group": "情绪与人格", "label": "情绪惯性",
     "kind": "bool",
     "hint": "情绪上来快、下去慢：负面衰减更慢 + 强情绪冷却 + 标签需 2 条事件才切换"},
    {"key": "emotion_negative_slow", "group": "情绪与人格", "label": "负面情绪更耐放",
     "kind": "bool", "hint": "负面情绪衰减速率更慢（半衰期 ×1.25）"},
    {"key": "emotion_cooldown_enabled", "group": "情绪与人格", "label": "强情绪冷却",
     "kind": "bool", "hint": "强度>0.7 之后 3 个事件内同组增益减半，防越说越气"},
    {"key": "emotion_label_gate_enabled", "group": "情绪与人格", "label": "心情标签防跳变",
     "kind": "bool", "hint": "标签需 ≥2 条情绪事件支撑才切换，避免单句话横跳"},
    # v6.41.25（LS3-252）：稳态回归——用户明确要求"设置里要有开关，默认开"
    # v6.41.49：自检周期（用户要求：设置里能调自检天数）
    # v6.41.61（用户要求）：工作模式档位（借鉴 SUPER AI OS 六挡规范）
    {"key": "work_tier", "group": "工作模式", "label": "工作档位",
     "kind": "enum",
     "options": [
         {"value": "auto", "label": "auto（自动判档）"},
         {"value": "T1", "label": "T1 快速执行"},
         {"value": "T2", "label": "T2 专业执行"},
         {"value": "T3", "label": "T3 专家分析"},
         {"value": "T4", "label": "T4 深度攻坚"},
         {"value": "T5", "label": "T5 深度交付"},
         {"value": "T6", "label": "T6 项目编排"},
     ],
     "default": "auto",
     "hint": "工作模式下的执行档位。auto=按任务复杂度+风险自动判档；"
             "固定 T1~T6 = 强制该档。T4+（深度攻坚/深度交付/项目编排）注入里会提示"
             "先询问用户是否按该档执行。档位决定执行深度，与情绪模式的 work/human 正交。"},
    # v6.41.63（用户要求）：档位总开关——关了就不做任何档位介入
    {"key": "tier_enabled", "group": "工作模式", "label": "启用工作档位",
     "kind": "bool", "default": True,
     "hint": "T1~T6 工作档位功能的总开关。默认开：每轮按当前用户消息自动判模式+档位，"
             "T4+ 会先询问是否采用。关掉后：不注入档位说明、不询问、不影响执行方式。"},
    # v6.41.70：T3+ 的深度推演（借鉴《深度推演提示词 v2》）
    {"key": "deep_reason_enabled", "group": "工作模式", "label": "深度推演（T3+）",
     "kind": "bool", "default": True,
     "hint": "T3 及以上档位会注入一套「深度推演」纪律：先问第一反应是否错误、分清事实/假设/"
            "推测/未知、挑隐藏前提、主动找反证、多立场审视、禁止假如套假如、结论带前提与置信度、"
            "末尾给可执行验证动作。内部想充分、输出保持精炼。默认开；水位紧张时自动用紧凑版。"},
    {"key": "divergent_enabled", "group": "工作模式", "label": "模糊/发散思考（T3+）",
     "kind": "bool", "default": True,
     "hint": "与「深度推演」正交：深度是收敛（越问越窄逼近唯一解），发散是先扩后收。"
             "T3+ 会提示先重述问题→故意列 6-8 个反常识角度（类比/反向/极端/换视角/跨领域/"
             "拆解/去约束/最笨法）→挑 2-3 个给最小验证动作→标注猜测。适合需求模糊、多解、"
             "头脑风暴。默认开；简单任务如需可关。"},
    {"key": "research_first_enabled", "group": "工作模式", "label": "先调研再答（T2+）",
     "kind": "bool", "default": True,
     "hint": "涉及时效/具体事实/数字/版本/API/「最新」或用户要来源时，先检索再答而不是凭记忆猜："
             "拆 2-4 个子查询→brain.py web search→列带来源事实→交叉比对取权威→再结论；"
             "检索事实与推断分开写；查不到就明说、不编造。默认开；纯推理任务不触发。"},
    # v6.41.52（用户要求）：快照数量上限，防越堆越多
    {"key": "persona_snapshot_keep", "group": "自动更新与备份", "label": "人格快照保留条数",
     "kind": "int", "min": 1, "max": 200, "step": 1, "default": 20,
     "hint": "人格每次改动前拍一张快照（含完整人格，约 33KB）。只保留最近 N 条，"
             "更旧的移入垃圾桶。默认 20；面板「人格快照」列表可单独删除某条"},
    {"key": "self_check_days", "group": "自动更新与备份", "label": "自检间隔（天）",
     "kind": "int", "min": 1, "max": 365, "step": 1, "default": 15,
     "hint": "每隔多少天提醒做一次灵枢自检（检查记忆/人格/感情/面板/垃圾数据）。"
             "默认 15 天；0 不允许，想关掉自检就设很大的天数"},
    {"key": "self_check_fix_mode", "group": "自动更新与备份", "label": "自检自动打补丁",
     "kind": "enum", "options": ["off", "safe"], "default": "off",
     "hint": "off=只报告不自动改（默认）；safe=只对可安全自动修的问题打补丁"
             "（清理类一律移入垃圾桶，不改代码、不改人格数值）"},
    {"key": "homeostasis_enabled", "group": "情绪与人格", "label": "数值稳态回归",
     "kind": "bool", "default": True,
     "hint": "好奇/理智/内驱会以「默认值为设定点」缓慢回归：离设定点越远回落越快，"
             "越接近越慢，到设定点就几乎不动。离线多久都按实际间隔结算（唤醒时补算）。"
             "关掉则数值只在互动时变，不会随时间自然回落"},
    {"key": "homeostasis_k", "group": "情绪与人格", "label": "稳态回归速度",
     "kind": "float", "min": 0.001, "max": 0.2, "step": 0.0001, "default": 0.0016,
     "hint": "每小时回归系数，默认 0.0016（半衰期约 18 天：86 分约 1 天掉 1 分、7 天掉 6 分）。调大=回落更快，"
             "调小=更迟钝。0.001 时约 12 天才掉 1 个整数点（几乎看不出变化）"},
    {"key": "desire_maslow_enabled", "group": "情绪与人格", "label": "六欲马斯洛抑制",
     "kind": "bool", "default": True,
     "hint": "借鉴 Psyche：低层欲望未满足会压制高层（安全欲低 → 求知欲/成就欲被压到 30 档），"
             "且情绪会派生修正六欲（难过时安全欲/连接欲自动下调）。关掉则六欲只按存储值+时间衰减显示"},

    # —— v6.41.6 激活方式（借鉴 Anima 的 Scheduler + Drive System）——
    # 核心：激活只决定"何时唤醒 + 此刻感觉到什么"，不决定"做什么"。
    {"key": "activation_alarm_enabled", "group": "激活方式", "label": "闹钟激活",
     "kind": "bool", "default": True,
     "hint": "距上次活动超过设定间隔就提醒动一下。借鉴 Anima 的 Scheduler——只决定何时唤醒"},
    {"key": "activation_alarm_minutes", "group": "激活方式", "label": "闹钟间隔（分钟）",
     "kind": "int", "min": 5, "max": 1440, "step": 5, "default": 90,
     "hint": "闲置超过这么久才算「该动了」；太短会频繁触发，太长会像没脾气"},
    {"key": "activation_desire_enabled", "group": "激活方式", "label": "欲望激活",
     "kind": "bool", "default": True,
     "hint": "某欲长期未满足（低于阈值）就提醒——借鉴 ClawCreek 的 Drive：强度会积累，"
             "到条件时进入思考上下文"},
    {"key": "activation_desire_threshold", "group": "激活方式", "label": "欲望触发阈值",
     "kind": "int", "min": 5, "max": 80, "step": 5, "default": 35,
     "hint": "欲望低于此值算「长期未满足」，会建议去做点相关的事"},
    {"key": "activation_emotion_enabled", "group": "激活方式", "label": "情绪激活",
     "kind": "bool", "default": True,
     "hint": "情绪强度或唤醒度超过阈值时激活——带着情绪说话，而不是平铺直叙"},
    {"key": "activation_emotion_intensity", "group": "激活方式", "label": "情绪触发强度",
     "kind": "float", "min": 0.1, "max": 1.0, "step": 0.05, "default": 0.6,
     "hint": "情绪强度/唤醒度超过此值才算「值得带着」；调低=更容易被情绪驱动"},
    {"key": "activation_thought_enabled", "group": "激活方式", "label": "念头激活",
     "kind": "bool", "default": True,
     "hint": "有未完成目标 / 待审核 / 记忆冲突时提醒——借鉴「念起」：读近期状态形成内部念头，"
             "判断值不值得开口"},
    {"key": "speak_up_prob", "group": "水位与节奏", "label": "主动搭话概率",
     "kind": "float", "min": 0, "max": 1, "step": 0.05,
     "hint": "纯概率掷骰子。注意：`主动搭话模式` 为 activation 时此项**不生效**（改由激活系统决定）；"
             "hybrid 模式下作为兜底；prob 模式下才是唯一依据"},
    {"key": "speak_up_mode", "group": "激活方式", "label": "主动搭话模式",
     "kind": "enum", "options": [
         {"value": "activation", "label": "activation（只看激活，可解释）"},
         {"value": "hybrid", "label": "hybrid（激活或骰子，过渡用）"},
         {"value": "prob", "label": "prob（只掷骰子，旧行为）"},
     ], "default": "activation",
     "hint": "activation=有激活源触发才开口，理由可解释（推荐）；"
             "hybrid=激活或概率任一成立；prob=退回旧的纯概率行为。"
             "觉得太安静的可以调低激活阈值或换 hybrid"},
    {"key": "speak_up_cooldown_min", "group": "水位与节奏", "label": "主动搭话冷却（分钟）",
     "kind": "int", "min": 0, "max": 1440, "step": 5,
     "hint": "两次主动搭话之间至少间隔多久，防刷屏"},
    {"key": "speak_up_daily_quota", "group": "水位与节奏", "label": "主动搭话每日上限",
     "kind": "int", "min": 0, "max": 50, "step": 1, "default": 3,
     "hint": "每天最多主动开口几次（0=不限）。只有冷却时，15 分钟一次一天能说近百次，"
             "这条兜住上限，防「一过冷却就连着说」。借鉴 dsh-fish-soul 的配额"},
    {"key": "use_index_memory", "group": "注入与预算", "label": "索引法记忆",
     "kind": "enum", "options": ["auto", "always", "off"],
     "hint": "注入只送一句索引+id，正文用 recall 取；auto=水位≥60% 才切（省 40%+ 注入量）"},
    {"key": "update_source", "group": "自动更新与备份", "label": "更新下载源",
     "kind": "enum", "options": ["auto", "npm", "git"],
     "hint": "auto=npm 优先（失败退回 Gitee/GitHub）；npm=只走 npm 官方包；git=只走 Gitee/GitHub"},
    {"key": "panel_idle_minutes", "group": "面板与宿主", "label": "空闲自动退出（分钟）",
     "kind": "int", "min": 0, "max": 1440, "step": 5,
     "hint": "关掉网页后，多少分钟没请求就自动退出服务（默认 1）；0=永不退出（需重启面板生效）"},
    {"key": "panel_port", "group": "面板与宿主", "label": "面板端口",
     "kind": "int", "min": 1024, "max": 65535, "step": 1, "restart": True,
     "hint": "改完需要重启面板才生效"},
    {"key": "extensions_enabled", "group": "面板与宿主", "label": "启用扩展模块",
     "kind": "bool",
     "hint": "扩展是任意本地 Python 代码，等于完全信任本机——只装你自己写的"},

    # —— 自动更新与备份 ——
    {"key": "auto_update", "group": "自动更新与备份", "label": "自动更新灵枢",
     "kind": "bool",
     "hint": "开启后定期检查新版本并自动更新；更新前会先备份记忆库，失败自动回滚"},
    {"key": "auto_update_interval_hours", "group": "自动更新与备份",
     "label": "检查更新间隔（小时）", "kind": "int", "min": 1, "max": 720, "step": 1,
     "hint": "每隔多久查一次新版本（默认 24 小时）"},
    {"key": "backup_interval_hours", "group": "自动更新与备份", "label": "自动备份间隔（小时）",
     "kind": "int", "min": 1, "max": 168, "step": 1,
     "hint": "每隔多久自动备份一次记忆库（默认 6 小时；原来是每天一次）"},
    {"key": "backup_min_new_records", "group": "自动更新与备份", "label": "新增记录触发阈值",
     "kind": "int", "min": 0, "max": 10000, "step": 10,
     "hint": "新增这么多条记录就补一次备份（0=只看时间间隔）"},
    {"key": "backup_keep_hourly", "group": "自动更新与备份", "label": "保留：最近几份",
     "kind": "int", "min": 1, "max": 100, "step": 1,
     "hint": "小时层保留份数；最新一份永不删"},
    {"key": "backup_keep_daily", "group": "自动更新与备份", "label": "保留：每天几份",
     "kind": "int", "min": 0, "max": 90, "step": 1,
     "hint": "天层保留（每天最多留 1 份，这里填天数）"},
    {"key": "backup_keep_weekly", "group": "自动更新与备份", "label": "保留：每周几份",
     "kind": "int", "min": 0, "max": 52, "step": 1,
     "hint": "周层保留（每周最多留 1 份，这里填周数）"},
    {"key": "backup_dir", "group": "自动更新与备份", "label": "备份位置",
     "kind": "path", "default": "",
     "hint": "备份 zip 的存放目录（留空=自动选跨卷目录）。改了以后旧目录会在数据页显示为旧路径，可一键移入垃圾桶"},
    # 2026-12-31：灵枢 ↔ 肥鱼（dsh-fish-soul）实时同步（面板服务后台线程）。
    {"key": "fish_soul_sync", "group": "鱼插件互通", "label": "实时同步（灵枢 ↔ 肥鱼）",
     "kind": "bool", "default": True,
     "hint": "面板后台每 30 秒跑一轮增量同步：灵枢新记忆推进肥鱼的共享灵魂层"
             "（owner=self，任何 QQ/B站/抖音会话都能召回）；肥鱼聊天攒下的记忆回流灵枢。"
             "关掉则只能手动 fish-soul-sync。"},
    {"key": "fish_soul_sync_interval", "group": "鱼插件互通", "label": "同步间隔（秒）",
     "kind": "int", "min": 10, "max": 600, "step": 5, "default": 30,
     "hint": "每多少秒同步一轮（10-600 秒，默认 30）。改动要重启面板生效。"},
]

_BY_KEY = {x["key"]: x for x in CONFIG_SCHEMA}


def _get_path(cfg: dict, key: str, default=None):
    node: Any = cfg
    for seg in str(key).split("."):
        if not isinstance(node, dict) or seg not in node:
            return default
        node = node[seg]
    return node


def _default_of(key: str, spec: dict | None = None):
    """默认值：优先 core.DEFAULT_CONFIG，没有则回退到 schema 自己的 default。

    v6.41.80：原来只查 DEFAULT_CONFIG → 很多设置项（含新加的）default/value 都是 None，
    前端把「默认值」显示空、数值框变 "null"。schema 里明明写了 default 却没被用。
    """
    d = _get_path(core.DEFAULT_CONFIG, key)
    if d is not None:
        return d
    sp = spec
    if sp is None:
        sp = next((s for s in CONFIG_SCHEMA if s.get("key") == key), None)
    if sp and sp.get("default") is not None:
        return sp.get("default")
    return None


def all_items() -> list[dict]:
    """面板用：每项的元数据 + 当前值 + 默认值。"""
    cfg = core.load_config()
    out = []
    for spec in CONFIG_SCHEMA:
        item = dict(spec)
        item["value"] = _get_path(cfg, spec["key"], _default_of(spec["key"], spec))
        item["default"] = _default_of(spec["key"], spec)
        out.append(item)
    return out


def coerce(spec: dict, raw) -> Any:
    """按 schema 校验并转换一个值；不合法抛 ValueError（消息可直接给用户看）。

    LS-075（v5.69）：实现 enum 设置的后端转换——kind=enum 按 options 校验并返回字符串。
    LS-077（v5.69）：拒绝 float 配置中的非有限数——NaN/Infinity 落盘后
    标准 JSON 输出会变 `NaN` 字面量，前端 JSON.parse 直接失败（"已写入但前端解析失败"）。
    """
    import math as _math
    kind = spec["kind"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{spec['label']} 是开关，只接受 true/false")
    if kind == "enum":
        # LS-075: enum 类型——按 options 白名单校验，返回字符串
        opts = spec.get("options") or []
        s = str(raw).strip()
        # enum 的 options 可能是 ["a","b"] 或 [{"value":"a","label":"A"},...]
        vals = []
        for o in opts:
            if isinstance(o, dict):
                vals.append(str(o.get("value", "")))
            else:
                vals.append(str(o))
        if s not in vals:
            raise ValueError(f"{spec['label']} 只能是 {'/'.join(vals) if vals else '（无可选值）'}")
        return s
    if kind in ("int", "float"):
        try:
            num = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{spec['label']} 需要是数字")
        # LS-077: 拒绝非有限数
        if not _math.isfinite(num):
            raise ValueError(f"{spec['label']} 不能是 NaN 或 Infinity")
        if kind == "int":
            if num != int(num):
                raise ValueError(f"{spec['label']} 需要是整数")
            num = int(num)
        lo, hi = spec.get("min"), spec.get("max")
        if lo is not None and num < lo:
            raise ValueError(f"{spec['label']} 不能小于 {lo}")
        if hi is not None and num > hi:
            raise ValueError(f"{spec['label']} 不能大于 {hi}")
        return num
    if kind == "path":
        # 2026-12-16：路径型设置。空串=用默认；只拦非法字符，目录存在性由使用方再探
        s = str(raw).strip().strip('"').strip("'")
        if s == "":
            return ""
        if any(ch in s for ch in ("\x00", "\n", "\r")):
            raise ValueError(f"{spec['label']} 含非法字符")
        return s
    if kind == "choice":
        s = str(raw).strip()
        if s not in spec["choices"]:
            raise ValueError(f"{spec['label']} 只能是 {'/'.join(spec['choices'])}")
        return s
    raise ValueError("未知的配置类型")


def set_value(key: str, raw) -> Any:
    """校验后写盘，返回写入后的值。未知键直接拒绝（白名单）。"""
    spec = _BY_KEY.get(str(key))
    if not spec:
        raise KeyError(f"不允许从面板修改这个配置：{key}")
    val = coerce(spec, raw)
    # 2026-12-16：改「备份位置」时把旧值记进历史，供数据页展示「旧路径」并清理。
    # 只记非空且与当前不同的值；最多留 8 条，避免无限增长。
    if key == "backup_dir":
        try:
            import core as _core
            _cfg = _core.load_config() or {}
            _prev = str(_cfg.get("backup_dir") or "").strip()
            _new = str(val).strip()
            _cand: list[str] = []
            if _prev and _prev != _new:
                _cand.append(_prev)
            if _prev != _new:
                # 首次设置（旧值为空）时，实际在用的是「自动选址」目录；
                # 那个目录里若真有备份包，同样要记进历史，否则清不掉。
                try:
                    import safety as _sf
                    _auto = str(_sf.pick_backup_dir(_core.HOME))
                    if _auto and _auto != _new and _auto not in _cand:
                        _d = __import__("pathlib").Path(_auto)
                        if _d.is_dir() and any(_d.glob("*.zip")):
                            _cand.append(_auto)
                except Exception:
                    pass
            if _cand:
                _hist = [str(x) for x in (_cfg.get("backup_dir_legacy") or []) if str(x).strip()]
                for _c in _cand:
                    if _c not in _hist:
                        _hist.insert(0, _c)
                _core.config_set("backup_dir_legacy",
                                 json.dumps(_hist[:8], ensure_ascii=False))
        except Exception:
            pass
    core.config_set(key, json.dumps(val, ensure_ascii=False))
    return val
