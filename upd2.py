import io
p = "docs/待办-记忆质量改进.md"
s = io.open(p, encoding="utf-8").read()
s = s.replace("- [ ] **MQ-002｜P0｜时间有效性（双时间轴）**",
              "- [x] **MQ-002｜P0｜时间有效性（双时间轴）**（v6.40.1 完成核心机制）")
s = s.replace("  - 验收：能回答「上个月他的称呼是什么」并给出旧值 + 失效时间",
              "  - 验收：能回答「上个月他的称呼是什么」并给出旧值 + 失效时间\n"
              "  - **已完成**：`make_record` 写 `valid_from`/`valid_to`；`recall(history=)` 过滤已失效；\n"
              "    CLI `recall --history`；旧数据（484 条无此字段）按 created 兜底=一直有效，行为不变\n"
              "  - **实测**：失效记录默认召回不含、`--history` 时含（PASS）\n"
              "  - **待办**：还缺「被 superseded_by 时自动写 valid_to」——现在两者是分开的")
s = s.replace("- [ ] **MQ-003｜P0｜事实级冲突消解（改口）**",
              "- [ ] **MQ-003｜P0｜事实级冲突消解（改口）**（⚠ 调研文档低估了现状，见下）")
s = s.replace("  - 验收：20 组单槽变更用例，检索只返回最新值，旧值可按时间查到",
              "  - 验收：20 组单槽变更用例，检索只返回最新值，旧值可按时间查到\n"
              "  - **⚠ 现况订正（v6.40.1 核查）**：`superseded_by` **早已存在且在跑** ——\n"
              "    实测 71/1154 条已带该标记；`memory.py` 冲突裁决、`dream.py` 自动打标、\n"
              "    `recall` 默认跳过被取代者、`mem_sub fix-links` 清死链，整条链路都有。\n"
              "    真正缺的是**时间边界**（→ MQ-002）和**同槽位语义判定**（jaccard 对 Alice→Bob 不敏感）")
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("待办已更新")
