# 验证与运行限制

## 2026-12-30 v1.0（P0–P8 真实运行修复与七项能力）增补后的当前限制

- **本机开发机 vs 公司内网目标机区分**（详见 [BASELINE_EVIDENCE.md](BASELINE_EVIDENCE.md) 与 [activation_acceptance.json](docs/evidence/activation_acceptance.json)）：
  - 本机开发机为 `ext4`，仅安装桌面版 `opencode-rune 2.6.4`（无 `opencode-cli` v2.5.0）、未安装 `sccache`、离线 Cargo 缓存无 `rusqlite`。
  - 公司内网目标机据实测报告拥有 `/tools/dk/tools/opencode/2.5.0/opencode.bin`、`sccache 0.15.0`、`rusqlite` 缓存，且 `$HOME`/工程根位于 NFS（需将 `TT_COORD_HOME`、`TT_STATE_HOME`、`TT_BUILD_HOME` 置于本机 XFS/ext4）。**工具就绪不等于已跑真实实验**。
- **已离线落地并通过全量回归**：P0 统一诊断与两阶段 bootstrap（`tt doctor/setup/start`）、P1 本地状态路径解析与 Storage Manager（`tt storage` 归档/备份/恢复/账本迁移）、P2 分页 Context Pack v2 与 Runtime↔`tt_coord` 桥接（`coord-client.mjs`）、P3 解耦 `ownership/dispatch/recovery` 模式与 `ReviewBridge` 派发接线、P4 只读 fail-closed Code Mode 门禁（`code-mode.mjs`）、P5 Fork/Experiments 隔离契约（schema v4）、P6–P7 只读 7 视图 `tt panel` + TUI 探测降级层 + 14 个 `.opencode/commands/tt-*.md`。
- **仍需在内网目标机完成实机验收（`NOT_TESTED`）**：OpenCode 2.5.0 真实插件/TUI/Slash Command 发现、真实双 Session 共享记忆、DeepSeek 2.5.0 Code Mode A/B Token 对照、真实 `recovery_bridge`/`review_bridge` 执行、3–4 Chief 并发与 `sccache` A/B 实测。

## 2026-12-28 v1.3 Batch A0–F 增补后的当前限制

- **已离线修复并验证（`codex/chief-collab-p0`，schema v3）**：Batch A0（`P0R-01` 跨 Chief `callID` 隔离）、Batch A1（`R2.1` `P0R-02..10`、4 进程多 Worktree 并发、30,010 事件双进程 CAS、v1→v3 迁移）、Batch B（opt-in `coord-task` 原子认领/DAG/`SHARED_WORKTREE_CONFLICT`、G3 权限对齐）、Batch C（G1 评审调度 `review`）、Batch D（R4 SQLite Mailbox + stdio MCP + G2 异议 + G4 决定同步 + v2→v3 迁移）、Batch E（R5 Context Pack/Wiki 校验与漂移检测）、Batch F（R6 评估指标 `NOT_AVAILABLE` 诚实报告 + 真实 `ReviewBridge` 子进程 `START`/`QUIESCENCE`/`valid_completion` 联调）。
- **环境阻塞 / 仍为 `NOT_TESTED`**：
  - 本机仅安装桌面版 `/usr/bin/opencode`（`opencode-rune 2.6.4`），无 `opencode-cli` 与授权多 Chief 实时模型会话 → 真实 4 Chief/8+ 角色协作（`EVAL-01..02` 实机部分、`EXP-04..05`、`HUM-04`）保持 `BLOCKED / NOT_TESTED`。
  - 本机未安装 `sccache` → `sccache` A/B 对比保持 `BLOCKED / NOT_TESTED`。
  - 离线 Cargo 缓存无 `rusqlite`（存在 `libsqlite3-sys-0.30.1.crate` 与 `sqlx-sqlite-0.8.6.crate`）→ 协调库继续使用 Python 标准库 `sqlite3` WAL 作为单一运行时。
- **权威未切换**：`coord-task` 与 `decision_refs` 仍为 opt-in/只读投影，不自动替换既有 `task-guard.mjs`、`Goal V2` 或 `review_records.py`；`review` 默认 `observe`；`MAIL-01..07` 保持 `SKIPPED_NOT_IMPLEMENTED`。

## 2026-12-28 v1.1 R0/R1 增补后的当前限制

