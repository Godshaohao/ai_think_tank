# 多 Chief 协作协议与共享状态底座（R2.1–R6 / Schema v3）

- 对应规范：v1.3（2026-12-28）
- 当前阶段：**Batch A0/A1/B/C/D/E/F（schema v3、R2.1 投影、opt-in R3 认领/DAG/冲突、G1 评审调度、R4 SQLite Mailbox + stdio MCP + G2 异议 + G4 权威决定同步、R5 Context Pack/Wiki 关联、R6 评估框架与 `ReviewBridge` 真实子进程联调）均已离线落地并通过测试**。
- 权威边界：`coord-task` 与 `decision_refs` 保持 opt-in / 只读投影，正式权威仍为 `task-guard.mjs`、`Goal V2` 和 `review_records.py`；`MAIL-01..07` 保持 `SKIPPED_NOT_IMPLEMENTED`。
- 环境阻塞（`NOT_TESTED`）：本机仅安装桌面版 `opencode-rune 2.6.4`（无 `opencode-cli` 与授权多模型会话），未安装 `sccache`，离线缓存无 `rusqlite`（有 `libsqlite3-sys-0.30.1` 与 `sqlx-sqlite-0.8.6`）。

## 1. CLI 入口（复用 `tools/tt`，不影响既有 `tools/tt build`）

```bash
# 1. 初始化或从 schema v1 显式迁移（先停导入，自动 SQLite Backup API 备份并校验）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord init
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord migrate

# 2. 登记项目、linked worktree 与受信来源（P0R-02/03/06）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-project \
  --root /work/ai-lib --project-id proj-ai-lib --alias ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-worktree \
  --project proj-ai-lib --root /work/ai-lib-wt2
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-source \
  --project proj-ai-lib --kind events --worktree-id wt-xxx \
  --path /work/ai-lib/.thinktank/runtime-v2/events.jsonl
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-source \
  --project proj-ai-lib --kind build_receipt_root --path /local/hao/tt/runs

# 3. 只读导入（仅限已绑定来源，绝不修改源文件）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind events --source /work/ai-lib/.thinktank/runtime-v2/events.jsonl
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind task-guard --source /work/ai-lib/.thinktank/runtime-v2/task-guard.json
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind dispatch --source /work/ai-lib/.thinktank/runtime-v2/dispatch-state.json
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind build-receipt --source /local/hao/tt/runs/<run_id>.json

# 4. 有界只读查询（projection_only, claim_enabled=false）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord doctor
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord source list --project proj-ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord project status --project proj-ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord task show --project proj-ai-lib --task T1
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord events query --project proj-ai-lib --task T1 --limit 20

# 5. R3 opt-in 原子任务认领 / DAG / 共享 Worktree 冲突检测 / 决定只读引用投影
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord coord-task register --project proj-ai-lib --task T1 --worktree-id wt-xxx --write-path src/lib.rs
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord coord-task claim --project proj-ai-lib --task T1 --owner-agent builder --owner-session ses_1
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord decision-ref list --project proj-ai-lib

# 6. G1 确定性评审调度（默认 mode=observe，不自动调模型）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord review tick --project proj-ai-lib --scope goal:G1 --trigger PERIODIC --evidence-digest sha256... --active-delta-seconds 2700
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord review list --project proj-ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord review issues --project proj-ai-lib --open

# 7. R4 SQLite Mailbox、G2 异议、G4 权威决定同步与 stdio MCP 服务
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord agent register --project proj-ai-lib --instance-id chief_a --role chief
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord mail send --project proj-ai-lib --sender chief_a --sender-role chief --to chief_b --kind TASK_REQUEST --subject "Review" --body '{"spec":"P1.md"}'
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord mail inbox --project proj-ai-lib --recipient chief_b --pending-only
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord decision-ref sync --project proj-ai-lib --scope-level project --approval-file /srv/approvals/D-1.json
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord mcp --project proj-ai-lib --actor chief_a --role chief

# 8. R5 Context Pack 与 R6 评估指标
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord context-pack build --project proj-ai-lib --task T1 --scope-ref proj-ai-lib --recipient chief_a --wiki-ref /path/to/ADR.md
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord context-pack verify --project proj-ai-lib --pack-id ctx-xxx --recipient chief_a
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord eval report --project proj-ai-lib --level OFFLINE --label check
```

## 2. 安全与一致性保证（schema v2）

- **来源与项目强绑定**：`sources` 表将每个 `source_id` 绑定至 `project_id`、`worktree_id`（或显式外部 `build_receipt_root`）、`source_kind` 与规范化路径；拒绝跨项目导入（`SOURCE_PROJECT_MISMATCH`）、未登记来源（`SOURCE_NOT_REGISTERED`）与父/叶符号链接（`O_NOFOLLOW` + `fstat`）。
- **多 Worktree 隔离**：`task_projection`、`sessions`、`event_projection`、`import_cursors`、`build_receipt_refs` 均按 `source_id` 隔离；`dispatch_attempts` 保留历史尝试。
- **真实 Runtime 字段契约**：`normalize_runtime_event` 兼容真实 `dispatch.mjs` 驼峰字段（`taskId`/`goalId`/`dispatchId`/`parentSessionId`/`childSessionId`）与旧 snake_case，检测冲突别名且不把实体 `id` 当全局 `event_id`。
- **Cargo v2 回执推进**：支持 `QUEUED → RUNNING → PASS/FAIL` 合法推进，拒绝状态回退（`STALE_RECEIPT_IGNORED`），终态同 ID 异内容报 `RECEIPT_CONFLICT`，严格校验 v2 `acceptance_eligible` 必须为 JSON 布尔值。
- **快照与 JSONL 完整性**：
  - 完整快照消失行标 `NOT_OBSERVED`（绝不推断 `DONE`/`FAILED`）；损坏快照保留上一代并标 `DEGRADED`。
  - 事务外流式校验 `[0:byte_offset]` 前缀 SHA-256，检出同 inode 同长度原地改写并标 `CONFLICT_REWRITE`（`conflict_flag=1` 粘滞保留）。
  - 事务外有界分批读取（500 行/批）+ 游标 `cursor_revision` CAS + 带抖动截止时间退避，双进程并发导入 30,010 条事件已离线收敛验证。
- **决策权威**：`decision_refs` 仅是对 `tools/goal_loop_v2/review_records.py` 权威记录的只读投影；Decision Expert 是独立审议负责人和建议者，非最终批准人。
- **显式迁移**：`user_version=1` 数据库不会静默改写；`tt coord migrate` 先使用 SQLite Backup API 备份并校验，再单事务迁移，多 Worktree 默认 `source_name` 歧义标 `AMBIGUOUS_REIMPORT_REQUIRED`。
