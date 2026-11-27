# 06 — 增量演进、影响分析、知识固化

## 1. 不再每次重建全库
源变化是触发器，不是“所有知识必须重写”的理由。对新增/修改/删除/权限撤销的来源，先定位其支持的 Claim，再定位页面、关联对象、检索片段和下游使用者。

## 2. 变更影响图
`Source → Claim → Page → Decision/Method → Tests/Consumers`。
- `supports` 源变化：将相关声明标记 review_needed，评估是否需更正。
- `depends_on` 前提变化：依赖声明需复查，**不是默认判错**。
- `supersedes` 仅适用于已确认的替代关系；过期文件仍可回答历史问题。
- `ACL revoke` 影响索引与缓存可见性，优先级高于发布摘要便利性。

## 3. Change Set（必须可审查、可回退）
| 字段 | 作用 |
|---|---|
| id / trigger_source | 追踪更新来源 |
| base_snapshot_id | 并发保护，不在错误版本上覆盖 |
| operations[] | CREATE/UPDATE/ADD_EVIDENCE/SUPERSEDE/FLAG_REVIEW/REMOVE_FROM_INDEX |
| before/after | 明确变更内容，不是“重写全文” |
| evidence / scope | 哪份资料在什么条件下支持修改 |
| impacted[] | 哪些页面、索引、测试或责任人可能受影响 |
| gate | 所需验证与审批人 |
| result | proposed/applied/verified/rejected/published |

## 4. 合并逻辑伪代码
```text
for source_change in discover_changes():
    affected_claims = find_claims_by_source(source_change.source_id)
    candidate_facts = parse_changed_source(source_change)
    for fact in candidate_facts:
        entity = resolve_identity(fact)
        prior = find_claims(entity, fact.scope)
        action = classify_delta(fact, prior)
        plan_change(action, source_evidence, affected_claims)
    build_impact_graph()
    run_static_lint_and_semantic_review()
    # no automatic publication until checks/authorization
```

## 5. Source 变更与 Wiki 变更分离
修改某个 PDF 的文件名不一定意味着专业结论改变；报告 `SOURCE_MOVED`，验证 locator 是否变化；新增相同事实只追加独立来源，不新建重复页。若正式 NL 发生切换，必须查询真实文件链接而不是凭 Release Note 自动改成最新。

## 6. 知识固化（Consolidation）
每次任务完成时从“结果”提取：已验证有效方法、关键设计决定及原因、反例、明确待解决问题；没有证据或无法复用的内容不自动持久化。去除冗余说法，保留原始事实/失败路径。

## 7. 更新事务四阶段
1. `prepare`：以已发布 snapshot 为 base 创建候选。
2. `validate`：lint + 语义审查 + 目标问题回归 + 权限审查。
3. `publish`：候选完整数据/索引原子可见。
4. `observe`：记录索引版本、失败反馈；有问题回滚指针并保留变更记录。

## 8. 对项目知识页面的克制策略
知识页少而精；一个概念对应稳定页面，历史以结构化事件和链接呈现。禁止为了展示“发展脉络”凭空创建 50 个小片段。图谱节点是有用途的对象，不是花哨图形。
