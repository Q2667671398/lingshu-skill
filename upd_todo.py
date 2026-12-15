import io
p = "docs/待办-记忆质量改进.md"
s = io.open(p, encoding="utf-8").read()
s = s.replace("- [ ] **MQ-001｜P0｜本地记忆回归集 + 基线脚本**",
              "- [x] **MQ-001｜P0｜本地记忆回归集 + 基线脚本**（v6.40.1 完成基础设施）")
s = s.replace("  - 验收：能给出基线分；改 `mem_recall.py` 前后可对比",
              "  - 验收：能给出基线分；改 `mem_recall.py` 前后可对比\n"
              "  - **已完成**：`scripts/mem_bench.py`（gen/run/--baseline/--compare，跌幅>5pp 返回 1）\n"
              "  - **待办**：`测试/bench/qa.jsonl` 当前 30 条是**自动草稿**（命中 16.7%，题干是原文硬拼，\n"
              "    不自然），需人工改写成真问题后才是有意义的回归集")
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("done")
