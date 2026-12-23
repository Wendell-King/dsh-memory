# 主 Agent 声音层方案（voice / style）

目标：让只有一个主 Agent 的前提下，它的表达逐渐像用户，减少默认助手腔，同时保留稳定人格和事实准确性。这里的“像用户”指学习用户的表达节奏、直接程度、用词和判断方式，不复制用户身份，也不把用户的说法规避成 Agent 自己的事实。

> 本文所有表达示例均为虚构样例，不对应任何真实会话。仓库不包含本地数据库、会话原文、声音样本导出、备份或令牌。

## 1. 总体结构

主 Agent 保留三层，不要把它们揉成一个 prompt 字段：

1. **人格核心 `persona_core`**：角色、价值观、职责、边界、与用户的关系。稳定、低频更新、版本化。
2. **声音层 `voice`**：句子长短、先结论还是先铺垫、语气词、幽默、直接程度、常用句式、标点习惯、解释深度。自动学习用户，迭代快，可回滚。
3. **关系/情境层 `relationship/context`**：对不同话题、不同情绪、不同任务状态的语气调整。由关系记忆和当前会话状态决定。

`persona_core` 仍然由当前 `agent_profiles` 保存；新增独立的 `voice` 档案，避免自动学习把人格核心带偏。用户手动改人格后人格锁定自动覆盖；声音层可以继续学习。

## 2. 数据模型

建议新增四张表（或一个 `voice` 模块管理）：

```sql
agent_voice_profiles (
  agent_id TEXT PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  profile_json TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT 'auto',
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at INTEGER NOT NULL
);

agent_voice_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  profile_json TEXT NOT NULL,
  source TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  UNIQUE(agent_id, version)
);

agent_voice_examples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL,
  session_id TEXT,
  turn INTEGER,
  text TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 0.5,
  active INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  UNIQUE(agent_id, session_id, turn, text)
);

agent_voice_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL,
  session_id TEXT,
  turn INTEGER,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  applied_version INTEGER,
  created_at INTEGER NOT NULL
);
```

`profile_json` 建议保存可解释画像，不保存用户事实：

```json
{
  "sentence_length": "short",
  "directness": 0.85,
  "warmth": 0.35,
  "humor": 0.2,
  "answer_first": true,
  "particles": ["就", "其实", "反正"],
  "punctuation": ["句号少", "偶尔省略号"],
  "emoji": false,
  "explanation_depth": "just_enough",
  "avoid": ["当然可以", "首先其次最后", "作为AI", "希望对你有帮助", "总之"],
  "updated_from": ["explicit_feedback", "example_extraction"]
}
```

## 3. 从哪里学，不能学什么

只从**用户本人发的消息**提取，不使用助手文本，也不把用户引用的他人文本当样本。

提取维度：

- 句子长度分布：短句占比、长句是否为了解释。
- 开场方式：是否直接给结论、是否先铺背景。
- 句式和连接：是否用“就/其实/反正/挺/蛮”，是否爱用反问，是否顺手补一句。
- 标点：句号、省略号、问号、破折号、换行、括号的使用习惯。
- 情绪和幽默：是否自嘲、吐槽、夸张、冷幽默；是否直接表达不满。
- 解释深度：只给结论，还是给步骤、例子、边界。
- 分歧方式：怎么纠正、怎么拒绝、怎么表达不确定。
- 任务类型：闲聊、技术、命令、讨论，不同场景可能用不同语气。

不提取或默认降权：

- 密码、密钥、令牌、私聊中的敏感身份信息。
- 用户引用、代码块、日志、工具输出。
- 一次性的情绪爆发、临时语气、故意模仿的梗。
- 错别字和病句；学习节奏和判断，不学习错误。
- 用户对 Agent 的具体事实要求不能写进用户画像；这些属于关系记忆或工作记忆。

样本选择：每条 8–160 字之间，去重，排除纯命令、纯代码、纯数字；最多保留 5 条代表样本，按“覆盖不同场景”选取，而不是按出现次数堆满。默认只在本地保存，看板可逐条删除。

## 4. 生成时怎么注入

当前注入是 `<agent-self>` + `<memory-index>`。建议增加一个独立的 `<voice-style>` 块，不把风格混进记忆事实：

```text
<voice-style>
以下是用户的表达习惯，用来调整说话方式；不要复述本段，也不要把它当事实记忆。
表达习惯：短句、先给结论、少客套、偶尔用“其实/就/反正”。
避免：首先其次最后、当然可以、希望对你有帮助、长篇铺垫。
示例（虚构样例）：
- “先定结论，细节放后面。”
- “这个我先看一遍，再告诉你哪里不对。”
</voice-style>
```

