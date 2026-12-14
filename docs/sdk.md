# 灵枢 SDK（lingshu-core）

把灵枢的记忆 / 情绪 / 人格引擎嵌进你自己的 Python Agent。

```bash
pip install lingshu-core
```

```python
import lingshu_core as ls
ls.remember("用户偏好函数式风格", kind="preference")
for rec, score, why in ls.recall("代码风格", k=5):
    print(round(score, 3), rec["text"])
```

## 为什么单独做成 SDK

技能版（`lingshu-skill`）是给 DSH / Trae 这类宿主用的，靠 SKILL.md 描述 + CLI 调用。
但很多人想把「会遗忘、会被访问续命、会自己长人格」的这层能力直接嵌进自己的 Agent 循环里，
这时候需要的是一个 `import`。

## 包装层设计（为什么没重写引擎）

引擎有 147 个扁平模块（`import memory` 风格），依赖 `brain.py` 的双向命名空间合并。
改成包内相对导入等于把整个引擎拆一遍，风险远大于「发个 SDK」这件事本身。

所以 SDK 用**零侵入包装**：

1. 构建时 `build_core.py` 把 `scripts/*.py` 复制进 `lingshu_core/_mods/`；
2. `import lingshu_core` 时把该目录插到 `sys.path` 最前；
3. 对外只暴露一份小而稳的 API。

**引擎一行没改**，SDK 行为与技能版逐字一致。

## API

| 函数 | 说明 |
|---|---|
| `set_home(path)` | 切换记忆库目录（须在任何读写之前调用） |
| `home()` | 当前库路径 |
| `remember(text, kind=, importance=, tags=)` | 写入一条记忆，返回 `(record, status)` |
| `recall(query, k=8, **kw)` | 模糊回忆，返回 `[(record, score, part)]` |
| `forget(ids, action=)` | 批量操作：`discard` / `delete` / `pin` / `unpin` |
| `load_all()` | 三层热层全部记录 |
| `stats()` | 库概览（总数 / 分层 / 保留率 / 使用率） |
| `mood_now()` | 此刻心情（valence / arousal / label / active） |
| `feel(name, intensity=, why=)` | 记一次情绪波动 |
| `load_persona()` / `save_persona(p)` | 读 / 写人格 |
| `dream(force=False)` | 做梦：巩固 + 抽象 |
| `housekeeping()` | 日常维护 |
| `engine()` | 拿到原始 `brain` 模块，需要更深控制时用 |
| `version()` | SDK 版本 |

## 已知限制

`_mods` 会被注入 `sys.path`。若你的进程里还有别的同名顶层模块
（`memory` / `core` / `emotion` / `dream` / `growth`），可能冲突。
那种情况请用子进程隔离，或只通过 `ls.engine()` 访问、不要裸 `import memory`。

## 构建与发布

```bash
python build_core.py            # 暂存 + 构建 sdist/wheel 到 dist/
python build_core.py --stage    # 只暂存，不构建
python build_core.py --clean    # 清掉暂存目录
python -m twine upload dist/*   # 发布到 PyPI
```

`lingshu_core/_mods/` 是生成物，已在 `.gitignore` 里排除。

## 返回值约定

| API | 返回 |
|---|---|
| `remember(...)` | `(record, status)`；`status` ∈ `created` / `conflict` / `superseded` |
| `recall(query, k)` | `[(record, score, breakdown), ...]`，按 score 降序；`breakdown` 是分项评分 dict |
| `stats()` | 概览 dict（`total` / `hippo` / `cortex` / `dust` / …） |
| `mood_now()` | `{label, intensity, valence, arousal, active, ...}` |
| `forget(ids, action)` | `{updated, requested, action, skipped_pinned, review_counts}` |
| `load_all()` | 记忆 dict 列表 |
| `load_persona()` | 人格 dict（`identity` / `traits` / `likes` / `drives` …） |

## MCP Server（可选组件）

把灵枢当 MCP 记忆后端接进任何 MCP 兼容宿主（Claude Desktop、Cline 等）。

```bash
pip install lingshu-core mcp
python mcp_server.py            # stdio 传输
```

记忆库位置用环境变量 `BRAIN_MEMORY_HOME` 控制。

暴露的工具：

| 工具 | 说明 |
|---|---|
| `remember(text, kind, importance, tags)` | 存一条长期记忆 |
| `recall(query, k)` | 模糊回忆（相关度+近期性+重要性+联想） |
| `load_all(limit)` | 列出热层全部记忆 |
| `forget(ids, action)` | discard / delete / pin / unpin |
| `stats()` | 库概览 |
| `mood_now()` | 此刻心情 |
| `feel(name, intensity, why)` | 记一次情绪波动 |
| `load_persona()` | 读人格 |
| `dream(force)` | 做梦：巩固+抽象 |
| `housekeeping()` | 日常维护 |
| `library_info()` | 库路径+版本（排障） |

每个工具返回简短字符串（LLM 友好），内部异常兜底成错误文本，绝不打断宿主。
