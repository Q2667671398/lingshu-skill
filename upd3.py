import io
from pathlib import Path
p = Path("docs/待办-记忆质量改进.md")
s = io.open(p, encoding="utf-8").read()
s = s.replace("- [ ] **MQ-003｜P0｜事实级冲突消解（改口）**（⚠ 调研文档低估了现状，见下）",
              "- [x] **MQ-003｜P0｜事实级冲突消解（改口）**（v6.40.2 完成语义判定）")
s = s.replace("    真正缺的是**时间边界**（→ MQ-002）和**同槽位语义判定**（jaccard 对 Alice→Bob 不敏感）",
              "    真正缺的是**时间边界**（→ MQ-002）和**同槽位语义判定**（jaccard 对 Alice→Bob 不敏感）\n"
              "  - **已完成（v6.40.2）**：`scripts/mem_slot.py` 槽位模板检测\n"
              "    （name/job/city/age/gender/partner/phone/email 八种单值槽位）\n"
              "    实测 jaccard 在改口场景全失效（0.25~0.40，低于 0.55 下限）；\n"
              "    槽位法正确识别五种改口，且**不误伤**爱好/同值/不同槽位/普通句\n"
              "    接入 `remember`：用户亲口改口 → 立即取代 + 写 `valid_to`；AI 来源 → 进待审\n"
              "    测试 `test_slot_change.py` ALL PASS；真实库基准 -0.0pp 无退化")
s = s.replace("- [ ] **MQ-007｜P0｜作废标记与 assoc 负边语义统一**",
              "- [ ] **MQ-007｜P0｜作废标记与 assoc 负边语义统一**（部分：valid_to 已与被取代联动）")
io.open(p, "w", encoding="utf-8", newline="").write(s)

# 升版本
NEW = "6.40.2"
for rel in ("package.json", "manifest.json"):
    q = Path(rel); t = io.open(q, encoding="utf-8").read()
    t2 = t.replace('"version": "6.40.1"', '"version": "%s"' % NEW, 1)
    if t2 != t: io.open(q, "w", encoding="utf-8", newline="").write(t2); print(rel, "->", NEW)
for rel in ("SKILL.md", "SKILL-lite.md", "SKILL-tiny.md"):
    q = Path(rel); t = io.open(q, encoding="utf-8").read()
    t2 = t.replace("version: 6.40.1", "version: %s" % NEW, 1)
    if t2 != t: io.open(q, "w", encoding="utf-8", newline="").write(t2); print(rel, "->", NEW)
q = Path("README.md"); t = io.open(q, encoding="utf-8").read()
t2 = t.replace("当前版本 **v6.40.1**", "当前版本 **v%s**" % NEW, 1)
if t2 != t: io.open(q, "w", encoding="utf-8", newline="").write(t2); print("README ->", NEW)
