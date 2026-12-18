---
name: project-memory-management
description: "项目开工、任务完成、设计变更、用户纠错和跨会话恢复时，检索、分类、路由及修正项目记忆；不将任务日志直接追加到 Wiki。"
---
# Project Memory Management v1.0
## 边界
Chief 调度，Builder 在授权范围内写入，knowledge-architect 提出正式知识变更，Verifier 独立验收。复用 context-management 的任务记录与 llm-wiki-engineering 的声明、Decision、来源和发布契约。不新建平行 Wiki，不复制 Git diff 或完整 Session。默认只读；先探测实际项目根、SCHEMA、任务目录和权限。无授权只给候选，不写文件。
## 开工与检索
读取批准 Goal、项目 AGENTS.md、已有 MEMORY.md（仅导航）、相关任务记录和 Wiki 索引。按项目、对象、版本、任务和有效状态检索；历史记录仅在追问原因或回溯时读取。核对当前代码/配置/测试，不能把旧摘要当事实。区分规范、实现、验证；发现漂移标记 review_needed，不能以代码自动覆盖已批准规范。
## 分类与路由
| 信息 | 权威位置 | 处理 |
|---|---|---|
| 临时进度、下一步 | 现有任务记录 | 更新检查点，完成后退出活跃列表 |
| 重要修改、失败、验证 | memory/events/YYYY-MM.jsonl | 按事件 ID 去重，引用任务、提交和证据 |
| 设计决定及原因 | 现有 Wiki Decision | 通过 Change Set 更新，保留替代关系 |
| 长期规则、方法、经验 | Wiki claims/pages | knowledge-capture → review → Builder → Verifier → publish |
| 未确认候选 | memory/inbox.jsonl | 不作为有效规则检索 |
| 跨项目方法 | Skill 候选补丁 | 独立验证及授权后晋升 |
| 纯格式修改、重复信息 | Git/任务记录 | NO_CHANGE，不另存记忆 |
## 修改算法
1. 比较旧知识、当前证据和新要求；先区分用户提问、临时安排、正式决定、实现变化、纠错。
2. 同一对象和范围检索稳定 ID。相同含义 NO_CHANGE 或 ADD_EVIDENCE；条件变化不可误合并。
3. 原知识曾正确而后来改变：SUPERSEDE，保留有效期、旧 ID、理由。原知识本来错误：UPDATE，保留纠错前后及证据，不虚构旧有效期。相同范围真冲突：CONTRADICT/FLAG_REVIEW，暂停受影响高风险操作。
4. 事件只记录发生过什么，不直接改变当前知识。事件至少有 event_id、task_id、occurred_at、summary、scope、evidence、outcome；有决策则引用其 ID。时间带时区；无证据标记 unknown，不声称已验证。
5. 正式知识使用既有 Change Set 和审批；检查基线、写入权限、锁及独立验收。候选与正式索引隔离。重复提交不得产生重复事件或声明；同 ID 不同内容停止并核对。不得删除历史来消除冲突。
6. MEMORY.md 仅维护入口、当前任务和权威引用，不复制规则正文。无实质变化不写。任务完成时清理活跃引用，保留原任务历史；交接被消费后不再默认注入。
## 触发与停止
开工、用户明确纠错、重要决策确认、任务完成、换手、Wiki 发布后按需执行。普通小任务由当前 Agent 处理，不强制调用专家。Hook 仅可提醒或收集候选；不得绕过审批。并发写入须单写者或宿主锁，基线漂移重新审查。权限不明、证据缺失、冲突未决时停止正式更新。
## 输出
只报告实际变化：路由、旧/新 ID、证据、待确认项、实际写入状态。无变化只报告 NO_CHANGE。不得把候选称作已发布。

## 会话恢复边界

当前 Goal、检查点、失败计数和执行进度属于任务状态，不直接发布为 Wiki；恢复只加载有效决定和相关知识。