- 本机已通过真实 `rustc/cargo 1.97.1` 完成 `tools/build_probe` 的 **2 路与 4 路**（各 3 次冷/热、shared/isolated/worktree）真实并发实验（详见 [cargo_r1.json](docs/evidence/cargo_r1.json)）。但仍未在公司真实大型 Rust workspace 上验证；probe `build.rs` 含 1600ms 人为睡眠仅用于观测锁与并发区间，不可当作业务加速倍数保证。
- 本机未安装 `sccache`，`sccache` A/B 对比保持 `NOT_TESTED`；未测试 OpenCode 2.5.0/2.6.x 真模型与多 Chief 实时协作；P0.2–P2（Rust + SQLite 共享状态、任务 DAG、原子认领、MCP、Mailbox、E5）仍为 `NOT_TESTED`。
- **不同 Goal 写入同一物理 Worktree 的并发冲突（待 R3 治理）**：P0 取消了跨 Chief 的全局角色禁写，因此不同 `goal_id` 的 Chief 与其他任务 Builder 在准入层均可能被允许编辑同一物理工作区的相同文件。R3 落地受管 `SHARED_WORKTREE_CONFLICT` 与范围校验前，并行写入必须使用独立 `git worktree`；不得为此恢复全局 Chief 写入限制。
- **内存不再管控**：按 v1.1 规范第 0.1 条，已删除强制内存准入与内存预算等待；`max_rss_kib` 与 `memory_pressure` 仅作非强制诊断。
- **声明式输入边界**：仅登记了 `--inputs-manifest` 的任务才会检测 git-ignored 生成物、有上限 glob 成员增删与外部 `artifact_ref` 摘要；未登记清单的任务保持 `declared_inputs_status: "UNDECLARED"`，不承诺覆盖未跟踪忽略文件或外部构建副作用。预检、运行、结束之间仍非原子源码快照。

## 历史记录（2026-12-27 b7c6a57，保留原事实）

- 本次环境没有 Rust、Cargo、OpenCode、sccache 或内网模型。Rust 探针与 CI 命令尚未在真实工具链执行。未测真实 build-dir 版本兼容、缓存命中、锁等待时长、编译提速或多 Chief 行为。无新 Runtime 数据库、MCP、会话通知、恢复、Wiki 自动路由或 E5 推理。
- 本机单用户、单管理目录和受信任宿主是前提。操作者与普通执行路径由宿主授权隔离。同 UID 可改脚本或登记表，不能作为恶意用户的安全边界。拒绝 NFS 管理目录。仅支持以工作树顶层为 Cargo workspace 的布局。未支持任意 Cargo 参数、交叉构建器和自定义环境转发。
- 仅本入口参与共享预算。采用短时锁配合有限等待，不承诺严格 FIFO 或无饥饿。-j 与测试线程限制不能阻止脚本、链接器或其他会话独立消耗资源。内存按申报值准入（**已于 2026-12-28 R0 移除强制门槛**），磁盘按启动前余量检查，无 OS 级强制配额。wait4 的 RSS 为单个进程高水位，磁盘为结束时占用，均非全机合计峰值。日志观察到等待不代表精确计时。
- 指纹覆盖 Git HEAD、受跟踪改动、普通未跟踪文件、根锁文件、所选环境和配置。不覆盖被忽略文件、外部生成物、子模块内部完整状态或运行中改动又还原的内容。预检、运行和结束之间不是原子源码快照。重要候选应使用独立受控 worktree 和外部验收。
- 支持的日志关键词为启发式分类。过滤常见凭据后仍可能包含敏感路径或业务文本，不得直接对外发送。只提供清理预览，无自动过期或删除，无 sccache 实验。异常退出保留记录，子进程脱离后需人工核对。依赖缓存、构建脚本、端口、数据库及共享目录都需单独审查。
- **v1.6.3（含 RC2 复审收口加固）可信决策交接、受控激活与统一启动入口边界说明（2027-01-02，基于 `5aaecca`，保持 14/37/1 与 Schema v7）**：
  - 已离线/跨进程验证（`OFFLINE_PASS` / `INTEGRATION_PASS`，81/81 套件）：基于真实 `e.tools` 的 `capability_route`（无 MCP 只读 DE 路由到 `RETURN_STRUCTURED_PROPOSAL_TO_CHIEF` 且不泄露 `tt_bin`/冲突 CLI 指令）、Schema v7 备份优先增量迁移（v6→v7）、`TT_STATE_HOME` 本地私有 `0700` 目录与 `0600` 原始证据文件哈希核验、单调状态 `dispatch_attempts` 同步与跨源冲突检测、DE 工具返回与 `session.execution.succeeded` 完成态分离（未完成不落库、失败即丢弃）、裁剪前严格 `DECISION_PROPOSAL` 捕获、`tt coord decision-ref submit --proposal-id --submitter-session` 强制父 Chief 绑定（仅操作者 `--operator-override` 豁免）、正常 `EXITED` DE 延迟激活与在线直提分离、内容寻址不可变决策文件 + SQLite CAS + 崩溃前恢复、结构化 benchmark JSON 实测证据门禁（移除自由文本正则，校验真实 `commit_sha`/`exit_code==0`/`samples`/`metrics`）与 `VERIFIED` 独立专家评审校验、脱离 `review_level` 的 fail-closed Builder 准入（按 SQLite 未激活提案/未结评审/阻塞异议/具体 `decision_id` 与策略摘要校验）、单事务无 `READY` 窗原子所有权移交 `transfer_coord_task_owner` + 子 Builder 继承父预认领、零 LLM Monitor 投影、`TT_LAUNCH_ID` 严格握手隔离的 `tt start --launch` 与 `execute_workbench_layout` 薄执行器（`--apply-layout`，零 `send-text`、无 `wezterm` 优雅回退）。
  - 信任模型边界：同 UID 且可运行任意 Shell 的进程不构成 OS 级强隔离；受保护目录 `0700` 与受控 CLI/Hook 入口可防模型 API 层自报身份或篡改，但不承诺抵御同 UID 恶意篡改保护区，强隔离需独立账号/受管宿主/Broker。
  - `NOT_TESTED`（待内网 `exp5` 实机 `H1–H7` 验收）：真实 OpenCode 2.5.0 + DeepSeek 模型下的无 MCP DE 提案闭环（`H1`）、外部干净仓同步与 `POLICY_AUTHORIZED` 落库（`H2`）、DE 正常退出后代提交与负例（`H3`）、三轴证据补证与 `consultative` 阻断 Builder（`H4`）、完整 L2/L3 `DE → Builder → Verifier` 闭环（`H5`）、真实操作者 `VERIFIED_HUMAN` v2 覆写（`H6`）、以及 2/4 Chief + 零 LLM Monitor + WezTerm GUI 实机分屏（`H7`）。