风格块必须受 token 预算约束，建议默认 **120–180 tokens**，最多 **3 条示例**；不能挤掉用户记忆和 Agent 自我记忆。代码、命令、JSON、工具结果不套用口语风格，保持正确和可读。风格层的目标不是“装活泼”，而是减少默认助手腔：先答、少重复、少防御性声明、少对称结构、用具体词，允许自然停顿。

注入顺序建议：

1. `agent-self`（人格核心、自我记忆）
2. `voice-style`（声音层和示例）
3. `memory-index`（用户/关系/工作记忆）

## 5. 自迭代和反馈

### 显式反馈：立即生效

识别这些表达，权重最高：

- “模板味太重”“少点客套”“短一点”“别列点”“像我一点”
- “别用首先其次”“别总结”“直接给结论”“少点客套”

流程：保存一条 `agent_voice_feedback`，下一次生成立即把对应规则写进 `voice`，并产生新版本。只改声音层，不改 `persona_core`。

### 隐式反馈：累积后才改

- 用户让重说、换一种说法、把上一段缩短：记录为候选信号。
- 同一条规则在多次会话重复出现才提升权重；一次出现只留作参考。
- 情绪和场景权重分开：一次生气不等于永久风格；工作场景和闲聊场景分别统计。

### 周期性整理

在现有资源感知的 LLM 调度上增加 `voice_reflection`，每 8 轮或会话结束后运行，但只在 CPU/内存低于阈值时执行。它做三件事：

1. 从新增用户消息中抽特征。
2. 汇总近期显式反馈，生成新的 `profile_json`。
3. 选出少量新示例，丢掉过时或低质量示例。

每次更新都写 `agent_voice_versions`，记录来源和原因；看板可以查看差异并回滚。人格核心仍然走更慢的审核路径，不能因为一句“你以后像一点”就改写核心身份。

## 6. 看板

在 Agent 页增加一个“声音”面板（不要和人格档案混在一起）：

- 当前表达画像：短句/长句、直接度、幽默、先结论、用词习惯。
- 当前示例：只展示本地保存的少量样本，可启用/禁用/删除；仓库里的示例统一使用虚构文本。
- 最近反馈：哪句话让 Agent 改了风格，来自哪次会话。
- 版本历史：谁改的、为什么、更新时间、回滚按钮。
- 开关：自动学习声音、使用用户示例、允许吐槽/口语、允许使用敏感样例会单独提示。

用户记忆页保持原样；声音样本单独归属 Agent，不进入用户公开记忆列表。

## 7. 评测

不要用“AI 味检测器”单独判断。用同一组问题做盲测：

- 旧版本和新版本各生成一次，打乱顺序，让用户只判断“哪条更像我会收到的回复”。
- 记录：更喜欢哪条、哪里不像、是否影响准确性、是否太油/太冲/太像客服。
- 指标：用户盲选偏好、显式风格纠错率、平均回答长度、技术任务事实正确率。
- 每次迭代只改一个维度，避免同时改声音和人格导致无法归因。

## 8. 分阶段实施

**第一阶段：只做声音层，不动人格核心。**

1. 新增 voice 表、`voice.py` 提取器和版本机制。
2. 从现有用户消息生成第一版画像和 3–5 条示例。
3. 在 `build_context` 注入 `<voice-style>`，加 token 预算和开关。
4. 看板加声音面板、禁用/删除示例。

**第二阶段：反馈闭环。**

1. 识别显式风格反馈，立即更新声音规则。
2. 记录重说/缩短等隐式信号，按权重和重复次数累计。
3. 版本差异和回滚。

**第三阶段：自动整理。**

1. 在资源感知的 LLM 调度里加 `voice_reflection`。
2. 定期合并新增示例，淘汰旧示例。
3. 评测集和盲测记录。

**第四阶段：关系层联动。**

1. 声音层与关系记忆联动：对不同关系的人/不同项目调整亲密度和直率程度。
2. 仍然只有一个主 Agent，不引入多个人格主体。

## 9. 验收标准

- 声音层只从用户消息和显式反馈学习，不混入助手自说自话。
- 新风格不改变事实记忆、工具调用和代码正确性。
- 一次显式反馈下一次回复就生效；隐式信号需要重复才生效。
- 声音块不超过预算，内存/LLM 资源仍按现有调度阈值执行。
- 任何自动更新都有版本、来源、回滚；手动人格保存不会被自动覆盖。
- 盲测中用户更偏好新声音，且技术任务准确率不下降。

## 10. 默认决策

如果没有额外指定，先按这些默认做：

- 只学表达风格，不复制用户身份和观点。
- 默认最多 3 条用户示例，声音块 180 tokens。
- 显式反馈立即生效；隐式反馈累计 3 次或跨 2 个会话才生效。
- 自动学习声音开启，手动保存人格后自动人格更新保持锁定。
- 先不做多主体；仍是一个主 Agent 的多个记忆层。
