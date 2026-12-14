# 智囊团知识专家 v3 接入与验收说明

本项目已把 v3 Knowledge Architect 内容合并到 `.opencode/agents/knowledge-architect.md`，并接入三个新 Skills 与 Chief 路由。以下说明用于理解职责与后续验收；**不代表已在目标项目或实际 OpenCode 运行时完成验证**。

## 1. 统一职责
Chief 负责调度与授权；Knowledge Architect 负责知识提炼、冲突与变更提案；Data Knowledge 负责数据事实与血缘；专业专家或用户负责判断业务规则；Information Architect/Designer 可协助主题结构和审查呈现；Builder 负责批准后的实际写入；Verifier 负责独立验收。Project Steward 关联项目决策、进度与未决事项，不复制知识内容。不要给知识专家自行批准、发布或实际外发权限。

## 2. Chief 路由片段（按现有提示词实际结构合并）
- 当用户进行长期知识教学、项目纠错、规则变更、资料入库时，调用 knowledge-architect；传 project_root、operation、任务目标、原话/证据、权限、as_of/版本、已有知识位置。若只是一次性任务不强制入库。
- CAPTURE/INGEST 产生候选；REVIEW 返回一份统一审查单，按 ID 确认。不批准则不写正式知识。若用户确认的是部分条目，独立批次重建并审查；STOP 条目不应用。
- 仅在真实批准与授权后派发 Builder；输入提案、批准记录、基线、文件范围、预期行为。Builder 回报实际 diff、候选快照及版本。再由 Chief 派发独立 Verifier，不能只看作者结论。通过且具备发布授权时，执行旧 Wiki 的发布机制。没有 Task 权限或独立角色时，停在待验证状态。
- 查询、普通工作、低风险自动维护按需裁剪，不要求每次触发全部 Agent；AUTO 仅限已授权无语义变化操作。

## 3. 权威库发现与兼容性
实际项目已有 `.thinktank/wiki/` 时沿用其 SCHEMA、sources.json、claims.json、页面及索引。已有 `knowledge/` 并有项目明确约定时沿用它；两者均存在不新建第三套。先确认哪套权威，不迁移旧资料。新知识只新增或修订必要声明/主题，视图由同一数据生成。变更 JSON 不是 claims.json 的替代品。适配字段映射时保持旧 claim_id 和来源；type/epistemic/lifecycle/implementation 按旧模型记录，新的 proposal 风险不替代四类状态。

## 4. 变更操作记录
在授权工作区（例如项目既有 `.thinktank/` 的 staging 或 work/knowledge-changes/）存一次不可变 proposal.json、一份生成的 review.md，以及独立批准/验收记录。优先沿用已有日志/发布记录，不创建多套索引。不强制保存完整敏感对话，只保存必要片段及定位，权限不低于来源。重要字段变化、依赖或基线漂移需要新提案。示意批准记录字段：proposal_sha256、base_revision、approved_change_ids、approver、authority_evidence、approved_at、write_authorized、publish_authorized。批准记录来自真实系统/用户确认，由 Chief 记录并核验身份；不由模型自填充为批准。独立验收记录额外绑定候选快照、检查项、实际结果和证据。以上记录字段为集成建议，本包不提供审批系统和执行器。

## 5. 验收步骤（实际环境需执行）
1. OpenCode 能找到知识专家与三个 Skill，原 Wiki Skill 仍可使用；Chief 可发起任务。
2. 给真实短段落，核对审查单是否覆盖全部原话、标记 AI 推断、识别未知、只修改必要文件。
3. 未批准、拒绝、仅部分批准、变更期间源文件变化、无写权限：不应修改正式 Wiki。
4. 授权完成后，Builder 实际写入候选；Verifier 重读文件，对照原文和批准摘要；静态检查与独立语义验收分别记录。
5. 提供真实 RPT 及确认标签，从候选知识加载开始测试正例、反例、未知、例外与旧规则；未运行不能视为通过。
6. 通过并批准发布后验证消费者读取新版本；模拟失败时旧快照可恢复。跨主机并发由已有锁/发布机制保证，若无可靠锁则仅做单写者隔离验证。

## 6. 已知限制
Change Set 工具不提供审批、锁、ACL、知识转换或发布器；其结构检查不证明语义正确。OpenCode 中的 Agent/Skill 发现、Chief 实际调度、Verifier 独立性和宿主权限尚未在目标运行环境验证。示例来自假设 Timing 教学；实际项目阈值、分类、豁免与上报策略必须由业务负责人确认。
