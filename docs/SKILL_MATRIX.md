# Agent × Skill × 触发 × 验收映射

使用前先判断任务；角色不要求全部加载 Skills，加载一个主方法通常足够。

| Agent | 主用 Skills | 协作 Skills | 触发问题 | 有效产物 |
|---|---|---|---|---|
| `chief` | `goal-contract` | `deep-analysis`, `scientific-verification` | 所有复杂任务 | 用户目标→专家调用→证据决策 |
| `product-expert` | `product-requirements` | `goal-contract`, `deep-analysis` | 做什么？为什么？什么不做？ | PRD/目标契约/验收与范围 |
| `system-architect` | `system-architecture` | `deep-analysis`, `information-architecture` | 接口、耦合、脚本迁移、变化影响、状态恢复 | 边界/接口/所有权与生命周期/变化矩阵 |
| `math-algorithm` | `mathematical-modeling` | `scientific-verification`, `deep-analysis` | 算法错误、模型选错、复杂度、评分或 AI 推断 | 不变量/反例/简单基线/错误代价与验证 |
| `data-knowledge` | `data-knowledge-engineering` | `information-architecture`, `scientific-verification` | 多来源、更新、RAG；数据真值、来源或解析需核实 | 来源/状态/增量策略与数据证据 |
| `knowledge-architect`（可选） | `llm-wiki-engineering` | `data-knowledge-engineering`, `scientific-verification` | 恢复项目知识、Wiki 生命周期、跨任务复用与知识缺口 | 有来源的 Query/Review、声明/页面 Change Set、影响链与发布审查；不替代数据真值或领域批准 |
| `information-architect` | `information-architecture` | `data-knowledge-engineering`, `information-design` | 对象关系层级与状态定义 | 对象图谱/时间语义 |
| `information-designer` | `information-design` | `information-architecture`, `information-communication` | 复杂 UI、报告设计 | 任务-视图映射/交互验证 |
| `communication-expert` | `information-communication` | `product-requirements`, `deep-analysis` | 管理汇报、报告、PRD表达 | 信息结构/误读检查 |
| `philosopher` | `philosophical-inquiry` | `deep-analysis`, `scientific-verification` | 框架性假设争议与反复打转 | 新定义/候选模型/验证责任 |
| `builder` | `engineering-delivery` | `goal-contract`, `scientific-verification` | 目标确认后工程变更、兜底或校验膨胀 | 代码diff/真实边界/自测/阻塞 |
| `verifier` | `scientific-verification` | `goal-contract` | 正式验收、争议复核 | AC→证据类型与范围→结论 |

## Skills 的独特方法，不得退化为通用 Prompt

| Skill | 非通用的专业方法 | 失败信号 |
|---|---|---|
| `product-requirements` | JTBD → Outcome → 需求/范围/验收 | 先列功能，却不知用户任务 |
| `goal-contract` | AC → oracle → 权限范围 → 用户确认 | 模糊“完成了”取代实际结果 |
| `system-architecture` | 变化矩阵、职责边界、状态所有权/生命周期、失败恢复、删减验证 | 预先建立复杂抽象平台，重试会重复副作用 |
| `mathematical-modeling` | 定义/不变量/最小反例/复杂度；推断任务另比规则基线、错误代价与关键切片 | 先写算法不定义“最新”；无标签或基线却承诺模型效果 |
| `data-knowledge-engineering` | 权威数据、血缘、事件归约、实际 NL 来源 | 用一个 latest 合并多种不同真值 |
| `llm-wiki-engineering` | Select → Ingest → Align → Resolve → Evolve → Validate → Publish → Query → Feedback；证据/知识/实现状态分离；知识只通过经审查的增量 Change Set 演进 | 为一次性查询建设 Wiki；将 Wiki 派生内容当一手证据；未经授权发布 |
| `information-architecture` | 对象关系图谱、状态与事件、任务映射 | 信息模型仅是卡片导航 |
| `information-design` | Why/What/How、视觉编码、任务验证 | 页面漂亮但无法找关键结果 |
| `information-communication` | 受众消息地图、误读测试 | 结论被不同受众误读 |
| `philosophical-inquiry` | 从原始事实重构概念、因果、价值，类比必须可检验 | 只有哲学修辞，没有新假设 |
| `deep-analysis` | Decision Crux、双循环、二阶效应 | 反复修复实现却不看假设 |
| `scientific-verification` | 主张类型→oracle→最小风险验证→直接/推断证据→判定范围 | 把测试个数或退出码 0 当正确性证明 |
| `engineering-delivery` | 参数/行为/语义变化分类、最小 diff、兜底与真实边界检查 | 为简单路径迁移发明新平台，吞错后返回空结果 |

## 触发与结果归属

专业 Skill 是共同方法，不意味着专业 Agent 被强制启动；当需要独立冲突观点、并发证据收集或上下文隔离时才启动子 Agent。输出必须落到任务结果而不是只增加一张报告。

Chief 是唯一默认委派入口；子 Agent 的 V1 风格 `task: deny` 是防止递归委派的配置意图。是否在内网版本真正生效，仍以实际调用与权限验证为准。
