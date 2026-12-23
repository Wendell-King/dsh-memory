# dsh-memory · 本地离线记忆系统

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

![记忆银河看板](docs/preview.png)

> 预览图使用脱敏示例数据；仓库不包含本地数据库、模型权重、个人会话记录或看板令牌。

为 DeepSeek Harness (dsh) 提供的本地长期记忆与知识库：

- **全局一个库**：跨工作区、跨会话检索；每条记忆带 `scope`（`global` / `project:<id>` / `session:<id>`），写入时按作用域隔离，去重与冲突只在本作用域内合并。
- **本地向量 + 关键词 + 重排**：`bge-m3`（ONNX int8，1024 维）+ SQLite FTS5，RRF 融合后按查询覆盖率、实体重叠、质量、置信度、热度和作用域重排；低相关候选有阈值，不会硬凑结果。
- **零外部 token 的记忆维护**：规则抽取 + 本地 Qwen2.5-3B-Instruct（默认）或 Qwen3-4B-Instruct-2507（可选）后台蒸馏；不调用任何外部 LLM。
- **LLM 整理调度**：每 8 轮或会话结束触发一次，只有在 CPU 占用 ≤ 60%、可用内存 ≥ 1200MB 时才真正启动；高负载会延迟，超过 10 分钟且内存仍高于硬下限时强制整理，避免长期不更新。
- **自动捕获 + 自动召回**：dsh Cordis 插件在回合结束时把对话交给后台任务，在每轮第一步之前按预算注入一段记忆索引。
- **单主 Agent 自我记忆**：当前只启用一个主 Agent；记忆分为 `self` / `user` / `episodic` / `procedural` / `working` / `relationship`；规则和本地 LLM 会从对话中自动提取、去重和替代。人格核心短小、常驻、版本化并默认手动锁定（`persona_source=manual`）；后台反思只提交候选，不自动重写人格核心。
- **单一人格、三种场景模式**：日常管家（butler）、现场副驾（field）、安全官（safety）由任务和风险自动选择，只改变节奏、细节和确认行为，不产生三个人格或三套记忆。
- **离线声音层**：只从用户本人消息学习表达规则和少量示例，不调用外部模型；显式反馈（“模板味太重/短一点/别列点”）下一轮生效，隐式反馈重复后才生效；声音块单独预算、版本化、可回滚，示例可在看板停用或删除。仓库里的示例全部为虚构样例。
- **预算可控**：单轮注入上限默认 450 tokens、硬上限 600（均可在设置里调整）；人格核心不会因动态记忆被挤掉，声音块、用户记忆、Agent 自我记忆分别受预算约束；每次注入的 token 记入 `inject_log`，看板可查。
- **生命周期与记忆块**：`normal` 衰减、`pending` 升温、`scar` 不衰减、`promise` 到期升温；记忆分为 `core` / `working` / `episodic` / `reference`，核心块优先注入，支持钉住、归档、软删除。
- **写入质量与失效**：记录质量/置信度；显式替代语句（“改成”“不再使用”等）会把旧记忆标记为 `superseded_by` 并退出检索，保留历史；`search(..., as_of=...)` 可回查旧时间点。
- **轻量知识图谱**：从内容抽取 URL、仓库、路径、端口、文件和显式术语，建立实体与记忆的关联，并与相似记忆边一起用于实体加权和一跳图扩展。
- **可视化看板**：记忆银河（Canvas 星图与 3D 投影，可搜索、筛选、翻转、缩放、遗忘推演 ±365 天）、记忆浏览（含记忆块/质量/替代状态）、会话时间线、检索实验室、注入/任务审计、设置与备份。
- **随 dsh 启停**：插件随 dsh 内核加载并监督 Python worker；worker 退出后自动重启；数据都在 SQLite，重启即恢复。

## 架构

```
dsh 内核
 ├─ dsh-memory-plugin (Cordis)
 │    ├─ session/event / turn-stopping → capture_turn（异步任务）
 │    ├─ agent/pre-step → retrieve → 注入 <memory-index>（每轮一次）
 │    └─ 监督 Python worker：崩溃/退出自动重启
 ├─ dsh-mcp-client(memory) → python -m dsh_memory mcp（stdio 代理）
 └─ worker（Python，单例）
      ├─ MemoryStore（SQLite WAL + FTS5 + 向量）
      ├─ bge-m3 ONNX 嵌入
      ├─ 任务队列（规则抽取、会话摘要、LLM 蒸馏、归档、重建索引）
      ├─ 本地 Qwen 蒸馏（独立线程，空闲卸载）
      └─ HTTP 看板 + REST API（默认 0.0.0.0:3847，带访问令牌）
```

所有组件通过 `~/.dsh/memory/worker.sock` 通信；worker 是单例，MCP 和插件共用同一个进程与模型。

## 仓库结构

```
dsh_memory/       Python 包：存储、嵌入、检索、蒸馏、worker、MCP、CLI、看板静态文件
plugin/           dsh Cordis 插件与 bundle patch
scripts/          install.sh、download_models.py
tests/            unittest（python3 -m unittest discover -s tests）
docs/             调研笔记与看板预览图
```

