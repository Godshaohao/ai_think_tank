# ADR 002　多 Chief 协作状态、只读投影与 Mailbox 边界

- 日期：2026-12-28
- 基线：`codex/chief-collab-p0` @ `d8fe2e8`（规范 v1.2）
- 状态：R2（只读投影与稳定身份）已落地；R3–R6 未启用

## 背景与决定

3–4 个独立 OpenCode 实例需要共享工程事实、相互发现并避免冲突，但不引入统管所有 Chief 的 Super Chief，也不制造双写权威。

1. **跳过可选文件 Mailbox 原型（R2-F）**：为避免文件与 SQLite 之间的迁移漂移与双写风险（参考 Agent Mail Rust #112），本仓库直接以单一本地 SQLite WAL 数据库（`TT_COORD_HOME/coord.sqlite`，`PRAGMA user_version = 1`）作为共享协作底座；不建立长期并行的文件消息权威。
2. **先实现只读投影（R2 / P0.2），不提前迁移旧写权威**：现有 Goal Loop V2、Task Guard、`dispatch-state.json`、`events.jsonl` 与 `TT_BUILD_HOME` 回执仍保持原有写入权威。R2 仅做受控只读导入与查询（`projection: true, claim_enabled: false`），不修改任何旧权威文件。
3. **稳定 `project_id` + 复合外键防串项目**：参考 Agent Mail Rust #187，所有表均以 `project_id` 作为复合主键/外键前缀。同一仓库的多个 linked `git worktree` 共享同一个不可变 `project_id`（按 `git-common-dir` 核验），独立仓库同名任务严格隔离。
4. **为什么当前以 Python 标准库 `sqlite3` 实现 R2**：本机及 CI 均预置 Python 3.11+（SQLite 3.46+ WAL/FTS5），而 `rusqlite` crate 尚未离线缓存。当前通过 [schema.sql](../tools/tt_coord/schema.sql) 冻结版本化契约；离线缓存或内网授权就绪后，可在不破坏 DB 与 CLI 的前提下替换为 Rust（`rusqlite`）实现。
5. **不做内存准入、不支持 NFS WAL、不开放任意 SQL**：与 v1.1 一致，仅在已验证本地文件系统启用 WAL；普通未启用协作的会话完全不受影响。

## 回退

停止 `tools/tt coord` 调用，保留 `TT_COORD_HOME` 供审计即可；R2 未修改任何旧 Goal/Guard/dispatch/build 权威，回退零数据损失。
