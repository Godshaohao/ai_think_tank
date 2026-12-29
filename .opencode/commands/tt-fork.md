---
description: "规划并受控创建隔离实验候选（Worktree + 共享预算）"
agent: chief
---

先以只读预览列出 `base_commit`、候选假设、独立 `worktree_id/branch_ref` 与共享 `budget_total`（标明 `native_fork` 或 `reconstructed_fork`）。
经用户确认后再通过 `tools/tt coord experiment` 创建候选；未批准候选不得进入正式 `decision_refs`，绝不自动合并。参数：$ARGUMENTS
