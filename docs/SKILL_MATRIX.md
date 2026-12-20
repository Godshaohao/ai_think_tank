# Agent × Skill × 触发 × 验收映射

当前目录包含 14 个角色与 37 个 Skill。按任务与证据缺口选择角色和主方法。

| Agent | 主用 Skills | 协作 Skills | 触发问题 | 有效产物 |
|---|---|---|---|---|
| `chief` | `goal-contract` | `deep-analysis`, `scientific-verification`, `context-management`, `project-memory-management`, `engineering-writing` | 复杂任务、长任务交接、项目记忆路由 | 用户目标→专家调用→证据决策，交接与记忆可恢复 |
| `decision-expert` | `decision-analysis` | `deep-analysis`（需诊断反复返工时） | L2/L3 审议、重要取舍与多轮返工 | 只读主持，输出议程、推荐、最强备选、条件与待裁决项 |
| `challenger` | `decision-analysis` | `scientific-verification` | L3 独立质疑，L2 按证据缺口选用 | 独立最强反例、失败链、可观察后果及最小验证。已复核又无实质异议时返回 `NO_MATERIAL_OBJECTION` |
| `product-expert` | `product-requirements` | `goal-contract`, `deep-analysis` | 做什么？为什么？什么不做？ | PRD/目标契约/验收与范围 |
| `system-architect` | `system-architecture` | `deep-analysis`, `information-architecture` | 接口、耦合、脚本迁移、变化影响、状态恢复 | 边界/接口/所有权与生命周期/变化矩阵 |
| `math-algorithm` | `mathematical-modeling` | `scientific-verification`, `deep-analysis` | 算法错误、模型选错、复杂度、评分或 AI 推断 | 不变量/反例/简单基线/错误代价与验证 |
| `data-knowledge` | `data-knowledge-engineering` | `information-architecture`, `scientific-verification` | 多来源、更新、RAG；数据真值、来源或解析需核实 | 来源/状态/增量策略与数据证据 |
| `knowledge-architect`（可选） | `llm-wiki-engineering` | `knowledge-capture`, `knowledge-review`, `memory-consolidation`, `data-knowledge-engineering`, `scientific-verification` | 恢复项目知识、口述教学/纠错采集、记忆整理、Wiki 生命周期与知识变化 | 有来源的 Query/Review、语义 Change Set、记忆合并/退役/晋升候选；验收由独立 Verifier 执行，不替代数据真值或领域批准 |
| `information-architect` | `information-architecture` | `data-knowledge-engineering`, `information-design` | 对象关系层级与状态定义 | 对象图谱/时间语义 |
| `information-designer` | `information-design` | `information-architecture`, `information-communication` | 复杂 UI、报告设计 | 任务-视图映射/交互验证 |
| `communication-expert` | `information-communication` | `engineering-writing`, `product-requirements`, `deep-analysis` | 管理汇报、报告、PRD 表达与 HTML/UI 文案 | 信息结构/准确工程表达与文案/误读检查 |
| `philosopher` | `philosophical-inquiry` | `deep-analysis`, `scientific-verification` | 关键概念、假设、因果与跨学科机制 | 竞争解释、类比失效边界及领域验证任务 |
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
| `technical-research` | 主导专家 | 现有决定、旧失败记录和版本化原始来源，明确新增事实、影响哪项选择及如何验证 |
| `project-steward` | Chief、产品专家 | 项目阶段、任务依赖、风险与决定 |
| `tool-design` | 系统架构师、Builder | 工具契约、权限与错误用例 |
| `performance-engineering` | 数学算法专家、Builder | 可复现基线、分阶段耗时及正确性对照 |
| `project-memory-management` | Chief、Builder | 记忆路由、按 ID 回读的纪要、有效与历史决定、批准证据及实际保存状态 |
| `memory-consolidation` | 知识架构师、Chief | 记忆去重、合并、退役、漂移核对与晋升候选提案（不绕过 Change Set 与审批） |
| `engineering-writing` | 表达专家、信息设计师、Builder、Verifier、Chief | 事实保真的技术文档、方案、README、汇报与 HTML/UI 文案（默认直接交付成果） |

各工作模式按 Chief 的 L0–L3 口径判断审议需求。普通解释直接处理，L1 按证据缺口邀请一位专家。L2 由 Decision Expert 主持，至少取得一份独立专业或质疑意见。L3 另需 Challenger、领域证据和人工裁决。Chief 或可信适配器派发，Chief 处理重大异议，依据宿主会话和实际结果确认发言。Skill 加载仅计为方法使用。

Chief 通过 OpenCode 2.5.0 的 `subagent` 工具委派。系统架构师、信息设计师和知识架构师可向白名单专家下放一层只读工作。具体角色和权限见 [运行与权限说明](RUNTIME_AND_SECURITY.md)。

## 审议方法的职责与来源

| 本地方法 | 主责 | 可检查的增量 |
|---|---|---|
| 第一性原理和假设审计 | Philosopher 用 `philosophical-inquiry`，Chief 用 `goal-contract` | 分清目标、硬约束和做法。区分会改变选择的假设及最低成本验证 |
| 反方推演与事前验尸 | Challenger 用 `decision-analysis`、`scientific-verification` | 最强反例、失败链、下游后果、早期信号及触发重审的证据 |
| 系统性思维与二阶推演 | 系统架构师用 `deep-analysis`、`system-architecture` | 沿依赖追踪收益、延迟反馈和下游代价，列明可测指标 |
| 跨领域类比 | Philosopher 用 `philosophical-inquiry`，领域专家用 `technical-research` | 可迁移机制、对象对应与失效边界，以及能区分方案的观测 |
| 决策日志 | Chief 与获准记录者用 `project-memory-management` | 沿用决定 ID，追踪假设、当时预测、复审信号和实际结果 |