- **v1.6.2 Harness 减负与执行效率优化后的边界说明（2027-01-02，基于 `7673527`，保持 14/37/1 与 Schema v6）**：
  - 已离线/跨进程验证：确定性 Environment Context 预注入（含全局 `tt_bin` 与直白三轴策略指令）、非阻塞软提醒探索控制（不设硬性 Shell 上限）、`session.context` Python CLI 合并（稳态 1 次/轮）与耗时遥测、`THINKTANK_EXTRA_AGENTS`、插件加载失败 `stderr` 显式告警及 `performance` 门禁扩展（72/72 套件 PASS）。
  - **内网实机已证实（Round 1/2 `HOST_PASS`）**：K4 Stage 1 全 8 项（含 `role=chief VERIFIED`）、Stage 2 四 Chief + 只读 Monitor + 4 类子专家派发、4 linked worktree 冲突边界、Member Mailbox CAS + `STALE_HANDLER_EPOCH`、三轴 Policy 注入、受控 CLI 激活 `POLICY_AUTHORIZED`、以及真实 2/4 路 Cargo 36 样本并发构建。
  - **仍为 `NOT_TESTED` / 待 `exp4` 复验**：v1.6.2 在外部干净业务仓（无 `tools/tt`）上的 `exp4` A/B 效率与自治闭环（探查次数、首派 Builder 耗时、真实 `decision_refs` 落库、`conservative` 触发 Challenger、人类覆写闭环）、S2-C 恢复审批实机、`role_revision >= 2` 重启、交互弹窗减噪及 `sccache` A/B。
- **v1.6.1 生产闭环修复后的边界说明（2027-01-02，基于 `22243b4` 修复 Batches A–G，保持 Schema v6 与 14/37/1）**：
  - 已离线/跨进程复现并关闭 4 项 P0 与 3 项 P1 缺陷：真实决策作用域推导与防扩权（Batch A）、Decision Expert 完整验证链含实库派发回执/证据/角色版本匹配（Batch B）、身份轮次隔离/迟到旧轮次拦截/`CONFLICT` 入库与重启水位线恢复（Batch C）、Mailbox `handler_epoch` 全链防陈旧写（Batch D）、无 Shell 受控 MCP `coord_policy_decision_submit`（Batch E）、三轴策略行为门禁与 `session.context` 注入（Batch F）及只读 Shell 白名单减噪（Batch G）；回归 **71/71** 套件通过。
  - **仍为 `NOT_TESTED`（Batch H 必验，严禁以离线/CI 替代实机）**：内网真实 OpenCode 2.5.0 K4 Stage 2（4 Chief + 1 Monitor + 真实 `role=chief` 识别与重启续接）、真实 LLM 下系统架构师/Verifier/Challenger/Decision Expert 主动评审与 MCP 决策闭环、内网 4-way Cargo 与 `sccache` A/B、§13.1 自治对照实验。
