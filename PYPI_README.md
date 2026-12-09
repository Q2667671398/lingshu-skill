# lingshu-core · 灵枢 SDK

**给任意 AI Agent 装上脑启发式长期记忆、人格与情绪系统。本地运行 · 纯 Python · 零运行时依赖**

```bash
pip install lingshu-core
```

```python
import lingshu_core as ls

ls.remember("用户偏好函数式风格，讨厌深层类继承", kind="preference")
ls.remember("项目用 pnpm 而非 npm，workspace 更好用")

for rec, score, why in ls.recall("代码风格", k=5):
    print(round(score, 3), rec["text"])
```

---

## 它和「向量库 + RAG」有什么不同

多数 Agent 记忆方案只有存和取两层。灵枢多做了三件人脑本来就会做的事：

| 机制 | 说明 |
|---|---|
| **分层遗忘** | `hippo`（短快写快忘）→ `cortex`（长期巩固）→ `dust`（淡忘）→ `archive`（冷归档）。艾宾浩斯衰减由每条的 `stability` 决定，**被访问就续命**。 |
| **模糊回忆** | 不是纯相似度排序，而是「相关度 + 近期性 + 重要性 + 联想扩散」四路合成。问「上次那个部署的事」也能捞到，即使字面不匹配。 |
| **巩固与抽象** | `dream()` 把短期经历压缩成长期记忆与可复用结论；反复出现的东西自动升层。 |

额外还有：情绪衰减模型、人格特质与喜恶的自演化、永久记忆（`pin` 保护不衰减不归档不回收）。

## 快速开始

```python
import lingshu_core as ls

rec, status = ls.remember("用户是后端出身，偏好显式错误处理")
print(rec["id"], status)        # status ∈ created / conflict / superseded

print(ls.stats()["total"])      # 总记忆条数
print(ls.mood_now()["label"])   # 此刻心情
```

默认记忆库在 `~/.brain-memory`。每个 Agent 一个独立库：

```python
ls.set_home("./brains/agent-alice")   # 必须在首次读写之前调用
```

或者纯用环境变量：`BRAIN_MEMORY_HOME=/data/alice-brain python my_agent.py`

## 接进自己的 Agent 循环

```python
import lingshu_core as ls

def build_context(user_input: str, k: int = 6) -> str:
    hits = ls.recall(user_input, k=k)
    if not hits:
        return ""
    lines = [f"- {rec['text']}" for rec, _score, _why in hits]
    mood = ls.mood_now()
    return (
        f"【长期记忆 · 与你相关的 {len(lines)} 条】\n" + "\n".join(lines) +
        f"\n\n【当前心情】{mood.get('label')}（强度 {mood.get('intensity', 0):.0%}）"
    )

def after_turn(user_input: str) -> None:
    ls.remember(f"用户说：{user_input}", kind="episode")

# 每天或每 N 轮跑一次
ls.dream()
ls.housekeeping()
```

## API

| 函数 | 说明 |
|---|---|
| `set_home(path)` | 切换记忆库目录（须在任何读写之前） |
| `home()` | 当前库路径 |
| `remember(text, kind=, importance=, tags=)` | 写入一条记忆 |
| `recall(query, k=8)` | 模糊回忆 |
| `forget(ids, action=)` | 批量淡忘 / 删除 / 置顶（`discard` / `delete` / `pin` / `unpin`） |
| `load_all()` | 三层热层全部记录 |
| `stats()` | 库概览 |
| `mood_now()` | 此刻心情 |
| `feel(name, intensity=, why=)` | 记一次情绪波动 |
| `load_persona()` / `save_persona(p)` | 读 / 写人格 |
| `dream(force=False)` | 做梦：巩固 + 抽象 |
| `housekeeping()` | 日常维护 |
| `engine()` | 原始 `brain` 模块，需要更深控制时用 |
| `version()` | SDK 版本 |

## 返回值约定

| API | 返回 |
|---|---|
| `remember(...)` | `(record, status)`；`status` ∈ `created` / `conflict` / `superseded` |
| `recall(query, k)` | `[(record, score, breakdown), ...]`，按 score 降序 |
| `stats()` | 概览 dict（`total` / `hippo` / `cortex` / `dust` / …） |
| `mood_now()` | `{label, intensity, valence, arousal, active, ...}` |
| `forget(ids, action)` | `{updated, requested, action, skipped_pinned, review_counts}` |
| `load_persona()` | 人格 dict（`identity` / `traits` / `likes` / `drives` …） |

## 设计取舍（给要读源码的人）

引擎有 147 个扁平模块（`import memory` 风格），依赖 `brain.py` 的双向命名空间合并。把它们改成包内相对导入等于把整个引擎重拆一遍——风险远大于「发个 SDK」这件事本身。

所以 SDK 用**零侵入包装**：构建时把 `scripts/*.py` 复制进 `lingshu_core/_mods/`，导入时把该目录插到 `sys.path` 最前面。**引擎一行没改**，SDK 行为与技能版逐字一致。将来引擎真拆包了，这里只需换实现、API 不变。

代价：`_mods` 会被注入 `sys.path`。同一进程里若还有别的同名顶层模块（`memory` / `core` / `emotion`），可能冲突——那种情况请用子进程隔离，或只经 `ls.engine()` 访问。

## 兼容性

- Python **3.9+**，只用标准库，**零运行时依赖**
- 记忆库是纯 JSONL：人类可读、可 diff、可手工修
- 默认不做网络请求

## License

MIT
