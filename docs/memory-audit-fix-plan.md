# 记忆系统审计与修复规划（脱敏版）

本报告中的运行数字、会话片段和查询样例均为已脱敏的示例；不包含真实用户记忆、真实会话 ID、生产数据库路径或令牌。

## 1. 审计结论

系统链路是通的：自动捕获、规则抽取、本地 LLM 蒸馏、向量检索、FTS5 混合检索、注入预算和看板都在工作，新会话能够拿到旧记忆。主要问题不是服务稳定性，而是**召回精度**和**来源隔离**。

脱敏快照：

- 观察期内 worker 稳定运行，数据库完整性检查通过，任务队列没有失败或积压。
- 活跃记忆约百条，全部有向量；实体和关联图正常。
- 注入总量保持在预算内，平均注入长度没有超过硬上限。
- 新会话有注入记录，跨会话复用有实际案例。
- 本地 LLM 蒸馏按资源门槛执行，CPU 高时会延迟，不产生失败任务。
- 日志中的异常主要是连接重置和 GPU 设备发现警告，没有任务失败。

## 2. 问题清单

### P1（高）召回噪声

示例现象：某个项目查询中混入了测试、语音、视频等其他主题的记忆；部分查询没有记忆条目，只保留人格和声音层。原因可能是：

1. 项目查询中的实体、仓库名和英文专名没有强制的词面或实体门槛，语义向量会把泛偏好带进来。
2. 全局偏好、会话摘要和当前项目记忆共用一个候选池，缺少按场景的层级降权。
3. 默认注入阈值偏宽。
4. 没有记忆条目不一定错误，但说明高置信命中的覆盖不足。

### P1（高）来源隔离不严

示例现象：助手结论可以被规则路径写入用户层，长期会污染“用户偏好”和“用户事实”。LLM 蒸馏原则上只提取用户信息，但规则路径仍有这个入口。

### P2（中）审计字段不准

示例现象：新回合已经完成抽取，但 `turns.processed` 仍显示未处理。当前新链路不靠这个字段工作，所以不影响抽取；它会让后续审计误判。旧回填路径会更新该字段，新 worker 路径没有更新。

### P2（中）重复和低价值记忆

LLM 蒸馏会生成近似重复的条目，也会出现“保持良好沟通、确保用户满意”这类空泛的 Agent 情景记忆。重复会占用注入预算并增加噪声。

### P3（低）声音样本持续增长

声音层示例没有自动淘汰或代表样本精选，长期会膨胀，也会让最新几条过度代表用户风格。

### 已确认不是问题

- 任务积压、数据库损坏、向量缺失、LLM 任务失败：观察期内均未发现。
- 资源门槛：CPU 高时延迟蒸馏是预期行为。
- 新会话注入：有注入记录，也有跨会话复用案例。

## 3. 开源项目与理论参考

Star 数为 2026-12-24 查询值，会变化。