## 安装

```bash
cd dsh-memory
bash scripts/install.sh --with-models --with-llm
```

克隆仓库后执行上面这一条，脚本会安装 Python 依赖、把 `plugin/` 作为 link 依赖装进 web profile、把 `dsh-memory-plugin` 加入 `dsh.profile.bundles`、下载本地模型，并备份原 `package.json` 与 `cordis.patch.yml`。`--with-llm` 会安装 `llama-cpp-python`；如果那台机器不方便编译，可以先不写它，规则抽取和检索仍可用，之后再单独补。

只安装插件、不下载模型：

```bash
bash scripts/install.sh
```

模型下载约 2.7GB（bge-m3 约 570MB、Qwen2.5-3B 约 2.1GB），需要网络和磁盘；模型默认落在 `~/.dsh/memory/models`，不需要手动改路径。下载脚本在 `scripts/download_models.py`，也可以单独重跑。

安装后在 dsh 里重启 web 引擎（dsh-go App 里重启/重开即可）加载插件。首次启动会自动生成：

- `~/.dsh/memory/dashboard-token`（看板令牌）
- `~/.dsh/memory/dashboard-url.txt`（含令牌的局域网地址）
- `~/.dsh/memory/logs/worker.log`

不需要单独启动守护进程；插件会在 dsh 启动时拉起 worker。也可以手动启动看板：

```bash
python3 -m dsh_memory dashboard
# 或
python3 -m dsh_memory worker --http-port 3847
```

## 模型

| 用途 | 模型 | 位置 |
|---|---|---|
| 嵌入 | `onnx-community/bge-m3-ONNX` int8（约 570MB） | `~/.dsh/memory/models/bge-m3-onnx` |
| 后台整理（默认） | `Qwen2.5-3B-Instruct` Q4_K_M（约 2.1GB） | `~/.dsh/memory/models/qwen2.5-3b-instruct/Qwen2.5-3B-Instruct-Q4_K_M.gguf` |
| 后台整理（可选，更慢更强） | `Qwen3-4B-Instruct-2507` Q4_K_M（约 2.5GB） | 设置 `DSH_MEMORY_LLM_MODEL=...` 指向该 gguf |

下载脚本：`scripts/download_models.py`（使用 hf-mirror，可重试）。本地 LLM 只在后台蒸馏时加载，空闲 5 分钟后释放内存；设置里 `llm_enabled=0` 可关闭（关闭后仍可用规则抽取）。

## CLI

```bash
python3 -m dsh_memory init
python3 -m dsh_memory add "用户喜欢简洁直接的答案。" --kind core --pin
python3 -m dsh_memory search "用户喜欢什么风格" --top 5 --details
python3 -m dsh_memory search "看板端口" --context --budget 300   # 注入预览
python3 -m dsh_memory list --limit 20
python3 -m dsh_memory forget 12
python3 -m dsh_memory ingest ~/notes --scope global
python3 -m dsh_memory backfill --limit-sessions 40
python3 -m dsh_memory stats
python3 -m dsh_memory export --out backup.json
python3 -m dsh_memory reindex
python3 -m dsh_memory embed-test
```

## MCP 工具（`mcp__memory__*`）

`memory_search`、`memory_add`、`memory_get`、`memory_update`、`memory_forget`、`memory_stats`、`memory_ingest`。

模型指令（随 MCP initialize 发送）：涉及用户偏好、历史决策、项目配置时先 `memory_search`；用户要求记住或出现明确长期信息时 `memory_add`；不要写入密码/密钥/验证码。

## 看板

打开 `~/.dsh/memory/dashboard-url.txt` 里的地址（或 `http://<手机IP>:3847/?token=<令牌>`）。同一局域网内的手机、平板、电脑都能访问；首次用令牌建立 HttpOnly Cookie。

页面：

- **银河**：核心记忆在银心，短期记忆沿旋臂向外；7 种颜色对应 7 类记忆；默认俯视视角，上下拖动可翻转；搜索高亮、类别筛选、拖动/缩放；闲置 10 秒后低速自动旋转；控制板默认收起；遗忘推演 -365~+365 天；右侧分布与状态。
- **记忆**：按类别/记忆块/状态/归档过滤；列表和详情显示质量、置信度、实体、替代关系；点开编辑、钉住、忘记。
- **会话**：会话列表、轮次文本、会话摘要、每轮注入记录。
- **检索**：混合检索结果与分数、覆盖率、实体加权、记忆块和质量；生成真实注入预览（受预算限制）。
- **Agent**：查看自动提取的主 Agent 自我、情景、程序、工作和关系记忆；编辑或恢复内置人格核心并查看版本；查看离线声音画像、表达规则、示例、反馈和回滚。
- **审计**：注入日志（token/比例）、任务队列（可能失败的 LLM 任务）、最近活动。
- **设置**：预算、生命周期、重建索引、整理、备份、导出、局域网地址。

