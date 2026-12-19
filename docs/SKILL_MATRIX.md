# Agent × Skill × 触发 × 验收映射

使用前先判断任务；角色不要求全部加载 Skills，加载一个主方法通常足够。

| Agent | 主用 Skills | 协作 Skills | 触发问题 | 有效产物 |
|---|---|---|---|---|
| `chief` | `goal-contract` | `deep-analysis`, `scientific-verification`, `context-management`, `project-memory-management`, `engineering-writing` | 复杂任务、长任务交接、项目记忆路由 | 用户目标→专家调用→证据决策，交接与记忆可恢复 |
| `decision-expert` | `decision-analysis` | `deep-analysis`（需诊断反复返工时） | 领域结论冲突、重要取舍、多轮返工 | 推荐、决定性证据、适用条件和待确认事项 |
| `product-expert` | `product-requirements` | `goal-contract`, `deep-analysis` | 做什么？为什么？什么不做？ | PRD/目标契约/验收与范围 |
| `system-architect` | `system-architecture` | `deep-analysis`, `information-architecture` | 接口、耦合、脚本迁移、变化影响、状态恢复 | 边界/接口/所有权与生命周期/变化矩阵 |
| `math-algorithm` | `mathematical-modeling` | `scientific-verification`, `deep-analysis` | 算法错误、模型选错、复杂度、评分或 AI 推断 | 不变量/反例/简单基线/错误代价与验证 |
| `data-knowledge` | `data-knowledge-engineering` | `information-architecture`, `scientific-verification` | 多来源、更新、RAG；数据真值、来源或解析需核实 | 来源/状态/增量策略与数据证据 |
| `knowledge-architect`（可选） | `llm-wiki-engineering` | `knowledge-capture`, `knowledge-review`, `memory-consolidation`, `data-knowledge-engineering`, `scientific-verification` | 恢复项目知识、口述教学/纠错采集、记忆整理、Wiki 生命周期与知识变化 | 有来源的 Query/Review、语义 Change Set、记忆合并/退役/晋升候选；验收由独立 Verifier 执行，不替代数据真值或领域批准 |
| `information-architect` | `information-architecture` | `data-knowledge-engineering`, `information-design` | 对象关系层级与状态定义 | 对象图谱/时间语义 |
| `information-designer` | `information-design` | `information-architecture`, `information-communication` | 复杂 UI、报告设计 | 任务-视图映射/交互验证 |
| `communication-expert` | `information-communication` | `engineering-writing`, `product-requirements`, `deep-analysis` | 管理汇报、报告、PRD 表达与 HTML/UI 文案 | 信息结构/准确工程表达与文案/误读检查 |
| `philosopher` | `philosophical-inquiry` | `deep-analysis`, `scientific-verification` | 框架性假设争议与反复打转 | 新定义/候选模型/验证责任 |
| `builder` | `engineering-delivery` | `goal-contract`, `scientific-verification`, `context-management` | 工程变更、兜底或校验膨胀、会话续作 | 差异、已核对的检查点与下一步 |
| `verifier` | `scientific-verification` | `goal-contract`, `knowledge-evaluation`（知识变更时） | 正式验收、争议复核 | AC→证据类型与范围→结论 |

## Skills 的独特方法，不得退化为通用 Prompt

