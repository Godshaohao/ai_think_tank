# 跨领域案例：智囊团自身的信息架构

## 为什么这是信息架构问题

用户想知道：“本次任务谁在做？使用了哪个 Skill？当前 Goal 的哪项验收还没通过？这一条结论从何而来？”

如果只将终端窗格当成对象，会把 UI 与真实任务状态混淆。建议从核心语义对象建模：

| 对象 | ID/范围 | 相关状态 |
|---|---|---|
| Task | task_id | open / waiting / completed / blocked |
| AgentExecution | task_id + run_id + agent_id | running / failed / succeeded |
| SkillUsage | execution_id + skill_id | loaded / attempted / not available |
| Artifact | artifact_id + revision | created / verified / superseded |
| AcceptanceItem | goal_id + AC_id | pending / pass / fail / blocked |
| Evidence | evidence_id + locator | exists / unavailable |

关系：`Task --assigned_to--> AgentExecution`，`AgentExecution --uses--> SkillUsage`，`AgentExecution --produces--> Artifact`，`AcceptanceItem --verified_by--> Evidence`，`Artifact --derived_from--> Evidence`。

注意：`AgentExecution` 是一次实际运行，不是永远常驻的专家角色；`Agent` 角色定义与执行实例必须分开。

## 测试问题

- “哪个专家分析了算法？”：任务 → 执行实例 → Agent 角色，不应只凭 tmux 标题判定。
- “AC-03 为什么失败？”：验收项 → evidence → 失败输出 → 影响目标。
- “这条结论是否过时？”：Artifact revision → derived_from Evidence snapshot → 与新执行结果比较。

不需要预先建设图数据库，可以从 `GOAL.md` + run logs + 小型 JSON/Markdown 决策记录开始。