## dsh-go 原生入口

插件在 dsh-go App 的「设置 › 插件」里显示为「记忆库」。输入框上方有「记忆库」胶囊；「全部功能 › 插件」里也有一个入口卡片。面板会显示记忆总数、活跃数、注入 token、嵌入模型、会话和任务，并提供「复制看板链接」。看板本身是独立网页，复制链接后在浏览器打开。

## 关键配置（`~/.dsh/memory` 的 meta 表，设置页可改）

| key | 默认 | 说明 |
|---|---|---|
| `inject_budget_tokens` | 450 | 单轮注入上限 |
| `inject_max_tokens` | 600 | 单轮硬上限 |
| `inject_voice_enabled` | 1 | 是否注入声音风格层 |
| `inject_voice_budget_tokens` | 160 | 声音层 token 上限 |
| `inject_voice_examples` | 3 | 最多注入的用户表达示例 |
| `inject_top_k` | 5 | 最多注入条数 |
| `inject_min_score` | 0.45 | 最低融合分数 |
| `inject_min_sim` | 0.55 | 最低向量相似度（无词面命中时） |
| `search_min_relevance` | 0.28 | 检索结果最低重排分数 |
| `search_min_semantic` | 0.45 | 无语义覆盖时的最低向量相似度 |
| `retention_half_life_days` | 30 | 普通记忆半衰期 |
| `archive_after_days` | 14 | 归档判定天数 |
| `archive_below_heat` | 0.6 | 归档热度阈值 |
| `llm_enabled` | 1 | 是否启用本地 LLM 蒸馏 |
| `llm_trigger_turns` | 8 | 每多少轮触发一次 LLM 整理 |
| `llm_cpu_max_percent` | 60 | LLM 启动的最高 CPU 占用 |
| `llm_mem_min_available_mb` | 1200 | LLM 启动的最低可用内存（MB） |
| `llm_check_interval_seconds` | 5 | 资源不满足时的检查间隔 |
| `llm_max_defer_seconds` | 600 | 最长延迟后尝试强制整理 |
| `dashboard_token` | 自动生成 | 看板令牌 |

## 数据与备份

- 数据库：`~/.dsh/memory/memory.db`（WAL）
- 仓库只提交代码、文档和虚构示例，不包含本地数据库、真实会话原文、声音样本导出、模型权重、备份或令牌；文档和测试里的表达样本均为虚构样例。
- 备份：设置页“备份数据库”，写入 `~/.dsh/memory/backups/memory-YYYYmmdd-HHMMSS.db`
- 导出：设置页“导出 JSON”或 `python3 -m dsh_memory export --out backup.json`
- 软删除：`forget` 只标记 `deleted_at` 并移出检索，保留审计；物理删除可在备份后按需处理。

## 自启动与恢复

- **不需要 systemd / 独立守护**（proot 环境没有 systemd）。
- Cordis 插件随 dsh 进程加载，调用 `ensureWorker()`；每 10 秒检查一次 Unix socket，worker 崩溃/退出时按 1s→30s 退避重启。
- MCP 代理也通过同一个 worker.sock 调用；如果插件未加载，MCP 首次启动会拉起 worker（detach）。
- 整个 App 被系统杀掉后，由 dsh 自启动重新拉起插件和 worker；数据库在 SQLite 中恢复。
- 插件卸载/进程退出时会请求 worker 优雅停止，再兜底 `SIGTERM`/`SIGKILL`。

## 已知边界

- 规则抽取偏保守（只收明确偏好/身份/“记住”/明确待办）；更多语义由后台 Qwen 蒸馏补充。
- 本地 3B 蒸馏在手机 CPU 上约需 1–3 分钟/会话，4B 更慢；任务在独立线程运行，不阻塞对话；可在设置里关闭 `llm_enabled`，或用 `DSH_MEMORY_LLM_MODEL` 换模型。
- 注入预算按插件侧估算的上下文大小记录 ratio（随上下文线性缩放，最低 100 tokens），真实消耗看板的 `inject_log` tokens。
- 同一会话内已注入过的记忆不会重复注入；旧注入文本仍保留在会话记录中（由 dsh 的上下文整理处理），因此长会话的实际占用会略高于单轮注入 token 统计。
- 看板走 HTTP + 令牌；同一局域网使用，默认绑定 `0.0.0.0`，令牌保存在本机文件中。

## License

This project is licensed under the **MIT + NO CLAUDE License (MITNC-1.0)**, a source-available license derived from MIT. It grants MIT-style permissions to everyone except Anthropic, PBC and its affiliates, personnel acting on its behalf, and Anthropic-operated crawlers, training/evaluation pipelines, products, and internal research models. See [LICENSE](LICENSE) for the full text.

The project adopts MITNC to align with the open-source community's stance against Anthropic's restrictions on public LLM pretraining research while keeping its own internal research models unrestricted. MITNC is not an OSI-approved open-source license.