| 验收用例 | 固定上游方法及复核情况 | 本地负责人、采纳与约束 | 验证 |
|---|---|---|---|
| S01 | [mattpocock/skills 的 grilling，6634aff3][s01] 和 [grill-me 入口][s01-entry]。已读固定源与 [MIT 许可][s01-license] | Chief / 产品专家。在 `goal-contract`、`product-requirements` 先查事实，按依赖逐次澄清一项。沿用已有授权，省去整批追问、强制委派和固定格式 | 用已有数据量与保留期的 SQL 入库案例，检查只问影响查询方案的问题。真实宿主行为待验证 |
| S02 | [obra/superpowers 的 systematic-debugging，522986da][s02]。已读固定源与 [MIT 许可][s02-license] | Builder。在 `engineering-delivery` §6 记录失败边界、竞争解释、单变量探针与回归。尊重现有 Runtime 重试和写入者保护 | 用工具启动前断连与工具明确拒绝的两个样本核对不同诊断。真实宿主行为待验证 |
| S03 | [anthropics/skills 的 skill-creator，c82f95bc][s03-a]，已读固定源与 [目录级 Apache-2.0 许可][s03-license]。[Agent-Skills-for-Context-Engineering 的 evaluation，9f062cad][s03-b] 固定源未复核，[主分支公开源][s03-current] 可读 | Verifier、Chief、Builder。在 `skill-engineering` 分别核对触发、派发、完成、行为与成本。沿用现有评测工具和证据，未移植上游执行器 | 比较点名、未点名及不触发案例的真实记录。真实宿主数据待采集 |
| S04 | Agent-Skills-for-Context-Engineering 的 [context-fundamentals][s04-a]、[context-degradation][s04-b]、[context-compression][s04-c]、[context-optimization][s04-d]，固定版本 9f062cad 未复核。[主分支的 compression][s04-current] 可读 | Chief / Builder。在 `context-management` 留简短交接和证据锚点，以关键事实复查并区分当前上下文、任务累计输入。不采用上游压缩阈值或回显策略 | 验证换手仍可找出当前决定、重大未决异议、授权边界与下一步。真实宿主行为待验证 |

本地按项目约束重写方法。固定版本无法访问时，以变更规范和现有工程事实为准，并记录复核缺口。源码可访问、静态检查及真实行为观测分别记录。

| 验收用例 | 固定上游方法 | 本地负责人和行为 | 验证 |
|---|---|---|---|
| S05 | [obra/superpowers brainstorming 522986da][p1-a]，[mattpocock/skills Design It Twice 6634aff3][p1-b]，固定原文可读 | 系统架构师与 Decision Expert，比较至少两条实质不同路线，省去固定并行数量和新审批链 | 同负载比较 ai_lib 查询保留、局部优化及迁移；真实行为待验证 |
| S06 | [mattpocock/skills improve-codebase-architecture 6634aff3][p1-c]，[codebase-design 6634aff3][p1-d] | 系统架构师，按真实调用定位职责泄漏和窄接口测试，按需产出结论 | 用审议信号及 Builder 继续条件做接口测试；行为待复验 |
| S07 | Agent-Skills-for-Context-Engineering 的 [multi-agent-patterns][p1-e]、[tool-design][p1-f]，固定 9f062cad 未复核 | Chief 与架构师，采用短委派、证据引用、分阶段回执和对账，沿原权限和委派入口 | 覆盖找不到规格、未知结果和真实完成；行为待验证 |
| S08 | Agent-Skills-for-Context-Engineering 的 [memory-systems][p1-g] 固定 9f062cad 未复核，[obra/superpowers verification-before-completion 522986da][p1-h] 已读 | Chief、知识架构师和 Verifier，回读生效决定、历史及本候选证据。失败仅重试授权的保存 | 用历史 A、有效 B、候选未测和保存失败组合复验；行为待验证 |

[p1-a]: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/brainstorming/SKILL.md
[p1-b]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/skills/engineering/codebase-design/DESIGN-IT-TWICE.md
[p1-c]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/skills/engineering/improve-codebase-architecture/SKILL.md
[p1-d]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/skills/engineering/codebase-design/SKILL.md
[p1-e]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/multi-agent-patterns/SKILL.md
[p1-f]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/tool-design/SKILL.md
[p1-g]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/memory-systems/SKILL.md
[p1-h]: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/verification-before-completion/SKILL.md

[s01]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/skills/productivity/grilling/SKILL.md
[s01-entry]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/skills/productivity/grill-me/SKILL.md
[s01-license]: https://github.com/mattpocock/skills/blob/6634aff3416b6cd9cc6ac825ab68349096ff35eb/LICENSE
[s02]: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/skills/systematic-debugging/SKILL.md
[s02-license]: https://github.com/obra/superpowers/blob/522986dabe61efd8bee711a6ffe30df679cf6195/LICENSE
[s03-a]: https://github.com/anthropics/skills/blob/c82f95bc9d46711013adb11f692bcd915f559ce0/skills/skill-creator/SKILL.md
[s03-license]: https://github.com/anthropics/skills/blob/c82f95bc9d46711013adb11f692bcd915f559ce0/skills/skill-creator/LICENSE.txt
[s03-b]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/evaluation/SKILL.md
[s03-current]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/main/skills/evaluation/SKILL.md
[s04-a]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/context-fundamentals/SKILL.md
[s04-b]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/context-degradation/SKILL.md
[s04-c]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/context-compression/SKILL.md
[s04-d]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/9f062cad10b9d2d46c0aa4206b025be6bb5a85b1/skills/context-optimization/SKILL.md
[s04-current]: https://github.com/muratcankoylan/Agent-Skills-for-Context-Engineering/blob/main/skills/context-compression/SKILL.md
