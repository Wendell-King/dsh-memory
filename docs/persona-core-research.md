# 人格核心：开源社区高赞项目调研

调研时间：2026-12-23。GitHub 星标数来自当天 GitHub API，数字会变化。这里把“人格核心”定义为：Agent 的稳定身份、角色、价值观、边界和与人的关系；它和用户事实记忆、情景记忆、声音/风格层分开。

## 一、先看结论

高赞项目里，“人格”通常不是一个会自己越写越长的记忆库，而是三类东西的组合：

1. **一个短小、始终进入上下文的 persona 核心**：Letta 的 `persona.md`、Generative Agents 的 `scratch.json` 中的 `innate/learned/currently/lifestyle`、SillyTavern 的角色卡字段。
2. **独立于人格的经历和反思记忆**：Generative Agents 的 associative memory / reflection，Letta 的 MemFS 深层目录和 dreaming，Mem0 的提取式长期记忆。
3. **少量表达示例**：SillyTavern 的角色卡示例对话和第一条消息，用来固定“说话像谁”，不是用来存事实。

真正把“人格核心”当成**可长期维护对象**的项目，主要是 Letta 和 Generative Agents；Mem0、CrewAI 更像记忆层或静态角色配置。SillyTavern 的价值不在“自动演进”，而在角色卡结构简单、用户可控、示例对语气影响大。

对本项目最重要的三点：

- 人格核心应短小并常驻上下文，经历、教训、关系细节放到外层记忆。
- 人格核心应版本化、可人工纠错；自动反思优先改经历/程序/声音层，不自动重写核心。
- “像用户”的表达示例应归入 voice/style 层，不要塞进 persona 核心，否则会让人格和风格混在一起。

## 二、项目对比

| 项目 | 星标 | 人格核心怎么表示 | 是否会自动演进 | 记忆/反思 | 主要启示 |
|---|---:|---|---|---|---|
| Letta（MemGPT） | 约 25.8k | MemFS 根目录 `persona.md`，YAML frontmatter + 文本；根目录文件每轮注入 | 可以编辑，且有后台 dreaming；但核心仍是一个可审阅文件 | `human.md`、深度目录、Git 版本、后台 dreaming | 核心短小常驻；版本化；反思放后台；深层记忆按需加载 |
| Generative Agents | 约 22.5k | `scratch.json`：name/age/innate/learned/currently/lifestyle 等 | 通过 reflection 和记忆流持续变化 | 观察记忆、反思、按 recency/relevance/importance 检索 | 人格基础状态和行为记忆分开；反思会把经历提炼成更高层判断 |
| SillyTavern | 约 37.1k | 角色卡：name、description、personality、scenario；V2 增加 system prompt、post-history instructions、alternate greetings、character book | 主要是用户编辑，不是自动人格成长 | 世界书/角色书、示例消息，主要是静态配置 | 结构化角色卡很好用；示例对话对语气很关键；但静态卡不等于长期自我 |
| CrewAI | 约 62.2k | role、goal、backstory | 静态配置为主 | 有 agent memory，但人格核心不是独立记忆对象 | 高星不等于人格系统复杂；role/goal/backstory 适合任务分工 |
| Mem0 | 约 70.9k | 没有独立的 persona 核心；主要存事实记忆 | 自动提取、去重、检索，但不自动人格演化 | user_id/agent_id/run_id 作用域；提取事实、实体、关系 | 人格核心和事实记忆应分表；不要把用户事实当人格 |
| LangMem（补充） | 约 1.8k | 不是角色卡；把 procedural memory 定义为 system instructions | 支持提示词优化和记忆管理 | semantic/episodic/procedural 三类；支持后台整理 | 程序性记忆和人格有关，但不应混淆；作为概念参考 |

角色卡 V2 规范本身星标不高（约 208），但被 SillyTavern 等生态广泛采用，属于事实标准，不能只看星数。

## 三、逐个拆解

### 1. Letta（MemGPT）：最接近“可维护的人格文件”

Letta 的 MemFS 把记忆做成一个可读写的 Markdown 仓库。`persona` 标签会投影成 `persona.md`，示例 frontmatter 直接写着：

> `name: persona`  
> `description: "Who I am, what I value, and how I approach working with people."`

关键设计：

- **根目录文件每轮进入 system prompt**，适合放身份、重要用户偏好、项目事实和工作规则。
- **深层目录通过 `MEMORY.md` 索引按需读取**，避免把所有东西塞进上下文。
- `persona.md` 和 `human.md` 是分离的：一个描述“我是谁”，一个描述“我服务的人”。
- 每次编辑都提交到 Git，有版本历史、冲突处理和“已保存/未提交”的边界。
- 有后台 dreaming，用子 Agent 回顾最近对话、整理经验并更新记忆；它不是每次对话都重写人格。

启示：人格核心可以是一个短 Markdown 文件，带元数据，常驻上下文；版本历史比“自动越写越多”更重要。

### 2. Generative Agents：人格基础和经历记忆分开

Generative Agents 的 `scratch.json` 里包含：

- `name`、`age`
- `innate`：先天性格
- `learned`：后天学到的身份和背景
- `currently`：当前关注的事情
- `lifestyle`：生活习惯
- `daily_plan_req`：日常计划要求

同时另有一套 associative memory，记录观察、反思和计划；检索使用 recency、relevance、importance 权重，并定期做 reflection。这里的启发是：

- `innate/learned/currently` 这种分法值得借鉴：稳定人格、后天经历、当前目标不要混在一起。
- 人格基础状态很短，经历和反思是另一套东西。
- 反思不是“把人设改一改”，而是把大量观察压缩成更高层的经验。

