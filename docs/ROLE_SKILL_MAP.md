# Agent / Skill 完整边界与交接矩阵（本批新增部分）

| Agent | 角色性质 | 本批 Skill | 同已有 Skill 协作 | 交付给 Chief 的独特增量 | 不负责 |
|---|---|---|---|---|---|
| `product-expert` | 需求专业子 Agent | 可使用 `deep-analysis` | `product-requirements`, `goal-contract` | 用户任务、Outcome、能力与优先级、需求—验收追踪 | 架构实现、数学证明、验收批准 |
| `philosopher` | 独立/联动问题重构子 Agent | `philosophical-inquiry`, `deep-analysis` | `scientific-verification` | 概念歧义、替代问题解释、可检验的跨学科假设 | 专业技术结论、数据事实自造 |
| `builder` | 工程执行子 Agent | `engineering-delivery` | `goal-contract`；必要时 `scientific-verification` | 实际修改、命令/退出码、快速回归、失败归因 | 修改正式 AC、宣布总 PASS、擅自发布 |
| `verifier` | 独立验收子 Agent | `scientific-verification` | `goal-contract`, `deep-analysis`, `knowledge-evaluation`（知识变更时） | AC→Oracle→证据→状态，证明范围与限制 | 更改候选产品目标、填补虚构 Oracle |
| `knowledge-architect`（可选） | 项目知识工程子 Agent | `llm-wiki-engineering` | `knowledge-capture`, `knowledge-review`, `data-knowledge-engineering`, `scientific-verification` | 有来源的 Wiki 查询、口述采集、语义 Change Set 与影响链；独立验收由 Verifier 负责 | 替代底层数据真值核验、专业事实批准或 Verifier |

其他已有子 Agent：`system-architect`, `math-algorithm`, `data-knowledge`, `information-architect`, `information-designer`, `communication-expert`，主控为 `chief`。`knowledge-architect` 是只在项目知识生命周期、长期教学/纠错采集和变更审查任务中按需使用的可选扩展。

## 六条关键边界

1. `product-requirements` 定义用户价值与产品需求；`goal-contract` 将确认后的结果变成 AC；`scientific-verification` 选择验证方法；`verifier` 执行并出具证据。
2. `philosophical-inquiry` 允许脱离既有专家框架重新定义问题；`deep-analysis` 聚焦真实失败与专家分歧的决定性验证。前者是广度，后者是决策收敛。
3. `builder` 修改实现；正式 Oracle 由受控验收资产提供。仅靠提示词禁止修改不等于 OS 权限隔离。
4. `verifier` 的“独立”需要单独执行与可信 Oracle，不能复读 Builder 自评，也不能借 Bash 工具偷偷修改代码。
5. `chief` 决定是否委托、如何处理冲突、何时回 Think 或进入 Build；这四个 Agent **均不能取代 Chief**。
6. 轻量任务直接回答；不要求每轮产品、哲学、验证全员参与。

## 合作样例：PRD 项目

1. Product Expert：用户任务、目标、需求能力及必要专家/Skill/目录结构。
2. System Architect：边界、模块、动态行为与变化场景。
3. Information Architect & Designer：对象、关系、状态、页面信息组织。
4. Philosopher：若存在概念冲突或反复围绕错误问题，独立提出替代解释。
5. Chief：整合与确认，Goal Contract 制定关键验收。
6. Builder 实现，Verifier 依据真实结果验收。

以上顺序仅用于说明职责，不是强制流水线。
