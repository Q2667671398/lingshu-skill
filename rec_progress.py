import subprocess, sys
msg = (
    "灵枢【教训自动联想】与【卦象升级】的调研+实现进度（2026-12-14）："
    "**调研结论（两份外部材料）**：①Mem0 抽取管线=查已有→抽事实→去重+向量→**抽实体**，"
    "关键洞察是主流方案不存抽象主题标签而存结构化字段（实体/类别/促成因素），可检索可聚合；"
    "②可检索事故复盘库(devopsaitoolkit)提出两种失败模式：检索失败（事故时没空翻40份文档）"
    "与趋势盲区（单看是孤例、横看才发现6/11起同源），解法是每份复盘带**一致的、可搜索的元数据**。"
    "→ 据此定方向：教训要存**症状签名**（报错码/异常名/现象）而非主题词，因为下次出问题时手里拿的是报错文本。"
    "**已实现(v6.35.6)**：新增 scripts/lesson_extract.py（extract_symptoms/classify/extract_tags/enrich，纯函数不碰磁盘），"
    "mem_lesson.add_lesson 自动写入 symptoms/category/tags 三个字段，老条目无字段仍兼容（实测3条含老条目全部正常读）。"
    "**待办**：②prior/recall 检索纳入 symptoms/tags（未做）；③卦象升级=shape_audit 的64格分布目前只输出不利用，"
    "要加**跨时间对比**（哪些格在膨胀=幻觉沉淀/数据腐化）对应'趋势盲区'；④错卦目前只做方向标注，可补'反向召回'。"
    "**灵枢卦象现状（查证）**：错卦=否定极性(memory.py:2706/mem_recall.py:844)，shape_audit.py=六爻位64格体检；"
    "docs/借鉴-易经与古典算法.md 已不存在但README有完整记录。"
    "**关键边界**：已有诚实负面结论——易经字面'当位/得中/有应'在真库306条上违规率100%/75%/74%，是伪精度；"
    "『易经给的是编码与变换，不是判据』，升级不可滑回套字面规则。"
)
r = subprocess.run([sys.executable, "scripts/brain.py", "remember", msg,
                    "--kind", "episode", "--importance", "8",
                    "--tags", "教训自动联想,卦象,shape-audit,调研,待办"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
print((r.stdout or "").strip()[-140:])