| 项目/理论 | 可借鉴的点 | 对本项目的用法 |
|---|---|---|
| [Mem0](https://github.com/mem0ai/mem0)（约 70.9k） | 写入前查上下文、去重、实体关联、语义+关键词+实体+时间混合检索、按 user/agent/run 隔离 | 强制 owner/scope 隔离；查询实体先过滤；写入先查重 |
| [Letta / MemGPT](https://github.com/letta-ai/letta)（约 25.8k） | `persona.md`、`human.md` 与深层记忆分层；根目录常驻、深层按需；Git 版本化；后台 dreaming | 保持人格核心短而常驻；反思放后台；不要把记忆堆进人格 |
| [Graphiti / Zep](https://github.com/getzep/graphiti)（约 33.9k） | 时间知识图谱：事实有有效期、来源 episode、增量更新、历史查询 | 为记忆边加有效期和来源；冲突时保留历史，不覆盖原始记录 |
| [Cognee](https://github.com/topoteretes/cognee)（约 34.2k） | 自托管知识图谱、本体、可解释检索；本地小模型可运行 | 只用轻量 SQLite 图扩展；不引入重型图数据库 |
| [Generative Agents](https://github.com/joonspk-research/generative_agents)（约 22.5k） | 近因、相关性、重要性检索；经历→反思→计划 | 保持热度和重要性重排；反思由后台任务做 |
| [MemOS](https://github.com/MemTensor/MemOS)（约 12.7k） | 记忆 OS 分层、异步摄取、反馈纠错、记忆立方隔离；已有 DSH 集成经验 | 借鉴分层和反馈闭环；不替换现有 SQLite/本地模型底座 |
| [A-MEM](https://github.com/agiresearch/A-mem)（约 1.2k） | Zettelkasten 式动态索引、写时自动连边、记忆演化 | 写记忆时生成摘要/实体/关联边；只做轻量规则版 |

理论参考：

- MemGPT：分层记忆与快/慢记忆交换（arXiv:2310.08560）
- Generative Agents：检索、反思、计划三段式（arXiv:2304.03442）
- MemoryBank：艾宾浩斯遗忘曲线与记忆强化（arXiv:2305.10250）
- A-MEM：动态索引、链接和记忆演化（arXiv:2502.12110）
- Zep：时间知识图谱与历史有效性（arXiv:2501.13956）
- MemOS：记忆操作系统与生命周期管理（arXiv:2507.03724）

## 4. 修复规划

### 阶段 0：建立可比较的基线

建立本地评测集，覆盖项目查询、偏好查询、跨会话查询、闲聊和无记忆查询；人工标注应命中的 memory id 与不相关记忆。记录 Precision@5、Recall@5、无关注入率、空注入率、跨会话命中率、重复率和来源污染数。评测集只放本地，不进仓库；文档只放虚构样例。

### 阶段 1：先修确定性错误

1. 用户层只从用户 authored 消息提取；关闭 assistant 文本进入用户层的路径。
2. 忽略自动生成的消息包装，如 `<goal_round>`、system/goal 提示、工具输出。
3. `extract_turn` 成功后更新 `turns.processed`。
4. 在 `source_json` 中加入 `source_kind` 和 `review_state`。
5. 增加单元测试，断言自动包装和 assistant 文本不会生成用户画像记忆。

### 阶段 2：收紧检索

1. 查询先清洗，提取显式实体。
2. 项目查询满足词面或实体命中之一，再允许语义分参与。
3. 全局偏好只在无项目实体或偏好查询时参与。
4. 用评测集调整 `inject_min_score`、`inject_min_sim` 和 top-k。
5. 没有高置信命中时，只注入人格和声音层。
6. 注入日志记录 query hash、实体、候选分数和接受/拒绝原因。

### 阶段 3：来源、时间和图关系

1. 记录每条记忆的来源角色、会话、回合和确认状态。
2. 给记忆关联边增加有效期和来源。
3. 写入时先查重和找关联，再判断补充、替代、冲突。
4. 反思放在后台、低频、资源门槛之后；本地 LLM 只做压缩、归纳和候选生成，不直接改人格核心。

### 阶段 4：清理与声音层

1. 增加 `memory_doctor` 后台任务：合并近重复、归档低价值/过期条目、保留被用户确认的条目。
2. 声音示例改为代表性少量样本：按场景覆盖选择，旧样本可停用但不删除历史。
3. 对 Agent 情景记忆做低价值过滤。

### 阶段 5：看板和验收

看板增加：空注入率、无关注入样例、来源分布、跨会话命中、重复率、未处理审计字段、资源延迟任务。验收标准：

- 新会话跨会话命中率提高，人工标注的无关注入率下降至少 50%。
- 用户画像中 assistant 来源为 0；`processed` 与抽取任务一致。
- 资源门槛不变，LLM 任务不产生新的失败或长期积压。
- 现有单元测试通过；新增来源隔离、自动包装过滤、检索门槛测试。
- 本地模型、SQLite、离线运行不变，不引入云 API 或重型图数据库。

## 5. 本地适配原则

当前环境是 Android proot、8 核 CPU、无可用 GPU，默认本地 Qwen2.5-3B-Instruct、bge-m3 ONNX int8、SQLite WAL/FTS5，可用内存约 3–4GB。因此：

- 规则和 SQLite 先做，LLM 只做后台反思和候选生成。
- 不引入 Neo4j、云端向量库、外部 embedding/rerank API。
- 可选的本地 reranker 先评测再决定。
- 继续沿用 CPU 和内存门槛；修复检索不要挤占这层预算。

## 6. 已实施的修复（脱敏记录）

- 用户记忆抽取关闭 assistant 文本；自动包装不再进入用户抽取和声音学习。
- `extract_turn` 成功后更新 `processed`；历史标记已补正。
- 查询清理、实体门槛、低语义分硬门槛和更高的默认语义阈值已部署。
- `inject_log` 增加 query hash、词项、实体查询标志和候选 debug 字段；不保存原始查询文本。
- 历史助手来源的用户记忆已迁到 Agent 的 episodic/procedural；内容保留，迁移前备份到本机备份目录。
- 已生成用户 core 记忆人工审核表；确认后按表降级了 4 条，未删除。
- 增加了本地评测脚本和只读 `memory_doctor` 报告脚本；只读报告不自动合并或停用。

仍需后续处理：

- 用户 core 记忆审核结果已执行，后续新增 core 仍需人工复核。
- 近重复自动合并、低价值记忆自动清理、声音样本淘汰和后台任务尚未实施。
- 记忆关联边的时间有效性尚未实施。

## 7. 参考链接

- Mem0: https://github.com/mem0ai/mem0
- Letta: https://github.com/letta-ai/letta
- Graphiti: https://github.com/getzep/graphiti
- Cognee: https://github.com/topoteretes/cognee
- Generative Agents: https://github.com/joonspk-research/generative_agents
- MemOS: https://github.com/MemTensor/MemOS
- A-MEM: https://github.com/agiresearch/A-mem
- MemGPT: https://arxiv.org/abs/2310.08560
- Generative Agents paper: https://arxiv.org/abs/2304.03442
- MemoryBank: https://arxiv.org/abs/2305.10250
- A-MEM paper: https://arxiv.org/abs/2502.12110
- Zep paper: https://arxiv.org/abs/2501.13956
- MemOS paper: https://arxiv.org/abs/2507.03724
