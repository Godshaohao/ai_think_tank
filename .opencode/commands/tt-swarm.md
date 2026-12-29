---
description: "规划多 Chief 并行任务 DAG、写路径隔离与冲突协商"
agent: chief
---

先预览任务 DAG 依赖、独立 Worktree、可写路径与 `tt build` 共享槽位配额。
确认后通过 `tools/tt coord coord-task` 原子认领；遇 `SHARED_WORKTREE_CONFLICT` 通过 Mailbox 协商，不恢复全局 Chief 禁写，不新增 Super Chief。参数：$ARGUMENTS
