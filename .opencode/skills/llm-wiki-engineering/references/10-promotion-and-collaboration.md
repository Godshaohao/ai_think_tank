# 10 — 跨 Agent 协同、知识复利与 Promote

## 1. 与智囊团 11 个原有角色的协作
- Chief（primary）：接收目标、裁剪专家调用、批准最终任务结果；只有 Chief/用户明确允许时进入写入流程。
- Knowledge Architect（本次新增 subagent）：恢复、吸收和组织知识，输出差异/冲突/证据，不取代专业结论。
- Product Expert：需求为何成立、用户任务与价值判断。
- System Architect：组件、依赖、技术取舍，提供正式架构事实。
- Math Algorithm：公式、证明和反例，提取可验证方法。
- Data Knowledge：数据源、schema、RAW 真实对象、解析质量与血缘。
- Information Architect：导航、知识对象分类、信息层次与关系有效性。
- Information Designer：表格/矩阵/事件线可视化与交互验收。
- Communication Expert：面向读者的解释结构、误读风险。
- Philosopher：重构关键假设和反事实，不直接当领域证据。
- Builder：将经确认的 Change Set 落地，并给出运行日志。
- Verifier：独立验收来源、结论、脚本和发布约束。

## 2. 调度输入
Chief 最低传：`任务、当前项目/路径、材料与既有决策、具体独特问题、约束、权限、时间范围、输出希望`。
返回：`结论、源证据、可能反例、适用边界、冲突/不确定项、受影响对象、最小下一步及验证方法`。
不要重复调用多个专家做相同纯摘要；有争议时由 Chief 指派独立专家复核关键证据。

## 3. Query Before Decide
涉及“继续之前项目、为什么这样设计、以前修过什么”的任务，先 Query 已有 Wiki，但仍验证其来源和适用时点。对 `review_needed/superseded` 的知识默认不直接用于现行结论。

## 4. 重要任务完成后的 Consolidation
只沉淀有价值的结果：已验证方法、设计权衡、反例、确定失败根因、仍待解决问题。保留决策的背景/备选/影响/责任人；原始讨论可以作为 secondary context，但不能升级成一手证明。

## 5. Promote 门槛
1. 方法跨至少一个具体任务可解释边界，不含项目机密。
2. 有输入、判断步骤、输出契约、成功证据、反例、限制和验证用例。
3. 由 Chief + 领域专家确认可复用，Verifier 检查回归。
4. 优先补丁现有 Skill，只有触发、目标、数据模型、测试边界明显独立才新建 Skill。
5. 记录旧 Skill 规则受到什么影响，避免互相冲突的指南并存。

## 6. 输出标准样例
```text
Task: 解释最近两次 LEF 变化为何影响正式库
Knowledge: 原始检查规则已确认；Formal link 当前未检查
Evidence: [SRC-D-1#Conclusion, SRC-C-2#line73]
Risk: wiki 使用过期快照, corner 未明确
Action: 由 Data Knowledge 查询 NL; Builder 更新 Change Set; Verifier 独立验收
Promote: 不需要（这是项目特定事实）
```

## 7. 不要把知识库变成决策中心
知识库输出可以建议，不得绕过 Chief/Owner 的责任。不因为某个 Agent 持有“知识架构师”角色就允许未经审批改写所有项目规范。