- **v1.6 身份、Session、自治决策与多 Chief 协作增量落地后的边界说明（2027-01-02，基于 `5969af8` 增量提交 Batches A–G，Schema v6）**：
  - 已离线/跨进程集成验证：`ID-01..10`、`SE-01..05`、`AU-01..07`、`DE-01..08`、`CO-11..15`、`RU-02`、`RV-01..04`、`ME-01..03`、`MO-01..03`（详见 [docs/evidence/v1_6_acceptance.json](docs/evidence/v1_6_acceptance.json) 与 [docs/ASK_FIRST_AND_PERMISSION_AUDIT.md](docs/ASK_FIRST_AND_PERMISSION_AUDIT.md)）。
  - **仍为 `NOT_TESTED`（严禁以离线/CI 替代实机通过）**：内网 OpenCode 2.5.0 复验 `ID-01`（`role=chief` 且 `registered_verified_chiefs=4`）、K4 Stage 2（4 Chief + 1 Monitor + 4 linked worktrees + 真实 `THINKTANK_AUTO_COORD_CLAIM=1` + 真实 Decision Expert L2 裁决 + 真实人类批准/纠正 UI）、内网 4-way Rust Cargo 编译与 `sccache` A/B、实时 WezTerm/PD-Terminal 面板联调，以及 §13.1 Baseline vs Treatment 自治对照实验。
  - **同 UID 安全与外部写边界**：同 OS UID 开放无约束 Shell 仍非 OS 级沙箱；SQLite WAL 限本地盘（XFS/ext4），不跨 NFS 共享写；未激活 `Decision Policy` 时所有正式技术决策维持原有人工批准要求（不静默扩权）。
- **v1.5-R 独立复审六项反例与生产闭环修复后的边界说明（2027-01-01，基于 `c068e4f` 增量提交 Batches K1–K3）**：
  - `V15R-01..06` 及 §2.1–§2.3 三条生产链路均已完成动态复现、针对性修复与跨进程集成验证，详见 [docs/evidence/v1_5_r_acceptance.json](docs/evidence/v1_5_r_acceptance.json)。
  - **仍为 `NOT_TESTED`（严禁混作实机通过）**：内网 OpenCode 2.5.0 CLI 实机 K4 渐进试点（先 2 Chief + 1 Monitor，稳定后再扩至 4 Chief + 1 Monitor）、真实 DeepSeek 网关下独立专家评审与长会话恢复、内网 4-way Cargo / `sccache` A/B 及实时 Superhao/WezTerm 终端联动。
- **v1.5 生产协作闭环补充修复后的边界说明（2027-01-01，基于 `40bc4fc` 增量提交 Batches G–J）**：
  - `CL-01..CL-06` 的生产调用链与证据可信边界已在离线/跨进程真实类集成测试中闭环（未 monkeypatch `ReviewBridge`，双独立 Node 进程共享本地 SQLite 验证写冲突与 fail-closed，操作者授权 `verify_verifier_acceptance_receipt` 与恢复批准/执行分离）；详见 [docs/evidence/v1_5_acceptance.json](docs/evidence/v1_5_acceptance.json)。
  - **仍为 `NOT_TESTED`（严禁混作实机通过）**：公司内网真实 OpenCode 2.5.0 CLI（`/tools/dk/tools/opencode/2.5.0/opencode.bin`）上的 4 Chief + Monitor 实机联调、真实 DeepSeek 网关下独立子专家会话回执（`G07`）、内网真实 4-way Cargo 工作站验收（GitHub CI 仅覆盖 2-way smoke）、8 小时 soak 与可选 Superhao/WezTerm 终端联动。
  - **同 UID 安全边界**：操作者授权目录与受信回执防线在同 OS UID 且开放无约束 Shell 的环境下不能替代 OS 级多账号/容器隔离；强隔离仍须依赖受管宿主或独立账号。
- **v1.4 Monitor Chief / Control Plane 边界说明**：
  - 同 OS UID 下，若宿主开放不受限制的任意 Shell 执行，插件层只读守卫不能替代操作系统级多账号/容器隔离；强防篡改需由受管账号或独立受信 broker 提供。
  - 当前 `coord.sqlite` 为单机本地盘 WAL 架构，不支持跨主机直接共享 NFS 并发写 SQLite；`agent_list` 与 `tt panel` 已显式标注 `scope=single_host_sqlite_wal`。
  - 真实公司内网 OpenCode 2.5.0 CLI（`/tools/dk/tools/opencode/2.5.0/opencode.bin`）上的 `/tt-panel` 发现、TUI 嵌入位探测、4 Chief + 8 角色实机并发、8 小时 soak、真实 DeepSeek 纠偏语义回读及可选 Superhao/WezTerm 终端联调，在当前外网开发机均标记为 `NOT_TESTED`，须按 `docs/RUNBOOK_OPENCODE_2_5_0.md` 在内网隔离测试库实测。
