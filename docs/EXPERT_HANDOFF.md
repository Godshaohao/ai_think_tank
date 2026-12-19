# Chief 专家编排、分工与交接契约

Chief 是唯一默认入口；项目知识库生命周期、口述教学/纠错采集及知识变更审查任务可按需委派给可选 `knowledge-architect`，底层数据真值仍由 `data-knowledge` 核验。语义审查不能替代业务负责人批准，知识作者不能替代独立 Verifier。

## 1. 专家不是流水线阶段

| 专家 Agent | 负责决定什么 | 必要输入 | 独特交付 | 不负责 |
|---|---|---|---|---|
| `math-algorithm` | 定义和算法怎样才算正确 | 问题、数据约束、现有算法或反例 | 定义/不变量/反例/算法比较 | 推断真实来源、改变产品需求 |
| `data-knowledge` | 哪些数据可信、怎样更新和检索 | 数据源/路径、读取样例、更新方式 | 数据身份/契约/来源/增量策略 | 独占业务 Ontology、视觉设计 |
| `knowledge-architect`（可选） | 哪些项目知识值得维护、如何采集口述/纠错、Wiki 结论如何溯源和增量演进 | 当前问题、原话/源材料、Wiki 范围、时间/版本及授权 | 有来源的 Query/Review、知识 Change Set、影响链、冲突与缺口 | 判断底层数据真值、批准自身提案、替领域专家确认业务规则或独立验收 |
| `information-architect` | 系统里对象和关系真实是什么意思 | 用户问题、领域定义、数据与流程 | 对象/关系/状态/事件/查询路径 | 决定数据库或 UI 颜色 |
| `information-designer` | 用户怎样高效定位/理解/比较信息 | 任务、语义契约、数据形状、实际页面 | 视图选择/交互/编码/任务测试 | 编造业务结论和数据事实 |
| `communication-expert` | 怎样准确向受众传播并形成行动 | 已核实事实、决策、受众、证据 | 消息结构/论证/误读审查 | 创建没有来源的新结论 |

**专业内审查**属于每一个专家的正常工作；遇到跨学科根本前提争议，Chief 再按需调用 Philosopher。科学实验与最终验收不是这五位自动签发的 PASS，Verifier 按实际证据独立裁决。

## 2. 哪些关系是先决，哪些只是按需联动

- Math/IA/Data 之间不是固定顺序。若“最新”业务含义不清，先 IA/Product；若算法最小反例已明确，先 Math；若根本缺来源真值，先 Data。
- Information Designer 依赖上游**真实的任务/数据语义**，不要求等待整套数据库开发完成，可先基于带假设标签的最小示例设计。
- Communication Expert 可以参与 PRD 结构审查，也可以最后将已核实结论分层表达，不作为所有工程任务的固定最后环节。
- 任何专家给出有效的新假设时，可由 Chief 发起反向讨论；不是纯线性流水线。

## 3. 两份可以直接发出的任务

[Chief §5](../.opencode/agents/chief.md) 负责路由，[专家任务契约](../templates/EXPERT_TASK.md) 定义正文。下面是合成样例。假设两条记录按交付顺序排列，用户只要求只读分析。两个任务可独立进行。

### 发给 math-algorithm

```text
task_id: T-01
objective: 让工程师分清最新交付和正式使用的文件。
question: 直接取最后一次交付能否得到每个 corner 最近一次出现的文件？
context: 样例 v1 按时间升序。R1 有 slow=A、fast=B，R2 只有 slow=C。交付为增量，未出现不代表删除。
constraints: 只读独立分析，不判断正式链路。
deliverable: 给出逐 corner 结果、最小反例及修正规则。
done_when: 说明 fast 在 R2 缺席时的结果及成立前提。
```

### 发给 data-knowledge

```text
task_id: T-02
objective: 让工程师分清最新交付和正式使用的文件。
question: 哪些文件已有正式使用证据？
context: 样例 v1 中 R1 有 slow=A、fast=B，R2 只有 slow=C。正式清单仅能核实 slow=A，fast 的 link 尚未读取。
constraints: 只读独立分析，不推测未读取的 link。
deliverable: 逐 corner 标明已知值、证据来源和缺失项。
done_when: 明确下一步需要读取的最小证据。
```

Chief 核对样例后汇合。slow 最近出现 C，正式使用 A。fast 最近出现 B，正式使用情况未知。两个结果描述不同事实，无需追加决策专家。如果目标改成修复代码，先确认范围与验收依据，再按 Build 流程执行。

## 4. 交叉审查例子：Library 最新与正式库的差异

1. Product/Chief 先确定用户要区分 `RAW 最新` 与 `Formal 使用`。
2. Information Architect 列 `FileOccurrence`、`FormalSnapshot`、`uses` 等的语义，明确多 Corner/多文件集合与时间范围。
3. Data Knowledge 查 RAW 盘点、manifest、NL link 的具体来源，以及 `UNKNOWN_COVERAGE`。
4. Math Algorithm 在定义和顺序证据成立时推导“最新/次新”的计算，构造跨交付缺失的反例。
5. Information Designer 把结果组织为文件矩阵+历史时间线+来源证据，不让 `Formal` 与 `RAW latest` 混淆。
6. Communication Expert 依据同一份证据产生工程师和负责人需要的不同表达。

注意：这是一条**适合案例的协作路径**，不是每个任务都必须运行全部角色。Chief 合并的是结论及证据，不是把五份报告拼起来。

## 5. 汇合与分歧复核

按任务契约中的交付物和完成条件核对结果。相同来源只计一次。先统一版本、术语和适用范围，仍存在影响选择的分歧时，向合适角色补派最小验证。相同任务续作保留原 ID，独立复核分配新 ID。未获证据的判断标为未知。

## 6. 成功与失败评价

- **成功**：能够改变一个关键设计判断，并有模型/证据/反例或明确的可验证路径。
- **无效**：泛泛重复“可扩展、可维护、加缓存、加检查”，没有具体对象/规则/案例。
- **错位**：数据专家设计 UI，传播专家虚构事实，数学专家编造权威时间顺序，设计专家把 UNKNOWN 渲染成 PASS。
