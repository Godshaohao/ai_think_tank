# 多 Chief 协作协议与 R2 只读共享状态底座

- 对应规范：v1.2（2026-12-28）
- 当前阶段：**R2（P0.2）只读投影与稳定身份已落地**；R3 原子认领/冲突治理、R4 SQLite Mailbox/MCP 尚未启用。

## 1. CLI 入口（复用 `tools/tt`，不影响既有 `tools/tt build`）

```bash
# 操作者指定本机私有目录（严禁置于 NFS；与 TT_BUILD_HOME 分离）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord init
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-project \
  --root /work/ai-lib --project-id proj-ai-lib --alias ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord register-worktree \
  --project proj-ai-lib --root /work/ai-lib-wt2

# 只读导入既有权威快照（绝不修改源 JSON/JSONL）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind events --source /work/ai-lib/.thinktank/runtime-v2/events.jsonl
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind task-guard --source /work/ai-lib/.thinktank/runtime-v2/task-guard.json
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind dispatch --source /work/ai-lib/.thinktank/runtime-v2/dispatch-state.json
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord import \
  --project proj-ai-lib --kind build-receipt --source /local/hao/tt/runs/<run_id>.json

# 有界只读查询（claim_enabled 恒为 false）
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord doctor
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord project status --project proj-ai-lib
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord agent list --project proj-ai-lib --limit 20
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord task list --project proj-ai-lib --limit 20
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord task show --project proj-ai-lib --task T1
env TT_COORD_HOME=/local/hao/tt-coord python3 -B tools/tt coord events query --project proj-ai-lib --after-seq 0 --limit 20
```

## 2. 安全与一致性保证

- **权威分离**：`task_projection` / `event_projection` 仅作只读投影；正式 Task/Goal/owner 写入仍归既有 Goal Loop V2 与 Runtime V2。
- **幂等与异常可观测**：
  - 同 `(project_id, source_name, event_id)` 且内容相同：跳过不重复插入。
  - 同 ID 但内容 SHA-256 不同：显式报 `EVENT_ID_CONFLICT`（退出码 `2`），不覆写历史。
  - 尾部未换行半行：游标停在该行之前，报 `PARTIAL_TAIL`，下次补全后无损续导。
  - 源文件轮转或截断：报 `SOURCE_ROTATED_OR_TRUNCATED`，保留既有历史并从头核对。
  - 坏 UTF-8 / 非法 JSON 行：累计 `error_count` 标 `DEGRADED`，不将 `UNKNOWN` 推断为 `DONE`。
- **防越界与隔离**：拒绝符号链接 DB 与源；拒绝非本地文件系统；所有查询按 `project_id` 强制过滤且 `limit ∈ [1, 100]`；不开放任意 SQL。
- **备份**：使用 SQLite Backup API（或受控停写 + `wal_checkpoint`），勿在活跃写入时直接复制裸 `.sqlite` 主文件而遗漏 `-wal`。

## 3. 未来 R3/R4 契约预留

- 消息、事件、委托请求与正式 Task 状态严格分离；`ACCEPT` 仅代表意向，正式 `CLAIMED` 须在 R3 原子 CAS 事务中完成。
- 未来 Rust（`rusqlite`）核心直接复用 `tools/tt_coord/schema.sql`（`PRAGMA user_version = 1`），无须重新定义模型。
