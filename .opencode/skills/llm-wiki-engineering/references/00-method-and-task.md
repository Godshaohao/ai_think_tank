# 00 — 知识工程的任务中心方法 / 执行选择

## 1. 定义任务而不是先定义页面
采用 Why / What / How：
- **Why**：用户最终要做什么决策？例如判断某库是否可进入正式 NL，或恢复上一轮架构权衡。
- **What**：实际需要哪些对象和证据？IP/文件/版本/Corner/Source/Decision/Check，而不是“先把全部 PDF 总结”。
- **How**：直接调用事实 API、查询 Wiki、全文检索原文、跨来源解释、更新候选 Wiki、人工确认。

错误示例：收到 200 个 PDF 就自动生成 200 个 IP 总结；未识别共用概念、版本和使用者问题。正确示例：从工程师常问的 20 个问题出发，给高频的 5 个知识对象建稳定页面，其他文档先原文可检索即可。

## 2. 知识选择（Selection）
候选知识应至少满足一个条件：会影响下次决策；能够帮助跨团队协作；频繁重复询问；会导致高风险错误；可复用方法或失败反例；专业术语需要明确统一定义。
**入库前四问**：是否有一手证据？是否有明确适用范围？是否与已有主张重复？是否可能过期/冲突？
- 不满足证据与范围的：存为 `hypothesis` 候选，不自动形成当前事实。
- 纯临时讨论：仅保留任务日志或不保存。
- 重要且争议大的：保留 Decision（问题/选项/取舍/反例/批准），不通过“总结”抹去少数观点。
- 跨项目通用的：先写 Method、经验证后再申请 Promote；不能因一次成功就新建 Skill。

## 3. 操作选择矩阵
| 用户意图 | 首选动作 | 非目标 |
|---|---|---|
| 查 RAW 最新 LEF | `FACTS` API | 不翻 Wiki 推断 |
| 某版本为何废弃 | `QUERY Decision` + 源证据 | 不只提供最新摘要 |
| 新 Release Note | `INGEST` 变更候选 | 不全量重建 |
| 审查当前知识库 | `LINT` + 样本人工验证 | 不把静态通过等同正确 |
| 跨团队长期复用规则 | `PROMOTE` | 不复制机密资料 |
| “截至某天的状态” | `QUERY as_of` 快照/事件记录 | 无历史时不能用当前事实填空 |
| 当前已知资料都找不到 | `UNKNOWN` + gap | 不编造或据此断言不支持 |

## 4. 主流程的严格输入/输出
输入：`task_id, project_root, operation, questions[], source_ranges[], as_of, permission_scope, write_authorized, role`。
中间产物：`source_inventory → extracted_candidates → entity_matches → evidence_decisions → changeset → validation → snapshot`。
输出：`answer/change proposals`；明确可追溯证据、范围和未处理项。

## 5. 停机条件（不要越跑越复杂）
- 权限不明；原始资料不可访问；关键表格解析错误；项目名/IP/Corners 混淆；来源真冲突且无批准规则。
- 无法复现的历史状态；候选发布版本索引不一致；新的结论只由其他 LLM 摘要支持；待发布测试失败。
- 首轮验证限定 2–3 个 IP、5–10 份不同类型资料、20 条真实问答；完成前不引入图数据库或多 Agent 编排。

## 6. 输出实例
`Operation=QUERY; Scope=ai_lib/IP X/2026-11-01; Decision=CONDITIONAL; Sources=[RAW file locator, approved guideline]; Exclusions=[older version]; Gaps=[formal link missing]; Next=[query NL links]`。

## 7. 可审计职责
Chief 决定任务/目标，Knowledge Architect 提取、对齐、说明；Data Knowledge 证明数据来源；System Architect 评估变更影响；Builder 实施；Verifier 独立复核。无工作授权不得由 Agent 擅自写项目文件。