### 3. SillyTavern 和角色卡 V2：结构简单、示例有效

SillyTavern 文档说得很直接：Character Name 是唯一必填字段；Character Description、Personality、Scenario 会作为永久 token 每轮发送；First Message 和 Example Messages 不是永久保留，但它们强烈影响角色怎么说话。

角色卡 V2 常见字段：

- 核心：`name`、`description`、`personality`、`scenario`
- 对话风格：`first_mes`、`mes_example`
- 控制：`system_prompt`、`post_history_instructions`
- 生态：`alternate_greetings`、`character_book`、`tags`、`creator_notes`、`extensions`

启示：

- 人格卡需要“人话描述 + 明确边界 + 少量示例”，而不是只有抽象形容词。
- 示例对话比“请自然一点”更能降低助手腔，但示例属于声音层。
- 角色卡是静态的，适合用户控制，不适合独自承担长期自我演化。

### 4. CrewAI：高星的静态角色模板

CrewAI 的 Agent 核心属性是 `role`（职责和专长）、`goal`（目标）、`backstory`（背景和人格上下文）。它适合“研究 Agent、写作 Agent”这种团队分工，但人格核心不是独立的持久记忆对象。它能说明：

- 结构化角色字段是行业共识；
- role/goal/backstory 适合任务角色，不足以支撑“连续自我”。

### 5. Mem0：事实记忆不是人格

Mem0 的强项是从对话抽取事实、去重、实体关联、按 `user_id`/`agent_id`/`run_id` 隔离，并在生成前检索。它默认存“提取后的记忆”，不存完整对话。它的价值是给本项目一个边界的提醒：

- 用户偏好、项目决策、Agent 自己做过的事，属于功能记忆；
- 人格核心是另一个对象，应该有单独的版本、注入策略和修改规则；
- 把“用户说过的所有话”堆成人格，会很快污染人格。

## 四、对本项目（dsh-memory）的具体结论

建议采用“Letta 的结构 + Generative Agents 的反思边界 + SillyTavern 的示例方法”，但只保留轻量实现：

### 人格核心 `persona_core`

- 一个单独文件/字段，常驻上下文，建议 600–1200 字或 token 预算内，不放深度资料。
- 内容固定为：我是谁、我的角色、我重视什么、我的边界、我和用户的关系、我的说话原则。
- 格式可用 YAML frontmatter + Markdown 文本，便于将来导出和版本比较。
- 版本化保存；手动保存后锁定自动覆盖；自动更新只接受明确的用户指令或高置信度的“承诺型”变化。
- 人格核心不记录每次聊天的事件，不记录用户事实，不记录完整示例对话。

### 经历和反思

- 情景、程序、工作、关系记忆继续放在现有记忆层。
- 自动 reflection 只把经历压缩成 `procedural`、`relationship`、`working` 或 episodic 的高层总结。
- 学习 Letta 的 dreaming：后台、可审计、可延迟，不阻塞当前对话；仍使用现有 CPU/内存资源阈值调度。
- 人格核心的自动变更频率应低于声音层，避免一次情绪化对话改掉“我是谁”。

### 声音层 `voice/style`

- 示例、口癖、句子长度、直接程度放 voice，不放 persona。
- 最多 3–5 条用户本人消息作示例；模型看到的是“表达习惯”，不是用户身份。
- 用户显式说“太 AI 了/说人话/短一点”即时更新 voice；人格核心不动。

### 需要避免的照搬

- 不照搬 Mem0 的纯事实检索当人格；不照搬 CrewAI 的 role/backstory 当长期自我。
- 不照搬 SillyTavern 把大量设定和示例永久塞进 prompt；要有 token 预算。
- 不照搬 Letta 的全量 Git/MemFS 复杂度到每个本地用户；先学“根文件常驻 + 深层目录按需 + 版本化”的原则。
- 不让自动反思直接从一次对话重写人格核心；核心和声音分开，核心慢改，声音快改。

## 五、建议的下一步

1. 先把 `persona_core` 从当前“可随意自动更新的人格字段”收窄为“短小、版本化、手动锁定优先”的核心文件。
2. 将 voice/style 方案落成独立层（详见 `docs/voice-style-plan.md`），不把示例混进核心。
3. 自动 reflection 仍然更新记忆层，不更新核心；只有用户明确的人格指令才生成核心候选版本。
4. 看板显示人格版本差异、来源、自动锁定状态，以及“哪些变化来自反思、哪些来自人工”。

## 参考链接

- Letta 仓库：https://github.com/letta-ai/letta
- Letta 记忆与 dreaming：https://docs.letta.com/configuration/memory
- Letta MemFS：https://docs.letta.com/concepts/memfs
- Generative Agents 仓库：https://github.com/joonspk-research/generative_agents
- Generative Agents 论文：https://arxiv.org/abs/2304.03442
- SillyTavern 仓库：https://github.com/SillyTavern/SillyTavern
- SillyTavern 角色设计：https://docs.sillytavern.app/usage/core-concepts/characterdesign/
- 角色卡 V2 规范：https://github.com/malfoyslastname/character-card-spec-v2
- CrewAI 仓库：https://github.com/crewAIInc/crewAI
- CrewAI Agents 文档：https://docs.crewai.com/en/concepts/agents
- Mem0 仓库：https://github.com/mem0ai/mem0
- Mem0 工作原理：https://docs.mem0.ai/core-concepts/how-it-works
- LangMem 仓库：https://github.com/langchain-ai/langmem
- LangMem 概念：https://langchain-ai.github.io/langmem/concepts/conceptual_guide/