| Skill | 非通用的专业方法 | 失败信号 |
|---|---|---|
| `product-requirements` | JTBD → Outcome → 需求/范围/验收 | 先列功能，却不知用户任务 |
| `goal-contract` | AC → oracle → 权限范围 → 用户确认 | 模糊“完成了”取代实际结果 |
| `system-architecture` | 变化矩阵、职责边界、状态所有权/生命周期、失败恢复、删减验证 | 预先建立复杂抽象平台，重试会重复副作用 |
| `mathematical-modeling` | 定义/不变量/最小反例/复杂度；推断任务另比规则基线、错误代价与关键切片 | 先写算法不定义“最新”；无标签或基线却承诺模型效果 |
| `data-knowledge-engineering` | 权威数据、血缘、事件归约、实际 NL 来源 | 用一个 latest 合并多种不同真值 |
| `llm-wiki-engineering` | Select → Ingest → Align → Resolve → Evolve → Validate → Publish → Query → Feedback；证据/知识/实现状态分离；知识只通过经审查的增量 Change Set 演进 | 为一次性查询建设 Wiki；将 Wiki 派生内容当一手证据；未经授权发布 |
| `knowledge-capture` | 从口述/教学/纠错中保留原话、范围、例外与推断，映射到已有知识 ID | 把提问、临时安排或单个案例自动变成正式规则 |
| `knowledge-review` | 统一 Change Set、来源覆盖、基线指纹、风险与目标审查；脚本只验证结构，不批准语义 | 把 JSON 提案当正式 Wiki，或把 Schema PASS 当业务正确 |
| `knowledge-evaluation` | 来源/语义、静态结构、落实、行为回归四层独立验收 | 作者自评代替 Verifier，模拟样例冒充真实业务通过 |
| `information-architecture` | 对象关系图谱、状态与事件、任务映射、术语消歧及批准定义追踪 | 信息模型仅是卡片导航 |
| `information-design` | Why/What/How、视觉编码、任务验证 | 页面漂亮但无法找关键结果 |
| `information-communication` | 受众消息地图、误读测试 | 结论被不同受众误读 |
| `philosophical-inquiry` | 从原始事实重构概念、因果、价值，类比必须可检验 | 只有哲学修辞，没有新假设 |
| `deep-analysis` | Decision Crux、双循环、二阶效应 | 反复修复实现却不看假设 |
| `decision-analysis` | 汇合领域证据、约束筛选、条件分支与最小补证 | 复述专家意见或用无依据评分替代判断 |
| `context-management` | 只读冷启动走读、权威入口与冲突定位、依据 Goal 与任务记录恢复检查点 | 整段转发历史、换会话后重复写入或遗失约束 |
| `scientific-verification` | 主张类型→oracle→最小风险验证→直接/推断证据→判定范围 | 把测试个数或退出码 0 当正确性证明 |
| `engineering-delivery` | 参数/行为/语义变化分类、最小 diff、兜底与真实边界检查 | 为简单路径迁移发明新平台，吞错后返回空结果 |
| `frontend-design` | 视觉方向、字体层级和页面结构。设计师或 Builder 按需使用 | 用统一模板代替真实用户任务 |
| `baseline-ui` | 现有界面的间距、层次、交互与布局整理。Builder 按需使用 | 引入与当前技术栈无关的组件依赖 |
| `ui-ux-pro-max` | 以本地目录查询风格、无障碍与组件资料。设计师按需使用 | 将查询结果直接当作项目设计规范 |
| `web-design-guidelines` | 用离线规则审查 UI 代码并返回问题位置。Verifier 按需使用 | 将静态审查当作行为验收 |
| `playwright` | 通过本地 CLI 在授权页面运行真实交互。Builder 调试或 Verifier 验收时使用 | 将截图当作完整任务验收 |

## 触发与结果归属

| 按需 Skill | 主导角色 | 可核对产物 |
|---|---|---|
| `visual-explainer` | 表达专家、信息设计师 | 离线 HTML 规格与证据定位，授权写入者生成文件 |
| `architecture-navigator` | 系统架构师 | 可校验 JSON 模型、C4、流程和数据血缘视图，授权写入者重建离线 HTML |
| `codebase-architecture-review` | 系统架构师 | 真实运行入口、源码证据索引、重构选择与保留行为 |
| `security-review` | 系统架构师主导，Verifier 复核 | 工具、状态、权限或部署边界变更的威胁模型、证据与待核验项 |
| `project-verification` | 系统架构师、Builder、Verifier | 新项目或能力的 AC、独立 Oracle、验证入口和证据链 |
| `skill-engineering` | Chief、Builder、Verifier | 固定案例的实际触发、独立行为断言、同条件质量与成本对照 |
| `harness-engineering` | 系统架构师、Chief、Verifier | 状态所有者、失败轨迹及真实验收结果 |
| `technical-research` | 主导专家 | 版本化来源、候选比较与待核验项 |
| `project-steward` | Chief、产品专家 | 项目阶段、任务依赖、风险与决定 |
| `tool-design` | 系统架构师、Builder | 工具契约、权限与错误用例 |
| `performance-engineering` | 数学算法专家、Builder | 可复现基线、分阶段耗时及正确性对照 |
| `project-memory-management` | Chief、Builder | 记忆分类与路由（任务记录 / `memory/events/` / `inbox.jsonl` / Wiki 候选）、旧/新 ID 与实际写入状态 |
| `memory-consolidation` | 知识架构师、Chief | 记忆去重、合并、退役、漂移核对与晋升候选提案（不绕过 Change Set 与审批） |
| `engineering-writing` | 表达专家、信息设计师、Builder、Verifier、Chief | 事实保真的技术文档、方案、README、汇报与 HTML/UI 文案（默认直接交付成果） |

专业 Skill 是共同方法，不意味着专业 Agent 被强制启动；当需要独立冲突观点、并发证据收集或上下文隔离时才启动子 Agent。输出必须落到任务结果而不是只增加一张报告。

Chief 通过 OpenCode 2.5.0 的 `subagent` 工具委派。系统架构师、信息设计师和知识架构师可向白名单专家下放一层只读工作。具体角色和权限见 [运行与权限说明](RUNTIME_AND_SECURITY.md)。
