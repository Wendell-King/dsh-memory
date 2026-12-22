# 看板调研与借鉴（2026-12）

目标：为 dsh 的本地记忆系统做一张能长期看的可视化看板，横屏优先，同时适配手机/平板/电脑的局域网访问。

## 重点参考

| 项目 | 核心呈现 | 我们借鉴了什么 |
|---|---|---|
| [dsh-Memory-Galaxy](https://github.com/leesingx/dsh-Memory-Galaxy)（截图里的“记忆银河”） | 纯 Canvas 2D 旋臂星系；核心长期记忆在银心，短期记忆沿旋臂向外；7 种颜色对应 7 类记忆；拖动旋转/缩放；底部 0~365 天“遗忘推演”滑杆 | 星系布局、颜色=记忆类型、核心/外圈的分层、遗忘推演、搜索压暗非命中、俯视/自转/标签/重置、右侧星点分布与状态 |
| [xiyuecho/dsh-memory-galaxy](https://github.com/xiyuecho/dsh-memory-galaxy) | 每条记忆带生命周期：未闭环 `pending`、疤痕 `scar`、承诺 `promise`、普通衰减；`score = importance × (1+0.5·ln(1+hits)) × 0.5^(天数/半衰期)`；hits 越多越热 | 四态生命周期与热度公式、归档阈值、把“遗忘”画出来而不只是删掉 |
| [mcp-memory-service](https://github.com/doobidoo/mcp-memory-service) | Web Dashboard 八个标签（Dashboard/Search/Browse/Documents/Manage/Analytics/Quality/API Docs）；交互式知识图谱；自主整理、信念与冲突 | 多标签信息架构（银河/记忆/会话/检索/审计/设置）、知识图谱、矛盾与取代关系、备份/导入导出 |
| [claude-mem](https://github.com/thedotmack/claude-mem) | 本地 Worker + SQLite；观察/会话摘要；“search 索引 → timeline → get 详情”的渐进检索；My Work 实时看板 | 渐进式详情、会话时间线、注入/审计记录、按项目聚合 |
| [Memorix](https://github.com/AVIDS2/memorix) | SQLite 单一真源 + 可重建视图（FTS5/LanceDB）；双时间（validFrom/validUntil/supersededBy）；可审计 Markdown 投影；TUI + Web Dashboard | 单一真源、双时间字段、审计可读、后台 reflection、SLEEP 式空闲整理 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | 文档/分块管理、解析进度、检索测试与引用 | 知识库文档列表/分块、检索实验室（查看分数与注入预览） |
| [Mem0 / OpenMemory](https://github.com/mem0ai/mem0) | 多信号融合（语义+BM25+实体+时间）；ADD-only 与并发写入 | 混合检索与 RRF、检索分数拆解、只增不删+时间取代 |
| [Cognee](https://github.com/topoteretes/cognee) / [MemoryOS](https://github.com/BAI-LAB/MemoryOS) | session memory → distill → permanent；短期/中期/长期分层 | 会话结束异步蒸馏、冷热分层 |

## 我们最终落地的信息架构

1. **银河**（默认）：Canvas 2D 星图 + 左右玻璃面板 + 底部遗忘滑杆。
2. **记忆**：类别/状态/归档过滤、分页卡片、编辑抽屉（内容、类别、状态、重要度、钉住、忘记）。
3. **会话**：会话列表、轮次文本、摘要、本会话注入日志。
4. **检索**：混合检索分数拆解、真实注入预览（预算内）。
5. **审计**：注入 token/比例、任务队列与错误、活动流。
6. **设置**：预算、生命周期、LLM 开关、重建索引、整理、备份、导出、局域网地址。

## 视觉与交互取舍

- 银河采用 7 种颜色的固定映射：核心金、事实青、决策紫、待办红、经验绿、会话蓝、文档灰白。
- 布局由记忆强度和留存决定：`pinned`/`core` 在核心区，其余按热度排序沿 3 条对数螺旋向外，越弱越靠外。
- 遗忘滑杆把 `heat / base` 映射为清晰/模糊/影子/沉底四档，仅本地重算，不写库。
- 为了手机/平板性能：DPR 上限 2、30fps 目标、自动降级（帧耗时 > 26ms 时跳过极暗星）、低端设备只绘可见区域；无任何第三方运行时依赖。
- 局域网：worker 绑 `0.0.0.0:3847`，令牌通过 `?token=` 首次登录后写 HttpOnly Cookie；同一 WiFi 下手机/平板/电脑直接打开。

