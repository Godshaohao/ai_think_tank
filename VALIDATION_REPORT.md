# AI Think Tank v0.4 — 交付校验报告

## 2027-01-02 v1.6.3 可信决策交接、受控提案激活与统一启动入口（Batches A–G，基于 `5aaecca`）

- **分支与基线**：`codex/chief-collab-p0`（基线 `5aaeccab5d3cc5111fbb61a866f14820e24d0dbb`；`main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 未动；维持 **14 Agents / 37 Skills / 1 生产插件入口**，SQLite 增量升级至 **Schema v7**，Decision Expert 严格保持 `shell: deny, edit: deny`，`opencode.json` 不静态启用全局共享身份 MCP）。
- **核心落地摘要（方案 3+）**：
  - **Batch A（P0-A 能力探测与提示词去噪，`CAP-01..04`）**：`environment-context.mjs` 新增 `extractAdvertisedTools` 与 `resolveCapabilityRoute`，按真实 `e.tools`、角色与权限分流 `DIRECT_VERIFIED_MCP` / `RETURN_STRUCTURED_PROPOSAL_TO_CHIEF` / `REQUEST_TRUSTED_ACTIVATION` / `UNAVAILABLE` / `UNKNOWN`；无 MCP 只读 DE 不再收到 `tt_bin` 与冲突的 `MUST activate CLI` 话术，改为返回单个严格 `DECISION_PROPOSAL` JSON 块即停。
  - **Batch B（P0-B Schema v7、派发同步与裁剪前捕获，`DISP-01..03`, `PROP-01..05`）**：新增 `decision_proposals` 表与 `decision_refs.proposal_id`（v1..v6→v7 备份优先增量迁移）；`store.py` / `importer.py` 支持本地私有 `0700` `TT_STATE_HOME` 受控源路径校验、单调状态 `dispatch_attempts` 导入（防旧快照回退 `COMPLETED`）与跨源冲突检测；`proposal-capture.mjs` + `proposals.py` + `runtime.mjs` 在通用输出裁剪**之前**捕获不可变 `DECISION_PROPOSAL` 并自动同步 `dispatch-state.json`。
  - **Batch C（P0-C 受控提案提交、内容寻址不可变文件与 CAS，`ACT-01..05`）**：新增 `tt coord decision-ref submit --project P --proposal-id PROP-...`（拒绝任意裸 `--caller-session`/`--decision-file`/`--scope-ref` 篡改）；分离在线直提（保留 `EXITED_DECIDER_SESSION` 拒绝）与已完成 Proposal 延迟激活（允许正常 `EXITED` DE，仍拒 `BLOCKED`/未完成/策略过期或变更）；修复 `policy.py` 先覆写后 CAS 及失败误删已生效文件的缺陷，改用内容寻址不可变文件 + 仅清理未引用临时文件 + 崩溃点可重放对账。
  - **Batch D & E（P0-D/E/F 实质证据、Builder 硬准入、人类覆写与可观测，`EVID-01..03`, `ADMIT-01..04`, `HUMAN-01..02`, `OBS-01`, `TRANS-01`）**：`policy.py` 升级实质证据校验（拒空文件、裸 `.py`/`.sh` 脚本、未完成 `DUE` 评审、同作者自审、跨 Goal/候选回执，且 `BLOCKING` 异议优先于性能数据）；`runtime.mjs` 在 `tool.execute.before` 对 `builder` 实施确定性准入（`consultative` 无 `VERIFIED_HUMAN` 批准阻断且不留孤儿任务；`L2/L3` 无生效决定阻断；`L0/L1` 授权快路径保留；派发前预认领防同 worktree 写冲突）；`tui_view.py` 零 LLM 投影提案/派发生命周期与 `next_action`。
  - **Batch F & G（P1 `tt start --launch` 与 P2 WezTerm 布局，`LAUNCH-01..07`）**：保留 `tt start` 默认 `plan_only=True` 向后兼容；新增 opt-in `tt start --launch [--layout single|dual|team] [--apply-layout] [--pane-id ID]`，强制预检本地 `0700` 非 NFS 目录/DB/项目，强制以唯一 `TT_LAUNCH_ID` 等待本次进程真实 `loaded` + `coordEnabled: true` 握手（不把进程存在或并发其他 Chief 历史事件当 READY），仅清理自身子 PID，保留用户 EDA 环境与空格路径；`wezterm_adapter.py` 提供显式 `--pane-id` 安全 argv 布局计划、`execute_workbench_layout` 薄执行器与无 `wezterm` 时优雅回退（不改 WezTerm Rust 核心、不用 `send-text`）。
  - **RC2 独立复审 6 项收口加固（`RC2-P0-1..4`, `RC2-P1-1`, `RC2-P1-P2`）**：
    - `P0-1`：`proposal capture` CLI 强制要求 `0700` 本地 `TT_STATE_HOME` / `.thinktank/runtime-v2` 下 `0600` 原始证据文件且 SHA-256 与 `raw_digest` 一致，并交叉核验 `dispatch_attempts`；`decision-ref submit` 强制要求 `--submitter-session` 为已登记 `VERIFIED` 非 monitor 父 Chief（仅操作者显式 `--operator-override` 可豁免）；
    - `P0-2`：分离 DE 工具返回与真实子会话完成——`tool.execute.after` 若早于 `session.execution.succeeded` 且无终端元数据，仅暂存原始证据并报 `AWAITING_SESSION_COMPLETION`，待 `session.execution.succeeded` 再落库，若收到 `session.execution.failed`/`interrupted` 则丢弃并报 `DE_FAILED_BEFORE_COMPLETION`；
    - `P0-3`：Builder 准入脱离不可信模型 `review_level`——Context Pack 透出 `pending_proposals_count` / `open_reviews_count` / `policy_digest` / `allowed_goals`，`runtime.mjs` 对降解上下文 fail-closed（`COORD_POLICY_CONTEXT_UNAVAILABLE`），有未激活提案（`PROPOSAL_ACTIVATION_PENDING`）/未结评审（`REVIEW_IN_PROGRESS_BEFORE_BUILD`）/阻塞异议或具体 `decision_id`/作用域/策略摘要不匹配均阻断；
    - `P0-4`：新增单事务 `transfer_coord_task_owner`（`coord-task transfer-owner`），不经 `READY` 消除 release→reclaim 抢占窗；`ownership.mjs` 允许子 Builder 继承父 Chief 预认领范围（防父锁子）且外部 Chief 仍被 `SHARED_WORKTREE_WRITE_CONFLICT` 拦截；`observe` 派发模式下对唯一在途 `DISPATCHING` 在 `session.created` 完成绑定以兼容 OpenCode 2.5.0 同步子代理；缺失 `task_id`/`write_paths` 时显式记录 `preclaim_skipped_no_task_metadata`；
    - `P1-1`：移除性能证据自由文本正则，改为校验结构化 benchmark JSON（`command`/`exit_code==0`/`samples>=1`/数值 `metrics`/真实 git `commit_sha` 或 `candidate_ref`）；`conservative` 独立评审要求 `COMPLETED` 且参与者含 SQLite `VERIFIED` 独立专家会话；
    - `P1/P2`：Launcher 注入 `TT_LAUNCH_ID` 严格匹配握手事件，并补齐 `execute_workbench_layout` 薄执行器（`--apply-layout`）。
- **验证分级（严格诚实，详见 `docs/evidence/v1_6_3_exp5_acceptance.json`）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：新增 9 组 v1.6.3 专项与 RC2 反例测试（5 Python + 4 Node），全量 `python3 -B tools/run_all_tests.py --with-graphviz` **81/81** 套件 PASS（0 FAIL），无 PyYAML 模式下 `validate_package.py` 通过，`SHA256SUMS.txt` 全量核验通过。
  - `NOT_TESTED`（待内网 `exp5` 实机验收）：OpenCode 2.5.0 + 真实 DeepSeek 模型 `H1–H7`（含 WezTerm GUI 真实多分屏与 2/4 Chief 联调）。

## 2027-01-02 v1.6.2 Harness 减负与执行效率优化（基于 `7673527` + 内网 Round 1/2 实机反馈）

- **分支与基线**：`codex/chief-collab-p0`（基线 `7673527`；`main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 未动；维持 **14 Agents / 37 Skills / 1 生产插件入口 / Schema v6**，无新数据库、无硬性 Shell 次数上限、暂不做 Rust 重写，先精准度量）。
- **核心改进**：
  1. **确定性 Environment Context 预注入（`environment-context.mjs` + `runtime.mjs`）**：程序化一次生成 `runtime=READY v1.6.2`、`opencode` 版本、`project_root`、`worktree`、项目语言/构建/测试入口、全局 `tt_bin` 绝对路径、工具可用性与当前 `role(VERIFIED,rev)`；移除诱发模型 57 次自检的 `re-verify authoritative state before write` 话术，改为明确“写锁由 Runtime 自动强执，业务仓禁止搜索 Harness 目录、读插件源码或排查 `coord.sqlite`”，并把三轴策略翻译成直白行为指令（`consultative`/`delegated`/`autonomous` + `conservative`/`aggressive` + `performance`/`stability`）。
  2. **轻量探索控制（`exploration-control.mjs` + `policy.json` `exploration_control.soft_threshold=3`）**：仅对连续冗余只读探查或业务仓内 Harness 自探查在达到软阈值后注入非阻塞提醒并记录 `exploration_efficiency` 事件；**永不阻断**正常代码研究、EDA/STA、Cargo 构建或测试，且任何写/派发/测试动作立即重置计数。
  3. **Context Hook Python CLI 合并与实测遥测（`context_pack.py` + `coord-client.mjs` + `runtime.mjs`）**：在 `context_pack.py` 内打包只读 `pending_inbox_preview`（`autoAcked=false`），将稳态每轮 `session.context` 的 Python CLI 启动次数从 2 次降为 **1 次**，并在 `coord_context_pack` / `context_preflight` 事件中记录 `contextHookMs`、`pythonCliCalls`、`pythonCliMs` 与 `explorationStats`。
  4. **收口内网 Round 1/2 暴露的 5 项实机问题**：
     - `identity-resolver.mjs` 支持操作者显式扩展 `THINKTANK_EXTRA_AGENTS`（兼容内网自定义 Agent 如 `lib-ws,project-steward`，仍拒绝未声明角色）；
     - `index.ts` 加载失败输出醒目 `stderr` `[THINKTANK FATAL]` 告警，杜绝 `TT_STATE_HOME` `0755` 静默 fail-open；
     - `policy.py` 将 `performance` 基准证据门禁扩展至 `in_scope_technical_design` + `selection_between_verified_candidates`；
     - `chief.md` §4.1 增加调查相关性与停止条件，`chief.md` / `decision-expert.md` 明确禁止以手写普通 `minutes.json` 自称 `POLICY_AUTHORIZED`；
     - 修复内网测试环境坑（`tests/test_v16*.py` 改用本地 `tests/` 导入避开 `site-packages/tests` 冲突；Node 测试显式隔离全局 `THINKTANK_TRANSPORT_ENABLED=1`）。
- **已验证证据分层（严格诚实）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：新增 `tests/test-v162-harness-efficiency.mjs`，全量 `python3 -B tools/run_all_tests.py --with-graphviz` **72/72** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 全量通过，`git diff --check` 无告警。
  - `HOST_PASS`（内网 OpenCode 2.5.0 Round 1/2 已实测）：K4 Stage 1 全 8 项（含 `role=chief VERIFIED`）、Stage 2 `S2-A`（4 Chief + 1 Monitor + 4 类子专家）、`S2-B`（4 linked worktree 冲突边界）、`S2-C`（Member CAS + `STALE_HANDLER_EPOCH`）、`S2-D`（三轴 Policy 注入）、`S2-E`（受控 CLI 激活 `POLICY_AUTHORIZED`）、`S2-F`（真实内网 2/4 路 Cargo 36 样本并发构建全绿）、以及 `exp3-B` 真实 DeepSeek Flash `autonomous` 0 次打断推进 `DE -> Builder -> Verifier`。
  - `NOT_TESTED` / 待 `exp4` 复验：v1.6.2 在内网外部干净业务仓（无 `tools/tt`）的 `exp4` A/B 效率对照（探查次数/耗时/外部仓真实 `POLICY_AUTHORIZED` 落库/`conservative` 触发 Challenger/人类覆写）、S2-C 恢复审批实机、`role_revision >= 2` 重启与交互弹窗减噪、`sccache` A/B。

## 2027-01-02 v1.6.1 生产闭环修复（Batches A–G，基于 `22243b4`）

- **分支与基线**：`codex/chief-collab-p0`（基线 `22243b4`；`main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 未动；维持 **14 Agents / 37 Skills / 1 生产插件入口**，Schema 仍为 **v6**，无新增数据库或 Super Chief）。
- **独立反例复现与全量闭环修复（Batches A–G）**：
  - **Batch A（P0 真实决策作用域推导与防扩权）**：修复 `review_records.py::verify_policy_authorized_decision_record` 与 `policy.py::evaluate_decision_route`：强制 `scope_level='goal'` 下 `goal_id == scope_ref`、禁止目标受限策略下扩权到 `scope_level='project'`、强制 `worktree_ids` 受限时禁止省略 `worktree_id`、强制调用 `_assert_scope_authorized(..., required_actions=('decision','approve'))` 拒绝仅 `read` 权限授权文件，并在 `activate_policy_decision` 中由 SQLite 受信任务/派发记录推导作用域。
  - **Batch B（P0 Decision Expert 完整验证链）**：`activate_policy_decision` 原子核验当前调用者 `caller_session == decider_session`、SQLite 实时 `VERIFIED` 非 `EXITED` 身份、精确 `decider_role_revision` 与 `decider_activation_epoch` 匹配（拦截虚构 `999`）、真实 SQLite `dispatch_receipt_id`（`review_requests`/`dispatch_attempts`/`coord_tasks`）与真实 `evidence_refs`（逐条查库或查工作区文件/提交）。
  - **Batch C（P0 身份轮次隔离、冲突同步与重启恢复）**：`identity-resolver.mjs` 彻底分离历史 `lastVerifiedRole` 与当前轮次 `role`/`turnVerified`——未登记会话与新轮次缺 `agent` 时在 `requireVerified=true` 下拒角色敏感工具（不再继承上轮 `chief`）、已关闭轮次记录 `closedTurnKeys` 拒绝迟到旧事件回滚角色；`runtime.mjs` 取消 `!obs?.conflict` 过滤使 `CONFLICT` 实时同步到 SQLite、强制协调模式下开启 `requireVerified=true`、重启时从 SQLite 预热 `roleRevision`/`activationEpoch` 并透传 `sourceNamespace`；`store.py` 区分活跃同代 `STALE_ROLE_REVISION` 拦截与 `EXITED`/`STALE` 重启续接递增 `activation_epoch`。
  - **Batch D（P0 Mailbox `handler_epoch` 全链闭环）**：`mailbox.py` 与 `cli.py`/`mcp_server.py` 将 `(handler_session, handler_epoch)` 原子 CAS 贯穿 `claim_member_message_handler`、`respond_task_request` 与 `ack_message`，旧会话（epoch 1）在被新会话（epoch 2）接管后无法再 ACK 或覆盖响应。
  - **Batch E（P1 Decision Expert 受控无 Shell 提交接口）**：`policy.py::submit_policy_decision` + `mcp_server.py` 新增仅向 `decision-expert` 暴露的 `coord_policy_decision_submit`（与只读 `coord_policy_status`），无需开放 `shell`/`edit` 权限即可经完整 Batch A/B/F 校验落盘激活并通知 Chief。
  - **Batch F（P1 三轴策略行为化与运行时注入）**：`policy.py::compute_behavioral_requirements` 将 `autonomy`（`consultative`/`delegated`/`autonomous`）、`risk_appetite`（`conservative`/`balanced`/`aggressive`）与 `effective_priority`（`performance`/`stability`/`simplicity`/`evolution`/`balanced`）转化为确定性行为规则与激活期证据门禁（如 `conservative` 需独立评审/验证证据，`performance` 候选择优需基准/构建/实验证据），并经 `context_pack.py` 与 `runtime.mjs` 实时注入 `session.context`。
  - **Batch G（P1 降低宿主只读权限重复确认）**：在不放开任何 `edit:* ask` 或有副作用 `shell:* ask` 的前提下，为 `chief.md`、`builder.md`、`verifier.md` 与 `validate_package.py` 补齐严格只读的文件/Git/Coord 检查白名单，并更新 `docs/ASK_FIRST_AND_PERMISSION_AUDIT.md` 与 `docs/INTRANET_AI_DEPLOY_AND_PILOT_GUIDE.md` 的 Stage 2 实机剧本。
- **验证分级（严格诚实）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：新增 `tests/test_v161_production_closure.py` 与 `tests/test-v161-identity-closure.mjs`，全量 `python3 -B tools/run_all_tests.py --with-graphviz` **71/71** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 全量通过，`git diff --check` 无告警。
  - `NOT_TESTED`（Batch H 实机必验）：内网 OpenCode 2.5.0 K4 Stage 2 四 Chief + 只读 Monitor + 真实专家主动评审闭环 + 4-way Cargo + §13.1 自治对照实验。

## 2027-01-02 v1.6 身份、Session、自治决策与多 Chief 协作（Batches A–G：`ID-01..10`, `SE-01..05`, `AU-01..07`, `DE-01..08`, `CO-11..15`, `RU-01..02`, `RV-01..04`, `ME-01..03`, `MO-01..03`）

- **分支与基线**：`codex/chief-collab-p0`（基线 `5969af8`；`main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 未改动；维持 **14 Agents / 37 Skills / 1 生产插件入口**，无新数据库、无 Super Chief、无内存准入管控）。
- **分批增量提交**：
  - **Batch A (`807e2fd`, `ID-01..04`, `ID-10`)**：新增 `.opencode/plugins/thinktank-runtime/identity-resolver.mjs` 并接入 `runtime.mjs` 与 `tools/validate_package.py`（14-agent manifest 静态一致性核对）；修复 OpenCode 2.5.0 `prompt(e.agent=null)` → `context(e.agent='chief')` 的 `role=UNKNOWN` 升级（同步 `model`）；过滤 `title`/`summary`/`compaction` 辅助请求不覆盖主角色；同轮冲突标 `CONFLICT` 拒角色敏感写/派发并放行只读诊断（`tests/test-v16-batch-a-identity.mjs`）。
  - **Batch B (`d243793`, `ID-05..09`, `SE-02..05`)**：Schema 升级至 **v6**（`schema.sql` / `store.py` / `migrate.py` 备份优先增量迁移 v1..v5→v6）；新增 `agents.{role_revision,role_status,role_provenance_json,activation_epoch,member_id,source_namespace}`、可选显式 `members`/`member_bindings`（重名不合并、多角色不并权）、`coord_tasks.{author_session,author_member_id}` 强制 Verifier 独立性（`VERIFIER_INDEPENDENCE_VIOLATION`）、以及 `recovery.py` 长进程未停写时拒同 worktree 接管（`ISOLATED_WORKTREE_REQUIRED`）（`tests/test_v16_batch_b_sessions_members.py`）。
  - **Batch C (`e94759c`, `AU-01..07`, `DE-01..08`)**：在 `review_records.py` 与新增 `tools/tt_coord/policy.py`（`tt coord policy activate|revoke|status|evaluate` & `tt coord decision-ref activate-policy`）落地三轴正交 `Decision Policy`（`autonomy` × `risk_appetite` × `architecture.priority` + `scope_preferences`）与硬性保留操作红线（`HARD_RESERVED_ACTIONS`）；`Decision Expert` 获授权正式裁决产出 `proof_kind='POLICY_AUTHORIZED'`（绝不伪造 `VERIFIED_HUMAN`，核验 SQLite `VERIFIED decision-expert`、无未解 `BLOCKING` 异议、CAS `expected_revision`、不覆写受保护人工决定，而人类修订永远可 supersede 机器决定）；完成全仓 14 Agent / 37 Skill / `AGENTS.md` ask-first 与权限审计（`docs/ASK_FIRST_AND_PERMISSION_AUDIT.md` + 静态防回归 lint）（`tests/test_v16_batch_c_policy_and_decisions.py`）。
  - **Batches D/E/F (`0dedae2`, `CO-14`, `ME-01..02`, `MO-01..02`, `RV-01..04`)**：`mailbox.py` 支持可选 `recipient_kind=member` 原子单处理者 CAS（`claim_member_message_handler` + `EXITED`/`STALE` 接管递增 `handler_epoch`）；`context_pack.py` 仅注入 `VERIFIED_HUMAN` 与当前未撤销/未过期策略的 `POLICY_AUTHORIZED` 决定；`tui_view.py` 零 LLM 面板新增 `registered_verified_chiefs`、`unique_members`、`conflict_count`、`active_policy` 三轴、`decision_breakdown` 与 `review_lifecycle`（`tests/test_v16_batch_def_collab_memory_monitor.py`）。
  - **Batch G**：归档 [docs/evidence/v1_6_acceptance.json](docs/evidence/v1_6_acceptance.json)、同步文档与 K4 Stage 2 实机指引、全量回归与 `SHA256SUMS.txt`。
- **验证分级（严格诚实）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：`python3 -B tools/run_all_tests.py --with-graphviz` 全量 **69/69** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 全量通过，`git diff --check` 无告警。
  - `NOT_TESTED`：内网 OpenCode 2.5.0 Stage 2（4 Chief + 1 Monitor + 4 linked worktrees + 真实 `role=chief` 复验 + 真实 DE L2 裁决 + 4-way Cargo + §13.1 Baseline vs Treatment 对照实验）。

## 2027-01-01 内网 OpenCode 2.5.0 实机兼容性热修（双布局 `DEFAULT_TT`、`PYTHONHOME` 隔离、`EXITED` 退场与内网 AI 操作手册）

- **分支与基线**：`codex/chief-collab-p0`（基线 `28d69ed`；保留 `index.ts` `Plugin.define` 原样，已由内网实机证实 OpenCode 2.5.0 原生解包加载；维持 **14 Agent / 37 Skill / 1 生产插件入口**）。
- **核心改动**：
  - `.opencode/plugins/thinktank-runtime/coord-client.mjs` & `tui.mjs`：新增双布局自动探测 `resolveDefaultTtPath`（`TT_BIN`/`THINKTANK_TT_BIN` → 仓库 3 级 `../../../tools/tt` → 全局 `~/.config/opencode/` 2 级 `../../tools/tt`，兼容 `realpathSync` 软链）；封装 `cleanPythonEnv` 剔除宿主 `PYTHONHOME` 跨版本污染；`tui.mjs` 补齐 `process.env.PYTHON3 ?? 'python3'`。
  - `.opencode/plugins/thinktank-runtime/recovery-executor.mjs`：外部恢复桥子进程 env 同步剔除 `PYTHONHOME`。
  - `.opencode/plugins/thinktank-runtime/runtime.mjs`：`TT_STATE_HOME` 非 `0700`/缺失报错输出具体路径、权限与 `chmod 700` 提示；`cleanup()` 正常退出为活跃 `liveSessions` 补发 `EXITED` 心跳；`sendHeartbeat()` 遇 `HOST_INSTANCE_CONFLICT` 自动移出 `liveSessions`。
  - `tools/tt_config/doctor.py`：新增 `state_home`（`0700` 校验 + 修复命令）与 `python_env`（`PYTHONHOME` 冲突预警）诊断项。
  - `docs/INTRANET_AI_DEPLOY_AND_PILOT_GUIDE.md`：面向内网 AI 代理的热修落地、双副本软链统一、旧探针清理与 K4 渐进试点标准操作手册。
- **验证分级**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：新增 `tests/test-host-env-compat.mjs`，全量 `python3 -B tools/run_all_tests.py --with-graphviz` **65/65** 套件通过（0 FAIL），`SHA256SUMS.txt` 全量校验通过，`git diff --check` 无告警。
  - `HOST_PASS`（由内网 OpenCode 2.5.0 现场已证实）：单 Chief `Plugin.define` 加载、`coordEnabled: true`、20s 连续心跳、`WAITING_TOOL ⇄ STALE ⇄ ACTIVE` 翻转。
  - `NOT_TESTED`：内网 OpenCode 2.5.0 双 Chief / 四 Chief 并发写冲突、跨 Chief 信箱与 `/tt-panel` 实时联调（按 `docs/INTRANET_AI_DEPLOY_AND_PILOT_GUIDE.md` 执行）。

## 2027-01-01 v1.5-R 独立复审收口（Batches K1–K3：`V15R-01..06` 与生产闭环 §2.1–§2.3）

- **分支与基线**：`codex/chief-collab-p0`（基线 `c068e4f5972ff0f0b961e34153caa6e77b9b85bc`；`main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 保持未动；维持 **14 Agent / 37 Skill / 1 生产插件入口**，无新数据库、无 Super Chief、无记忆配额）。
- **前置动态复现**：在 `c068e4f` 上逐项运行动态反例，全部复现 `V15R-01..06` 原始缺陷，见 [docs/evidence/v1_5_r_acceptance.json](docs/evidence/v1_5_r_acceptance.json)。
- **增量修复（3 批独立提交）**：
  - **Batch K1 (`5847d13`, `V15R-01..04`)**：统一 `verify_operator_authorization`（强制 `project_id`/`action`/`version>=1`/非空 `verifiers`/`host_scope`/精确 `goal_id` 匹配与单描述符防 TOCTOU）；恢复 `create/approve/execute` 全链校验权威 `owner_session`/`owner_epoch`/活动状态与 `candidate`/`plan` 绑定，`runtime.mjs` 从 SQLite 查真实 `owner_epoch >= 1`；`agent_heartbeat` 拒绝活跃跨宿主改写（`HOST_INSTANCE_CONFLICT`）与 `UNKNOWN` 降级权威角色，`runtime.mjs` 仅追踪确认注册成功的 `liveSessions`（`tests/test_batch_k1_auth_recovery_host.py`）。
  - **Batch K2 (`cc02dd0`, `V15R-05..06` + §2.2)**：`project_decision_ref` 收口至 `sync_decision_from_review_record` 单一原子覆盖路径并拦截无 `task_id` 改标、复活 `REVOKED`/`SUPERSEDED` 及草稿覆盖 `VERIFIED_HUMAN`；空 `write_paths` 认领原子写入 `['*']` 写意图、`update_task_scope` 补写缺失意图、`ownershipMode=enforce` 绕过缓存实时查库；新增 opt-in `THINKTANK_AUTO_COORD_CLAIM=1` 与 `THINKTANK_REQUIRE_COORD_CLAIM=1` 接通派发→认领→范围守卫→`session.deleted` 释放闭环（`tests/test_batch_k2_decisions_and_intents.py`）。
  - **Batch K3 (§2.1 + §2.3)**：按作用域累计活跃时间并接通 `reviewMode=enforce` 生产自动评审链（缺 `THINKTANK_REVIEW_BRIDGE_MANIFEST` 显式报 `BLOCKED_UNVERIFIED_BRIDGE` 绝不静默降级，配置清单后双竞态 Chief 进程经真实 `ReviewBridge` 仅触发 1 次 `START`）；`context_pack.py` 改为类型化精确 `(scope_level, scope_ref)` 与精确 `goal:<id>` token 匹配消除 `goal:G1`/`goal:G10` 前缀串扰；`runtime.mjs` 在 `enforce` 下对截断 >5 条批准决定触发 `DECISION_CONTEXT_INCOMPLETE` 写门禁；验证 Chief A→B 离线 `TASK_REQUEST`→读取不自动 ACK→`respondTaskRequest`→认领→显式 `ackMessage` 闭环（`tests/test_batch_k3_review_and_mailbox_chains.py`）。
- **验证分级（严格诚实）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：`python3 -B tools/run_all_tests.py --with-graphviz` 全量 **64/64** 套件通过（0 FAIL，含 `SHA256SUMS.txt` 全量校验与 `git diff --check` 无告警）。
  - `NOT_TESTED`：公司内网 OpenCode 2.5.0 CLI（`/tools/dk/tools/opencode/2.5.0/opencode.bin`）K4 渐进试点（2 Chief + 1 Monitor → 4 Chief + 1 Monitor）、真实 DeepSeek 网关独立评审子会话、内网 4-way Cargo 与 `sccache` A/B、实时 Superhao/WezTerm 终端联调。

## 2027-01-01 v1.5 Follow-up（生产协作闭环补充修复 Batches G–J：`CL-01..CL-07`）

- **分支与基线**：`codex/chief-collab-p0`（基线 `40bc4fcdfc835c1a4d4e2c78aec8a9b7cbb5cdc7`；保持 `main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 不变；维持 **14 Agent / 37 Skill / 1 生产插件入口**）。
- **增量修复（4 批独立提交）**：
  - **Batch G (`c4bfc42`, `CL-01`/`CL-05`)**：将 `tools/tt_coord/review_scheduler.py` 严格对齐正式 `goal_loop_v2.review_bridge.ReviewBridge`（`start(request, on_prepared)` / `reconcile(request, intent)` / `quiescent(receipt)`），在外部调用前经短事务 CAS 持久化不可变 `intent`；在 `mailbox.py` 同步人类决定 `v1 -> v2` 时自动将同作用域旧修订标为 `SUPERSEDED`；在 `runtime.mjs` 接入默认 `observe`、DB CAS 去重、零 LLM、永不由 Monitor 触发的评审触发链路（`tests/test_batch_g_review_bridge.py` 使用未修改的真实 `ReviewBridge` 与隔离可执行 fixture）。
  - **Batch H (`ee2a4a5`, `CL-02`/`CL-03`)**：在 `review_records.py` 新增 `verify_verifier_acceptance_receipt` 与 `verify_recovery_approval_receipt`；`tasks.py` 拒绝任意磁盘 JSON、缺失必填字段、符号链接、工作区内文件、调用方替换已固定 `candidate_ref` 及跨任务/候选复用回执；`recovery.py` 强制 `approve_recovery_request` 仅转 `WAIT_APPROVAL -> APPROVED` 并新增 `execute_approved_recovery`（需受信桥执行回执证明 `old_writer_stopped=True`、`fencing_enforced=True` 与新 `owner_epoch` 绑定才转 `EXECUTED`）；`runtime.mjs` `manual` 恢复分支幂等落库 `WAIT_APPROVAL` 并可在 Monitor 面板可见（`tests/test_batch_h_verified_done_recovery.py`）。
  - **Batch I (`f4f2bf5`, `CL-04`/`CL-06`)**：`runtime.mjs`/`coord-client.mjs` 自动解析真实 Git `worktree_id`（与 `store.py` 同源算法），默认接通跨进程 `coord.listActiveIntents()` 守卫且在 `ownershipMode=enforce` 遇到数据库不可用时 **fail-closed**（`COORD_INTENTS_UNAVAILABLE`）；修复默认角色为 `UNKNOWN`（绝不默认 `chief`）、跨宿主活跃 ID 冲突检测（`HOST_INSTANCE_CONFLICT`）、轻量节流心跳（`RUNNING`/`WAITING_TOOL`/`IDLE`/`BLOCKED`/`EXITED`）、`context`/`compaction` 传递真实绑定 `goalId`/`taskId` 与未读信箱非自动 ACK 摘要及 `events.jsonl` 自动入库（`tests/test-batch-i-live-runtime-coord.mjs` 双独立进程实测）。
  - **Batch J (`CL-07`)**：新增 4 Chief + Monitor 端到端集成测试（`tests/test_batch_j_monitor_e2e.py`）、扩充 `docs/RUNBOOK_OPENCODE_2_5_0.md` §6 内网隔离库实机剧本、归档 [docs/evidence/v1_5_acceptance.json](docs/evidence/v1_5_acceptance.json) 并全量重跑测试与 `SHA256SUMS.txt`。
- **验证分级（严格诚实）**：
  - `OFFLINE_PASS` / `INTEGRATION_PASS`：`python3 -B tools/run_all_tests.py --with-graphviz` 全量套件通过（含新增 Batch G/H/I/J 及 `SHA256SUMS.txt` 校验）。
  - `NOT_TESTED`：公司内网 OpenCode 2.5.0 CLI 实机、真实 DeepSeek 网关独立子专家会话（`G07`）、内网 4-way Cargo 实机（GitHub CI 仅 2-way smoke）及实时 Superhao/WezTerm 终端联调。

## 2026-12-28 v1.2 P0-FOLLOWUP + R2（SQLite 只读共享投影与稳定身份底座）

- **分支**：`codex/chief-collab-p0`（保留 `main` @ `b3c6524` 与 Draft PR #1 @ `ff6419e` 不变）。
- **批 1 `d8fe2e8`（P0-FOLLOWUP）**：
  - `runtime.mjs`：动态派发继承受信父会话 `goal_id`（拒绝冲突/伪造 `input.goal_id`，报 `GOAL_BINDING_MISMATCH`），防止同 Goal 重启 Chief 绕过委派；允许两个明确不同 `task_id` 的动态任务同时在途并逆序绑定（不再误报 `DISPATCH_IDENTITY_AMBIGUOUS`），重复同 `task_id` 报 `DUPLICATE_DISPATCH_BLOCKED`，跨 Chief 复用 `task_id` 报 `TASK_IDENTITY_MISMATCH`。
  - 同步 `chief.md` §5.4、`docs/RUNTIME_V2_INTEGRATION.md` 的 Decision Expert 嵌套只读委派说明；在 `AGENTS.md` 与 `KNOWN_LIMITATIONS.md` 明确不同 Goal 共享同一物理工作区冲突留待 R3 治理。
- **批 2（R2 只读投影与协议 ADR）**：
  - 新增 [ADR_COORDINATION.md](docs/ADR_COORDINATION.md) 与 [COORDINATION_PROTOCOL.md](docs/COORDINATION_PROTOCOL.md)（决定跳过可选文件 Mailbox 原型以避免双写，基于版本化 `tools/tt_coord/schema.sql` `user_version=1` 直接构建单一 SQLite WAL 底座；因本机未缓存 `rusqlite`，当前以 Python 标准库 `sqlite3` 实现且零外部依赖，后续可平滑切换 Rust 实现）。
  - 新增 `tools/tt_coord/` 与 `tools/tt coord` 薄路由（不影响 `tools/tt build`）：稳定 `project_id` 跨 linked worktree 绑定、旧 `events.jsonl` / `task-guard.json` / `dispatch-state.json` / build receipt 只读幂等导入、冲突/半行/轮转/坏 UTF-8 检测及有界索引分页查询（`claim_enabled: false`）。
- **验证状态**：
  - `OFFLINE_PASS`：`tests/test_tt_coord.py` **4/4 PASS**（含 4 独立进程并发读、备份保持 `project_id`、10,000 事件索引分页）；`test-task-ownership.mjs`、`test-runtime-ownership-v2.mjs`、`test-resilience-v2.mjs`、`test-runtime-v2.mjs` 全通过；全量 `python3 -B tools/run_all_tests.py --with-graphviz` **37/37 PASS**。详见 [coordination_acceptance.json](docs/evidence/coordination_acceptance.json)。
  - `SKIPPED_NOT_IMPLEMENTED`：`MAIL-01..07`（按 ADR 002 跳过文件 Mailbox 原型）。
  - `NOT_TESTED`：R3 原子认领/冲突治理、R4 SQLite Mailbox/MCP、真实 OpenCode 2.5.0/2.6.x 多 Chief 真模型协作（`MAIL-10..24`）。

## 2026-12-28 Chief 协作协议 P0 修复（分支 `codex/chief-collab-p0`，基于 `ff6419e`）

- **范围隔离**：保持 Draft PR #1（`codex/p0-1-cargo-build-isolation` @ `ff6419e`）仅含 Cargo P0.1 范围；本批独立分支修复审查发现的 4 个 P0 协作缺陷 + 1 项 P1 展示口径（不新增 Agent / Skill / 插件，维持 14 Agent / 37 Skill / 1 生产插件入口）：
  1. **跨 Chief 所有权误拦截（`.opencode/plugins/thinktank-runtime/ownership.mjs`）**：移除 `candidate.delegated_by === session || chief` 中的无条件 `|| chief`，改为按委派会话或同 `goal_id` 限定限制范围；同 Goal 重启 Chief 仍受阻，无关 Chief（不同 Goal 或未绑定）可正常写无关文件与执行无关 `cargo check`。
  2. **按 Task ID 而非角色去重派发（`.opencode/plugins/thinktank-runtime/runtime.mjs`）**：当调用显式携带 `task_id`（或预声明 `prepared`）时按 `task_id` 去重，允许同 Chief 并行派发不同任务的 Builder（无 `callID` 时 `inflightKey` 同步纳入 `task_id`）；未带 `task_id` 的盲重试仍保留同角色防护。
  3. **统一 Decision Expert 独立派发协议**：同步 `.opencode/agents/chief.md` §6、`.opencode/skills/decision-analysis/SKILL.md` 与 `AGENTS.md`，明确 Decision Expert 可直接派发获准只读专业专家（禁派 Builder、禁改 Goal/AC、禁与 Chief 递归互派；宿主不支持嵌套时由 Chief/可信桥协助）。
  4. **接通新版 Cargo v2 回执契约**：同步 `.opencode/agents/builder.md`、`chief.md` §8.2、`verifier.md`，要求传递并核对 `receipt_id`/`execution_status`/`candidate_status`/`evidence_status`/`acceptance_eligible`。
  5. **P1 展示口径清晰化**：`chief.md` §8.3 显式区分 `AUTO_AC_PASS`、`WAIT_HUMAN`（对应 Goal V2 `USER_REVIEW`）、`PASS`、`BLOCKED`、`LIMIT`（对应 `BUDGET_LIMIT`/`STALLED`）、`RETHINK`，不另建第二套 Goal 状态机。
- **验证状态**：
  - `OFFLINE_PASS`：`test-task-ownership.mjs`、`test-runtime-ownership-v2.mjs`、`test-resilience-v2.mjs` 及全量 `python3 -B tools/run_all_tests.py --with-graphviz` 均通过（含 439 项 SHA-256 校验）。
  - `NOT_TESTED`：多 Chief 真实 OpenCode 2.5.0/2.6.x 跨会话并发协作、SQLite 共享状态（R2）与 MCP/Mailbox（R4）仍待后续阶段实施与实机验收。

## 2026-12-28 v1.1 R0（P0.1-FIX）+ R1（真实 2/4 路 Cargo 并发验证）

- **分支与基线**：`codex/p0-1-cargo-build-isolation` 基于 `b7c6a573a83344c18cec18005de387e95797a14f`（PR #1 保持 Draft，未合入 `main`）。
- **核心变更**：移除强制内存准入（`--memory-mib` 仅兼容忽略，`init` 明确标注 `cpu_source`）；新增 `schema_version=2` 不可变回执与 `execution_status`/`candidate_status`/`evidence_status`/`acceptance_eligible` 分离（修复 D1、旧 v1 兼容及 v2 `evidence_refs` 清空篡改检测）；新增 `status --receipt`；新增可选 `register --inputs-manifest` 声明式输入指纹（修复 D2，`glob` 流式早停且校验 `allowed_external_roots` 类型、路径穿越与符号链接逃逸）；`bench_tt_build.py` 移除内存参数并增加主机/sccache/v2 回执校验；CI 增加 `cargo-concurrency-smoke` Job。
- **文档同步**：扩展 `IMPLEMENTATION_REPORT.md` 的逐条 `REF-01..16` 表，并同步 `README.md`、`docs/INSTALL_AND_TEST.md` 与 `docs/BUILD_MANAGER.md`。
- **验证状态**：
  - `OFFLINE_PASS`：`tests/test_tt_build.py` **14/14 PASS**（含 3 项加固回归）；全量 `python3 -B tools/run_all_tests.py --with-graphviz` **36/36 PASS**（439 文件校验）。
  - `REAL_CARGO_PASS`（本机 8 vCPU / ext4 / `rustc+cargo 1.97.1`）：`bench_tt_build.py --jobs-matrix 2,4 --repeats 3 --reserve 1` **PASS**（`fmt/check/clippy/test` 全 PASS，2/4 路 `shared` 均观测到真实 target 锁等待，`isolated`/`worktree` 零锁等待且 `build.rs` 真实重叠 `1.535–1.600s`），证据已脱敏归档于 [cargo_r1.json](docs/evidence/cargo_r1.json)，增量矩阵见 [delta_acceptance.json](docs/evidence/delta_acceptance.json)。
  - `BLOCKED` / `NOT_TESTED`：`sccache` 未安装（`FIX-11`）、真实业务大型 Rust workspace、内网 OpenCode 2.5.0/真模型以及 R2–R6（`COORD-01..28`）仍待后续阶段实施与实机验收。

## 2026-12-27 P0.0 与 P0.1 构建隔离

- 上游 b3c6524，初始离线 34 组通过。代码候选 c187052 执行 python3 -B tools/run_all_tests.py --with-graphviz --json，36 组通过，0 失败。包含 12 项新进程测试。后续 CI 配置和报告另行打包核验。
- 实测捕获并修复 status 沿用上次构建失败退出码导致轮询退出。覆盖同槽竞争、四个独立进程、双 worktree、超时、父进程被杀、旧指纹失效、路径和参数拒绝、资源不足。构建子进程为测试替身。
- python3 -B tools/bench_tt_build.py 在项目外的新目录运行后返回 2，缺 rustc、cargo，真实编译 BLOCKED。没有真实宿主验收。参见 [离线记录](docs/evidence/offline.json)、[真实实验入口返回](docs/evidence/cargo.json)、[逐项判定](docs/evidence/acceptance.json) 和 [工作站操作](docs/BUILD_MANAGER.md)。

## 2026-12-21 P0A + P0B-1 精准补丁落地、停滞复审复用缺陷修复与包校验对齐

- 基于 `456f8764cc808f6ba5f28e48ea7b96e4e128d5fe` 核验并合入 `AI_Think_Tank_P0A_P0B_456f876`（保持 **14 Agent / 37 Skill / 1 生产插件入口**，未改动 Transport/Runtime/Task Guard）：
  1. **P0A — Builder 包装解包与停滞先审议**：
     - `tools/goal_loop_v2/opencode_adapter.py`：`completed_builders()` 改为经 `self.session_info()` 解包 OpenCode `{"data": ...}` 响应；补充 `tests/test_v2_adapter.py` 回归覆盖（包装/非包装放行、错角色与失败仍拒）。
     - `tools/goal_loop_v2/controller.py`：停滞判定（`stall >= stall_rounds`）移至 `review_gate()` 之后。**在全量回归中捕获并修复原补丁缺陷**：原补丁仅比对 `stall_review_round == self.s['round']`，在后续轮次因 `round` 自增而恒为 `False`，导致同一 `review_id` 无限复用直至打满 `BUDGET_LIMIT`（造成 `test_controller.py` 8/34 用例失败）。现按 `review_id` 持久记录 `stall_review_ids` 与 `dispatched_review_ids`，仅允许真正新增的 `COMPLETED/CONTINUE` 审议在停滞阈值处获得一次有界续跑，已用/重复 `review_id` 及 `observe` 模式立即有界停止为 `STALLED`。
  2. **P0B-1 — Chief 决策停止边界与 Decision Expert 嵌套审议授权**：
     - `.opencode/agents/chief.md` 新增 `### 6.1 决策与停止依据`；`.opencode/agents/decision-expert.md` 升级角色定位与 6 个只读嵌套 `subagent` 显式放行（`challenger`、`philosopher`、`system-architect`、`product-expert`、`data-knowledge`、`verifier`，仍严禁 `builder` 与写工具）。
     - **包校验对齐**：同步在 `tools/validate_package.py` 的 `NESTED_AGENTS` 登记 `decision-expert` 的 6 个允许子角色，恢复严格静态校验全绿。
- **验证状态（严格区分离线 / Mock 宿主 / 实机未测）**：
  - `OFFLINE_PASS`：`python3 -B tools/run_all_tests.py --with-graphviz` 全量离线套件通过（含 `validate_package.py` 14 Agent / 37 Skill、`test_controller.py` 35/35、`test_v2_adapter.py` 20/20、`manifest` SHA-256）；`test_patch.py` 4/4 通过。
  - `MOCK_HOST_PASS`：`tests/test_opencode_production_transport.py` 4/4 通过（本机 OpenCode 2.6.4 + Mock）。
  - `NOT_TESTED`（迁入内网后待实机验证）：内网 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 下 `decision-expert` 嵌套只读子会话是否被宿主权限实际放行且隔离写入、真实 `ReviewBridge` 停滞后 `COMPLETED/CONTINUE` 放行与重复候选停止、以及 `OPTIMIZATION.md` 中列明的 P0B 其余项 / P0C / P1。

## 2026-12-20 审议补丁审查修复（中文 Locale / 缺 git 兜底）与网络重试上限收敛至 2 次

- 基于 `843a6a9`（`codex/think-tank-deliberation`）完成独立代码审查与定点修复：
  1. **修复中文 Locale 下 `candidate_fingerprint()` 崩溃（P0）**：`tools/goal_loop_v2/deliberation.py` 调用 `git rev-parse`/`git ls-files` 时显式固定 `LC_ALL=C` / `LANG=C`，修复 `zh_CN.UTF-8` 环境下因 `git` 输出中文错误导致非 Git 工作区全部误报 `BLOCKED`（19/33 用例失败）的缺陷；同时补齐宿主机缺失 `git` 命令时的 `FileNotFoundError` 安全降级，并在 `tools/goal_loop_v2/controller.py` 收敛 `review_candidate()` 异常，在 `tests/test_controller.py` 新增中文 Locale 回归测试。
  2. **瞬时网络重试上限收敛为 `2` 次**：`.opencode/plugins/thinktank-runtime/policy.json` 与 `retry.mjs` 默认 `retry.max_retries` 由 `4` 调整为 `2`（最多 2 次额外重试、共 3 次请求），同步更新 `tests/test-runtime-v2.mjs`、`tests/test-resilience-v2.mjs` 与 `docs/RUNTIME_V2_INTEGRATION.md`（协议纠正 `protocol_recovery.max_attempts` 仍保持独立配置 `2`）。
- **本机实测（默认 `LANG=zh_CN.UTF-8`）**：`python3 -B tools/run_all_tests.py --with-graphviz --with-opencode-e2e` 全量 **35/35 套件 PASS**（含 14 Agent / 37 Skill / 1 生产插件入口、34 项 Controller 测试、414 文件 SHA-256 校验）；`tests/test_opencode_production_transport.py` **4/4 PASS**（真实 OpenCode 2.6.4 + Mock）。内网 OpenCode 2.5.0 真模型与生产只读审议执行器仍为 `NOT_TESTED / BLOCKED`。

## Chief 审议、独立复核与决策记录

- 基线 `545783c755587e94046bde22723d06dbf534c751`。包内 408 文件校验通过。默认沙箱运行 30/32 套件通过，回环代理和 Node 子进程受限。允许本地测试依赖后，基线 32/32 通过。
- A 复现。把新增 G01/G02 断言应用于基线，得到回归后直接 Builder 派发，以及停滞终态缺审议原因。R 组有对照提示和证据判据，未复现任何真实会话沉默。
- B/C 路由与方法。14 个 Agent、37 个 Skill，继续使用一个生产 Runtime 入口。P0 分离定案前独立意见、Chief 回应、受控纪要与生效决定。授权时记录读回，文件或批准条件不明保留草案。上游来源及指定提交可达性见 [Skill 矩阵](docs/SKILL_MATRIX.md)。
- D Goal V2 已在程序路径接通回归/停滞、审议优先于任务所有权、可信回执重查和累计预算。33 项 Controller、19 项 Adapter、7 项记录测试覆盖当前控制流。默认 `observe`。指定桥的协议已接通；生产只读执行器和真实模型闭环未配置。
- E P0 全量回归 `python3 -B tools/run_all_tests.py --with-graphviz` 34/34 通过。P1 分开交付 S05–S08 的架构选项、接口走查、短委派回执和决定/验收回读方法。
- OpenCode 2.5.0 本机实测。隔离工作区借宿主 API 创建了两个子会话，`decision-expert` 与 `challenger` 均核实角色、父会话和空闲状态。Provider 调用量 0。读写隔离、真实参与率、Chief 回应率、断连续跑及最终 Builder 放行待实机验证。
- 合成读回示例。Controller 报告必要 AC2 回归，独立审议完成并回传重大异议 O1，Chief 标记 ACCEPTED，随后才派 Builder。另一个用例中，首次回执丢失，授权记录先读回 INTERRUPTED；resume 查询同一审议后把同 ID 更新至 revision 2、COMPLETED，三个参与者引用可回读。生效决定由独立审批测试覆盖。示例均无真实模型发言。
- 26 项逐项结果、复验方法与生产前提见 [验收矩阵](docs/ACCEPTANCE_PLAN.md#chief-审议试点)。配套 [回退步骤](docs/GOAL_LOOP_V2.md#五独立审议关口) 和 [授权记录配置](templates/REVIEW_RECORDS.md)。

## 2026-12-20 Transport Adapter P2.6 — 协议兼容性、零执行协议纠正闭环与 Chief 局部故障隔离

- 基于 `a5fd94614452d2ed3f4f178bf134e6120c21a47d`（P2.5），**不新增 Agent（维持 13）、不新增 Skill（维持 37）、不新增独立插件（单一 `.opencode/plugins/thinktank-runtime/` 入口）**，围绕内网实测暴露的 `stray_or_unwrapped_dsml_marker` 与 `Failed to drain Session` 补齐协议兼容与 Agent 级恢复闭环：
  1. **Rust + JS 双引擎 Codec 兼容与细化原因（`rust_transcoder/src/lib.rs` + `dsml-transcoder.mjs` + 重编 77 KB `dsml_transcoder.wasm`）**：
     - **普通正文 DSML 引用零误判**：在 `Outside` 扫描层增加 `InspectCandidate` 标签前瞻，支持 Markdown 围栏、行内反引号、Markdown 引用行（`> ...`）、中英文引号包裹（`"<｜DSML｜...>"` / `'<...>'` / `「...」` / `（...）`）、无属性/占位标签提及（`<｜DSML｜parameter>` / `<｜DSML｜invoke name="...">`）、行内闭合标签提及（`省略 </｜DSML｜ calls>`）及正文内联 `<｜DSML｜ calls>`，1 字节与整块切分 100% 一致输出 `TEXT_RESPONSE_OK` 且零误执行。
     - **裸 `<invoke>` 有条件确定性兼容（`allow_bare_invoke: true`）**：仅当未加引号/围栏/引用、属性严格合法、紧随 `<parameter>` 或 `</invoke>`、工具在 `toolMap` 声明、全部内部参数与 `</invoke>` 显式闭合且上游干净 `stop + [DONE]` 时方才经延迟闭合放行（遥测记录 `compat_bare_invoke: true`）；`THINKTANK_TRANSPORT_ALLOW_BARE_INVOKE=0` 时显式报 `MISSING_CALLS_ENVELOPE`；断流/残缺/未声明工具均释放 0 个 `}`。
     - **孤立 `<parameter>` 严格拒绝并可纠正**：报 `TOOL_PROTOCOL_MISMATCH: ORPHAN_PARAMETER:<name>`，零执行。
     - **细化 `reason` 分类（沿用现有 `outcome/reason`，不新增复杂错误框架）**：`MISSING_CALLS_ENVELOPE`、`ORPHAN_PARAMETER:<p>`、`UNSUPPORTED_TOOL_SYNTAX:<d>`、`INCOMPLETE_TOOL_ARGUMENT:<d>`、`UNKNOWN_TOOL:<t>`、`TOOL_SCHEMA_INVALID:<d>`、`AMBIGUOUS_TOOL_INTENT:<d>`。
  2. **协议错误与网络 Retry 彻底分离 + 零执行模型纠正闭环（`retry.mjs` + `adapter.mjs` + `response.mjs` + `runtime.mjs` + `policy.json`）**：
     - `retry.mjs` 将适配器协议错误独立归类为 `PROTOCOL_ERROR`（绝不进入指数退避网络 Retry、绝不误报网络重试耗尽触发 Session Recovery），路由至 Transport 单一协议纠正权。
     - **独立开关与预算**：`policy.json` 新增 `transport_adapter.protocol_recovery: { enabled: true, max_attempts: 2 }`（支持 `THINKTANK_TRANSPORT_PROTOCOL_RECOVERY=0|1` 与 `THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS`）；Transport 全局关闭时自动联动关闭；协议纠正次数按 `sessionID` 独立统计、与网络 Retry 计数分离，并在 `session.step.ended`（含 Compaction 后）重置。
     - **零执行确认门禁**：仅当 `deferredClosesEmitted === 0 && toolsExecuted === 0`（`zeroExecutionConfirmed: true`）且未超 `maxAttempts` 时，经实测验证的 OpenCode `session.retry` + 下次 `http.request` 注入单次简短纠正反馈（明确告知上一工具未执行及具体原因；`UNKNOWN_TOOL` 附可用工具清单），在不递归调用 `session.prompt`、不污染持久会话转录的前提下由原 Session 续跑；执行状态未知时强制 `BLOCKED_EXECUTION_UNKNOWN` 拒绝纠正，达上限报 `EXHAUSTED`，全部记录至 `.thinktank/runtime-v2/events.jsonl`（`kind: "protocol_recovery"`）。
  3. **Chief 规则定点收敛（`.opencode/agents/chief.md` §1/§2/§5.3/§8.2/§8.3）**：补充局部故障隔离（单分支失败仅暂停自身及下游依赖，独立分支继续推进）、协议纠正后保留 task_id/规格引用续跑、Builder 失败禁止 Chief 自动接管、以及模型纯文字声称未落盘/无回执不可判定完成；保留 Reference Dispatch，未把 Runtime 逻辑塞入 Chief Prompt。
- **验证状态（严格区分 5 态，`FAIL = 0`）**：
  - `OFFLINE_PASS`：`cargo test` **7/7 PASS**；`test-codecs.mjs`（Rust WASM vs JS 1B/5B/7B/全块差异全一致）；`python3 -B tools/run_all_tests.py` 全量 **31/31 PASS**（含 `test-transport-integration.mjs` P2.6 开关/零执行门禁/预算耗尽/会话隔离/`events.jsonl` 持久化、`test-runtime-ownership-v2.mjs` Chief 防接管、`manifest` SHA-256）。
  - `MOCK_HOST_PASS`：本机真实 `/usr/share/opencode/opencode-cli` v2.6.4 + Mock 上游：
    - `tests/test_opencode_production_transport.py` **4/4 PASS**（单插件覆盖：正文引用 DSML 正常输出、裸 invoke 兼容及关闭后纠正、首次 `ORPHAN_PARAMETER` 纠正续跑写盘 1 次 + `events.jsonl` 证据、连续错误 `maxAttempts=2` 耗尽与 `PROTOCOL_RECOVERY=0` 独立关闭、多工具部分失败零重复副作用、并行 Builder A 失败不阻塞 Builder B、模型口头声称完成但无产物时 `goal_loop_v2 verify` 判 `FAIL`）。
    - `_build/transport_adapter/tests/test_opencode_264_host.py` **9/9 PASS**；`tests/test_opencode_proxy_e2e.py` **5/5 PASS**。
  - `REAL_MODEL_HOST_PASS`：**仅限用户此前在内网 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 对 P2.4 隔离版实测已覆项**（353.7s 长生成、20/20 连续工具调用、3/3 15KB Write、50KB 分块 Write、双 Session、Subagent、Compaction、非目标模型透传）。
  - `NOT_TESTED`（**迁入内网 OpenCode 2.5.0 后的 P2.6 实机必验项**）：确认内网 **OpenCode 2.5.0** `session.retry` Hook 在收到 SSE `TOOL_PROTOCOL_MISMATCH` 时是否与 2.6.4 一致允许 `e.decision = { retry: true, delay }` 触发原 Session 纠正生成（若 2.5.0 宿主不支持在 `retry` 放行 200 SSE 错误，须明确记录并改走现有 Session Recovery / Goal V2 续跑）；真实 DeepSeek 模型下裸 invoke 兼容率、正文引用 DSML 实测、Runtime Guard 共存与 Chief → Builder → Verifier → Goal V2 真实业务闭环。

## 2026-12-20 Transport Adapter P2.5 — 可靠性收敛、三级独立开关与生产 Runtime 灰度集成

- 基于 `c8e3297`（P2.4）与用户在内网真实 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 的实测证据，完成正式生产灰度集成：**保持 13 Agent / 37 Skill / 1 个生产插件入口（`.opencode/plugins/thinktank-runtime/`）**，保留 `tools/tool_stream_proxy/` 作为独立应急备用方案。
- **P0 缺陷先复现后修复（已验证）**：
  1. **SSE 结束条件收紧（`response.mjs`）**：修复前 `c8e3297` 在 `stop` 后无 `[DONE]`、`[DONE]` 缺失 `finish_reason`、未知 `finish_reason: "error"` 三种异常结束下均误返 `TOOL_CALL_VALIDATED` 并释放了延迟闭合 `}`。P2.5 统一引入 `classifyUpstreamEnding()`，默认 `sse_end_contract: "stop_and_done"`（支持显式 `done_only`），严格要求干净 `stop` + `[DONE]` 才释放闭合符；`stop` 无 `[DONE]`、`[DONE]` 无 `finish_reason`、未知终态、`length`、`content_filter` 与用户取消均释放 0 个 `}`。同时保留 V4.1 空格兼容与干净 `stop + [DONE]` 下所有内部 `</parameter>`/`</invoke>` 均闭合时省略外层 `</｜DSML｜ calls>` 的安全放行。
  2. **WASM Handle 生命周期统一托管（`adapter.mjs` + `response.mjs`）**：修复前 `c8e3297` 在中止/清理分支出现 `wasmHandles=1` 泄漏。P2.5 将幂等 `transcoder.dispose()` 纳入 `RequestContext.registerDisposer()` 与 `AbortSignal` 监听；50 路混合（正常/中止/503/取消）压力测试后 `activeCount=0, registeredSlots=0, hostReqIds=0, wasmHandles=0`。
  3. **遥测字段语义纠偏（`response.mjs` + `dsml-transcoder.mjs`）**：将易混淆的 `sdk_accumulated_arg_bytes` 更名为 `emitted_arg_json_bytes`，新增 `wasm_handles_active`，保留 `parser_peak_buffered_bytes` 与 `rss_mb`。
- **三级独立开关与防双重转换（`policy.json` + `runtime.mjs` + `adapter.mjs`）**：
  - 全局开关 `THINKTANK_TRANSPORT_ENABLED` 默认 `0`（生产关闭），优先级高于一切 Profile；关闭时不加载 WASM（子进程实测 `isWasmLoaded() === false`）、不注册 `http.request`/`http.response`/`session.retry` 传输 Hook、不注入 DSML Prompt、不影响 Runtime Guard / Context / Recovery / Goal V2。
  - 引擎开关 `THINKTANK_TRANSPORT_ENGINE=rust|js`（`js` 模式子进程实测 `isWasmLoaded() === false`）；模式开关 `THINKTANK_TRANSPORT_STREAMING_MODE=incremental|buffered`；模型级白名单（默认 `native`，未知及非目标模型原样透传）。
  - 防双重转换：`THINKTANK_TRANSPORT_ENABLED=1` 与 `THINKTANK_TOOL_STREAM_PROXY=1` 同开立即 fail-fast 报 `TRANSPORT_PROXY_CONFLICT`；并在进程级 `WeakSet` 标记已改写 `Request`，避免误留旧独立插件时重复改写。启动配置校验冻结，日志严禁输出 API Key。
  - Codec 工厂统一命名为 `codecs/registry.mjs`，确保 `tools/validate_package.py` 单一插件入口校验零放松。
- **验证状态（严格区分 5 态）**：
  - `OFFLINE_PASS`：`python3 -B tools/run_all_tests.py` 全量 **31/31** 套件通过（含 `package`、`manifest`、`tests/test-transport-integration.mjs`）；`_build/transport_adapter` 离线单测（`test-codecs.mjs` / `test-reliability.mjs` / `test-perf.mjs`）全部通过。
  - `MOCK_HOST_PASS`：本机真实 `/usr/share/opencode/opencode-cli` v2.6.4 + Mock 网关：
    - `tests/test_opencode_production_transport.py` **3/3 PASS**（仅挂载单一 `.opencode/plugins/thinktank-runtime/`：① `ENABLED=0` 原生透传；② `rust` 与 `js` 双引擎 15KB V4.1 写盘 + Runtime Guard 拦截 `.thinktank/runtime-v2/task-guard.json` + `goal_loop_v2 verify` PASS；③ `stop` 缺 `[DONE]` 零残缺落盘 + 双 Chief 并发隔离）。
    - `_build/transport_adapter/tests/test_opencode_264_host.py` **9/9 PASS**（含 `test_1` 单一生产插件 + Runtime Guard `enforce` 跑通 Read/2K·5K·15K·50K Write/Edit/Shell）。
  - `REAL_MODEL_HOST_PASS`（**仅限用户先前在内网 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 对 P2.4 隔离版实测已覆项**）：353.7s 真实长参数生成（2,039 SSE 事件）、20/20 连续工具调用、3/3 15KB Write、50KB 分块 Write、双 Session 并发、Subagent、Compaction、非目标模型透传。
  - `NOT_TESTED`（**P2.5 生产合并版迁入内网 OpenCode 2.5.0 后的灰度必验项**）：生产单一插件开启/关闭/JS 回退实机切换、Runtime Guard 共存、多工具中途断流与真实网络异常后 `wasmHandles/activeCount` 归零、真实业务 Chief → Builder → Verifier + Goal V2 全链路，以及单次 50KB 长 Write 实测。

## 2026-12-20 模型级传输兼容：Model Profiles + 本地透明 Tool-Stream 代理

- 基于 `09c2ba2` 落地模型级传输兼容机制（不新增 Agent / Skill / 独立插件，维持 13 Agent / 37 Skill 与单一 Runtime V2 入口）：
  - **Phase 0 诊断探针**：新增 `tools/transport_diagnostics/probe_tool_stream.py`（零依赖 Python 3），支持在内网一键跑 4 组对照（`tools_text_only`、`tool_choice_none`、`no_tools_text`、`sentinel_protocol` 10KB Python 语法/解析率与首字节/最大间隔统计）。
  - **Phase 1 本地透明转换代理**：新增 `tools/tool_stream_proxy/`（`profiles.py` / `protocol.py` / `server.py` / `__main__.py`），默认仅监听 `127.0.0.1`。对命中 `model_profiles` 缓冲模型的带 `tools` 请求使用每请求随机哨兵 + 头/体分离（raw unescaped body）转为普通文本流，实时隔离 `reasoning_content` 并还原为标准 OpenAI `delta.tool_calls` SSE；对非目标模型及无 `tools` 请求原样字节透传；中途断流绝不发 `finish_reason: "tool_calls"` 或 `[DONE]`。
  - **Runtime V2 联动**：新增 `.opencode/plugins/thinktank-runtime/model-profile.mjs`，在 `policy.json` 增加 `model_profiles`（含 `dsv4.1-flash-1017-nx14` 专属配置），并在 `runtime.mjs` / `retry.mjs` 接入按 `(provider, model)` 生效的 `generation_override`（50KB HTML 放行而默认模型仍守 32 KiB）与 `DETERMINISTIC_BUFFERED_TIMEOUT`（仅对接近 60s 阈值的未代理 504 停止无效重试，快速 504 仍走指数退避）。
- **离线与本机真实 OpenCode 2.6.4 验证（PASS）**：
  - `tests/test_tool_stream_proxy.py`：10/10 PASS（含 50KB HTML 随机分片 Fuzz、伪 `<tool_call>` 抗碰撞、多字段 `edit`、并行调用、断流保护、`reasoning_content` 隔离、非目标模型透传与探针自检）。
  - `tests/test-model-profile.mjs`：PASS（优先级匹配、原型键安全、50KB 放行与默认 32 KiB 隔离、60s 确定性 504 vs 3s 瞬时 504）。
  - `tests/test_opencode_proxy_e2e.py`（**本机真实 `/usr/share/opencode/opencode-cli` v2.6.4 + 合成 Mock 504 网关**）：**5/5 PASS**——① 无代理直连复现 504 不落盘；② 经代理 + Runtime V2 `enforce` 完整落盘 10KB+ Python 与 50KB+ HTML（通过语法检查且 `events.jsonl` 记录 `loaded` / `proxyActive: true` / `session.execution.succeeded`）；③ 多行 `edit` 原地更新；④ 首轮中途断流零半成品落盘 + OpenCode 自动重试次轮恢复写盘；⑤ 普通模型（`gpt-4o-normal`）字节级透传落盘。
  - `python3 -B tools/run_all_tests.py --with-graphviz --with-opencode-e2e`：**32/32** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 全量通过，`git diff --check` 无告警。
- **仍为 `NOT_TESTED`**：内网真实 `dsv4.1-flash-1017-nx14` 模型对随机哨兵文本协议的真实遵循率/耗时，以及内网 OpenCode 2.5.0 现场端到端验收（迁入内网后先跑 `probe_tool_stream.py` 再接代理验收，不得以本机 Mock 网关替代真模型验收）。

## 2026-12-19 Reference Dispatch 规则迁移（复用已有规格，不重复七字段）

- 基于 `14069a3` 应用 `thinktank-reference-dispatch` 补丁并核对对齐全仓其余引用（不修改 Runtime、Goal Loop、Agent 权限、预算或重试逻辑，维持 13 Agent / 37 Skill）：
  - `.opencode/agents/chief.md`（§5.2/§5.3）、`builder.md`、`verifier.md`、`AGENTS.md`、`templates/EXPERT_TASK.md`、`docs/EXPERT_HANDOFF.md`：明确已有批准规格、任务清单或验收合同时直接引用原文件及必要章节、仅补缺失信息，无需重复七字段、无需新建任务文件、无固定 Prompt 长度；`EXPERT_TASK.md` 降级为新任务可选完整性清单；续作复用原规格引用与执行参数，派发失败不得自行接管。
  - 同步对齐 `README.md`、`.opencode/skills/context-management/SKILL.md` 及 `tests/skill_eval/dispatch.md`（`complete_prompt` 改按有效任务语义而非七字段数量验收），并更新 `tests/test_dispatch_prompt.py`。
- **离线验证（PASS）**：`python3 -B tests/test_dispatch_prompt.py` 5/5 PASS，`python3 -B tools/run_all_tests.py --with-graphviz` **29/29** 套件 PASS（0 FAIL），`sha256sum -c SHA256SUMS.txt` 348/348 通过，`git diff --check` 无告警。
- **仍为 `NOT_TESTED`**：真实 OpenCode 2.5.0 原生 `subagent` 直接引用规格派发对照（成功率/耗时/输入输出/60s 超时归因）及第二阶段确定性宿主派发适配器。

## 2026-12-19 轻量模式忽略遗留账本说明与内网 OpenCode 2.5.0 现场观测记录

- 基于 `e760364` 补充轻量模式防自锁口径并记录内网真实 OpenCode 2.5.0 观测事实（不改 Runtime 代码、不改 Agent 权限与 Goal 控制器，维持 13 Agent / 37 Skill）：
  - **规则澄清**：在 `.opencode/agents/chief.md`（§2）与 `AGENTS.md`（运行时能力）明确约定——默认轻量模式（`strictOrchestration: false`）下，磁盘遗留的历史 `.thinktank/runtime-v2/dispatch-state.json`、`task-guard.json` 已失效，不得视为在途锁或据此自停 `subagent` 派发；核对活跃写入者仅依据当前会话子回执、活跃进程与 `git status`。
  - **内网 OpenCode 2.5.0 真实运行观测（轻量 `enforce`）**：
    - `.thinktank/runtime-v2/events.jsonl` 持续写入 **3,784 行，0 损坏行，无断流/解析失败**（`loaded 16 / retry 143 / failure 92 / context 937 / dispatch_state 36 / task_generation 519`）。
    - **已实证 `attempt_base: 2`**：真实 2.5.0 `retry` hook 首次重试输出 `attempt=2, actualAttempts=1, action=BACKOFF`，与 `policy.json` 默认 `attempt_base: 2` 一致；14:04–14:22Z 共 4 次瞬时网络/HTTP 抖动（14 条 `TRANSIENT_NETWORK`/`TRANSIENT_HTTP`）经退避重试后全部自愈，0 次误触发 Session Recovery，0 次插件误拦。
    - `session.step.ended` 观测上下文用量峰值 `141k`（稳态 `106k–114k`，`usageMode: "unverified"`，未触及 600k 容量上限）。
  - **离线验证（PASS）**：`python3 -B tools/run_all_tests.py --with-graphviz` **29/29** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 348/348 通过，`git diff --check` 无告警。
  - **仍为 `NOT_TESTED`**：`session.step.ended` 的 `tokens.input` 缓存口径（`inclusive` vs `exclusive`）、严格编排（`THINKTANK_STRICT_ORCHESTRATION=1`）全链路及派发评测实模型成本对照。

## 2026-12-19 多 Agent 派发契约与轻量/严格模式口径对齐

- 基于 `36544a6` 合入多 Agent 派发与提示词精简补丁（未修改 Runtime 代码、Agent 权限与 Goal 控制器，维持 13 Agent / 37 Skill）：
  - `chief.md`（精简至 16,183 B）、`builder.md`、`context-management/SKILL.md`、`AGENTS.md`、`templates/DISPATCH.md` 统一对齐轻量护栏核与 `THINKTANK_STRICT_ORCHESTRATION=1` 严格编排两套运行口径，消除旧提示词与默认轻量模式冲突。
  - `templates/EXPERT_TASK.md` 与 `docs/EXPERT_HANDOFF.md` 明确七字段首轮纯正文派发契约（`task_id` / `objective` / `question` / `context` / `constraints` / `deliverable` / `done_when`）及两份可直接派发样例。
  - 新增 `tests/skill_eval/dispatch.json`、`tests/skill_eval/dispatch.md`、`tests/test_dispatch_prompt.py` 并接入 `tools/run_all_tests.py`，覆盖 `DIRECT` / `LEAD` / `INDEPENDENT` / `CONFLICT` / `UNKNOWN` / `BUILD` 六类派发评测案例与离线回归。
- **离线验证（PASS）**：`python3 -B tools/run_all_tests.py --with-graphviz` **29/29** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 348/348 通过，`git diff --check` 无告警；真实模型派发行为与成本对照仍需按 `tests/skill_eval/dispatch.md` 在内网宿主中采样（`NOT_TESTED`）。

## 2026-12-19 轻量护栏核算法形式化审计与 P0/P1 反例修复

- 基于 `0be6166` 由 `math-algorithm` 对 4 项轻量核心（`retry.mjs` / `generation.mjs` / Output Guard / `context.mjs` + `runtime.mjs` / `dispatch.mjs` 脱敏）做形式化不变量检查与最小反例构造，并一次性修复全部 P0/P1 缺陷（不新增任何锁或状态机）：
  - `retry.mjs`：支持数字字符串状态码；补齐 Anthropic `529 Overloaded` 与 Cloudflare `520–524`；将 `429` 提前至上下文文本正则之前（修复 TPM `token limit` 429 误杀）；策略/认证词边界收紧且明确 5xx 不被文本误杀；`hostDelay` 上界收敛至 300s；`503` 同样遵循 `Retry-After`；`Retry-After: 0` 回退指数退避；抖动结果严格 `<= max_delay_ms`。
  - `runtime.mjs`：`session.step.failed` 与执行终态同步清零 `requestAttempts`、无 `sessionID` 不进全局桶（防后续轮次 0 重试即死）；`seen` 改为 50,000 条有界滑动窗口并移除未消费的 `session.usage.updated`；`session.deleted` 清理 `completedSessions`/`failedSessions`；`preview()` 长 `ref` 优雅降级不炸 `execute.after`；配额耗尽提前短路 `JSON.stringify`；混合图文输出裁剪超长文本同时保留非文本块；`targetsProtectedState` 逐级 `realpathSync` 拦截符号链接穿越。
  - `context.mjs` / `generation.mjs` / `dispatch.mjs`：`Object.hasOwn(p.profiles, agent)` 防原型属性名崩事件流、`policy()` 单调性校验、`exclusive` 模式支持 `input=0`+`cache.read`；`assess()` 安全捕获不可序列化参数；`sanitizeForEventLog` 补齐驼峰密钥/行内 `Bearer`/JWT/`github_pat_`/`AIza`/`ASIA` 脱敏与 `WeakSet` 防 DAG 爆炸。
- **离线验证（PASS）**：新增 `tests/test-core-invariants.mjs`（覆盖全部 P0/P1 反例 + 250 轮随机 UTF-8 Fuzz + `+8B` 紧上界验证），全量 `python3 -B tools/run_all_tests.py --with-graphviz` **28/28** 套件 PASS（0 FAIL），`SHA256SUMS.txt` 345/345 通过。
- **仍需内网实测确认（`UNKNOWN`）**：真实 OpenCode 2.5.0 `retry` hook 的 `attempt` 起始值（`1` 或 `2`）与 `session.step.ended` 的 `tokens.input` 缓存口径（`inclusive` 或 `exclusive`）。

## 2026-12-19 Runtime V2 轻量护栏核精简（Step 1：默认关闭跨会话持久锁）

- 基于 `d818f8a` 按批准的精简路线完成 Step 1 落地：
  - `runtime.mjs`：默认 `THINKTANK_RUNTIME_MODE=enforce` 仅启用 **4 项无状态/轻状态核心能力**（4 次瞬时退避重试、单次参数超预算 `SPLIT_REQUIRED` 不累计停写、超长纯文本输出截断预览+原文落盘、Context 观测与脱敏 `events.jsonl` 含 `dispatch_intent` 仅审计不阻断）；将 `ownership.mjs` 所有权拦截、`task-guard.json` 累计停写、`dispatch-state.json` 派发阻断与 `recovery-executor.mjs` 外部桥统一收口至显式实验开关 `THINKTANK_STRICT_ORCHESTRATION=1`（一行环境变量可随时回退）。即便磁盘遗留历史 `task-guard.json` 或悬空 `dispatch-state.json`，默认 `enforce` 亦不再读取阻断。
  - `.opencode/agents/chief.md` 与 `tools/validate_package.py`：在 Chief 的 OpenCode V2 原生 `permissions` 中补充常用只读 `shell` 命令（`ls *`、`find *`、`cat *`、`head *`、`tail *`、`wc *`、`grep *`、`pwd`、`git status *`、`git log *`、`git diff *`）的 `allow` 规则，交由宿主原生权限层统一放行。
- **离线验证（PASS）**：`python3 -B tools/run_all_tests.py --with-graphviz` **27/27** 套件全绿（0 FAIL）；强锁用例在 `strictOrchestration: true` 下保持全部通过；新增默认轻量 `enforce` 回归测试验证 Chief 带管道/参数的 `ls`/`find`/`wc`/`tail`、编辑 `docs/GOAL_M1.md` 与 `docs/M1_DISPATCH.md`、连续 3 次超限写入后第 4 次正常写入放行、以及无 `callID` 连续派发均零误拦；`SHA256SUMS.txt` 344/344 通过。

## 2026-12-19 Runtime V2 并发抢锁、派发终态回填与重试上限收敛（4 次）

- 基于 `ee8c120` 修复内网 OpenCode 2.5.0 现场实测暴露的两个高危运行时缺陷并调整重试上限：
  1. **修复 `terminal` 与 `reconcile` 并发抢锁导致的 `REQUESTED` 永久停滞**：移除 `session.execution.failed/interrupted` 上冗余并发调用 `enqueueRecovery('reconcile', {session})`，并在 `runtime.mjs` 中为同一会话建立严格串行队列（且排在一次性启动 `reconcile` 之后），彻底消除同任务 `RECOVERY_LOCKED` 丢弃 `terminalEvidenceId` 的问题，同时保留跨会话并行能力。
  2. **修复 `DISPATCH_IDENTITY_UNAVAILABLE` 与 `dispatch-state.json` 悬空 `DISPATCHED` 永久阻断派发**：无 `callID` 时支持多字段兜底与唯一 `disp_*` 自动生成；监听 `session.execution.started/succeeded/failed/interrupted/deleted`（含同步先完成于 `execute.after` 场景）自动回填 `RUNNING` / `COMPLETED` / `DISPATCH_FAILED`；`related` 查重仅阻断未终结状态（不再被历史 `COMPLETED` 阻断）；在 `admin.mjs` 新增 `dispatch-status` / `dispatch-reconcile` / `dispatch-close-stale` 可信运维对账命令。
  3. **瞬时网络重试上限调整为 4 次**：`policy.json` 与 `retry.mjs` 默认 `max_retries: 4`（最多 4 次额外重试、共 5 次请求），同步更新测试与文档。
- **离线验证（PASS）**：`python3 -B tools/run_all_tests.py --with-graphviz` 全部 **27/27** 套件通过（0 FAIL），新增无 `callID` 派发、异步/同步自动回填解锁 P2 Builder、`admin.mjs dispatch-close-stale` 与零 `RECOVERY_LOCKED` 回归断言；`SHA256SUMS.txt` 344/344 校验通过。

## OpenCode 2.6.4 联动

- 已核对 Linux amd64 桌面包与内置 CLI 都为 2.6.4。未放行前真实插件加载被版本门槛拒绝。临时运行中，V2 入口加载、附属会话创建、角色读回、真实执行开始/完成事件和 503 耗尽分支均有证据。
- **真实宿主 + 合成 Provider**：旧会话失败后，可信夹具桥驱动实际创建同角色替代会话，沿用同一 Task ID 和计划 2。一次关联恢复请求出现于实际转录，最终确认 SUCCEEDED。共观测 4 次 HTTP 调用，其中 1 次为关联恢复请求，宿主其余活动单列。
- **生产状态 BLOCKED**：合成检查点、usage、外部写入者断言只适用本地夹具。真实内网模型、真实成本、外部写入者和权限隔离待验收。2.6.4 enforce 需可信环境显式设 `THINKTANK_RUNTIME_HOST_VERSION=2.6.4`。

## Runtime V2 会话恢复与任务所有权

基线 `46a2471198b8b1e82e8fc80093da7d1b76a7b39b`。保持一个 V2 插件入口和 13 Agent / 37 Skill。

| 验收编号 | 已实现、已接通与可核对的测试范围 |
|---|---|
| 1–3 | enforce 的默认 setup 装配恢复执行器。未配置可信桥时记录 RECOVERY_UNAVAILABLE。配置桥后，离线集成测试走默认入口、终止事件、检查点、创建/原会话续作、提交及关联证据。 |
| 4–5 | 在同一任务账本中保留角色、计划、历史拒绝与预算，关联所有者历史。写入者未确认、回执丢失或证据不匹配时采用对账或阻塞。 |
| 6–10 | Runtime 与 Goal V2 记录明确所有者。工具层的 Chief 写入限制、受控协调路径、外部签名授权和旧会话写入拦截已离线验证。OS 隔离待实测。 |
| 11–15 | 有限重试、可信恢复与累计预算对账已接入。缺少可信证据或无进展时阻塞；Chief 负责复盘和重规划，可按需请 Decision Expert。 |
| 16–21 | 离线覆盖默认 setup、已提交与确认区分、原会话与同角色替代、丢回执不重发、Chief 各类写入、允许协调及独立 Builder。 |
| 22 | 官方 OpenCode 2.5.0 已核对发布 SHA-256、启动独立 loopback。显式加载项目 V2 插件，观察到版本与 session.created 事件。项目 Adapter 实际创建子会话并核对 parentID、选定角色、空闲。完整 Provider 重试和真实 Builder 恢复执行未测；目标环境需提供独立写入者探针、可信检查点及因果证据观察器。 |

**生产状态：BLOCKED。** 保持目标环境的安全默认。真实端到端验收和独立权限隔离通过之后才配置 `host_contract_verified` 和 `task_ownership_enforced`。公开 2.5.0 实测会话响应包含 data 包装，角色需单独设置并复核，active 返回会话映射。空闲会话信息无法单独证明某次执行成功。

## 2026-12-19 ThinkTank Runtime V2 瞬时网络故障容错与分层恢复

- 基于 `152c098` 在既有统一 Runtime V2 插件（`.opencode/plugins/thinktank-runtime/`）与 Goal Loop V2（`tools/goal_loop_v2/`）内落地瞬时网络故障容错；**不新增独立插件、不新增 Agent/Skill（维持 13 Agent / 37 Skill）、不恢复 Goal Loop V1**。
- **核心改动**：
  - `policy.json` / `retry.mjs`：瞬时网络故障候选策略调整为最多 6 次额外重试、初始 5s 指数退避（×2，上限 60s）+ ±20% 随机抖动、`429` 遵循 `Retry-After`（秒数与 HTTP-Date）；严格排除 401/403 认证错误、策略拒绝与上下文超限；支持 `attempt_base`（默认 `2`，兼容实测后切换 `1`）；通过 `model.request` 实际尝试计数防止 SDK/OpenCode/Runtime/Goal Loop 多层重试相乘。
  - `dispatch.mjs` / `runtime.mjs` / `recovery.mjs`：关键事件脱敏持久化至 `.thinktank/runtime-v2/events.jsonl`（0600 权限，脱敏认证密钥、省略完整业务源码与命令正文）；新增 7 态原子派发账本（`PLANNED` / `DISPATCHING` / `DISPATCHED` / `DISPATCH_UNKNOWN` / `DISPATCH_FAILED` / `RUNNING` / `COMPLETED`）与 Chief `ECONNRESET` 子会话核对（未创建→安全重派、已创建→接管且禁止重复 Builder、不确定→暂停核对）；Provider 重试耗尽转入 `Session Recovery`（检查点、新会话续跑、继承 Task ID 与拒绝历史）并接入四层恢复累计预算（恢复次数、总耗时、Token、无进展拦截）。
  - `tools/goal_loop_v2/controller.py` / `opencode_adapter.py`：新增 `budget.max_recoveries` 累计恢复预算与无进展拦停；`Adapter.dispatch()` 严禁自动重试 `POST /prompt`，断线时经 `reconcile_child_dispatch()` 核对真实子会话。
  - 保留正常交互、Task Guard `auto_session`、独立 Builder 隔离与可信只读诊断（零 `UNBOUND` 死锁回归）。
- **离线验证（PASS）**：`python3 -B tools/run_all_tests.py --with-graphviz` 全部 **23/23** 套件通过（0 FAIL），新增 `tests/test-resilience-v2.mjs` 完整覆盖首次 504 恢复、连续两次 ECONNRESET 恢复、429 Retry-After、非重试排除、防重试相乘、重试耗尽转 Session Recovery 与 Task ID 继承、委托前断线、委托后回执丢失接管、重复派发防护、脱敏日志落盘与累计预算耗尽；`tests/test_controller.py` 19/19、`tests/test_v2_adapter.py` 7/7、全部 `SHA256SUMS.txt` 校验通过、`git diff --check` 通过。
- **`NOT_TESTED / BLOCKED`（真实宿主环境受限）**：当前开发机未安装 OpenCode 2.5.0 二进制，因此**要求 1（真实 OpenCode 2.5.0 Retry Hook、`attempt` 编号口径、宿主/SDK 实际重试配置核对）与要求 11（真实宿主故障注入验证实际 HTTP 请求次数、退避时间、子 Session 数量与恢复结果）明确为 `NOT_TESTED / BLOCKED`**；不得以离线模拟 Hook 测试替代真实宿主验收。内网实测清单见 `docs/RUNTIME_V2_INTEGRATION.md`。

## Wave 2 · 项目理解与架构证据

承接 Wave 1 候选 `5989681aa64625a0289bfa87ef22ee5aff8572f0`。领域词汇、冷启动走读和源码索引分批实现。包内 13 Agent、37 Skill，SHA 清单 335 条。

| 验收 | 结果与实际范围 |
|---|---|
| W2-01-A/B/C | PASS（可复核示例与现有 Wiki 合成回归）。库术语和非 EDA 反例附定位路径。发布测试 1/1，验证待审候选与当前快照分离，旧快照逐字保留。 |
| W2-02-A/B/C | PASS（合成走读 2/2）。从入口找到批准规则、验证与任务记录，检测草稿冲突，只补未完部分并保持已验段哈希。 |
| W2-03-A/B/C | PASS（索引 7/7）。核对源码行段、静态引用、失效、边界与覆盖状态。仓库抽样解析 43 个 Python 文件，45 个已识别类型未解析。索引定位 `controller.py:169` 的 `verify_once` 声明及 `__main__.py:9` 的导入，与源文件一致。 |
| W2-02-D / W2-03-D | NOT_TESTED（真实会话、模型读取量和成本）。索引记录静态证据与覆盖范围。 |
| W2-GATE | 离线通过。分项回归依次 19/19、20/20、22/22（末项含 Graphviz）。Architecture Navigator 12/12，Wiki 19/19。真实浏览器、宿主、独立账户和业务验收仍未测。 |

## Wave 1 · 验证与安全

基线 `a6c3a2831fbace887a66b9a58c833002628ebd9d`，14/14 原离线套件通过。阶段保留唯一 Goal V2 入口与原 Runtime，13 Agent、37 Skill，清单 326 条。Controller 枚举为 18 项，Adapter 为 6 项。补齐了原 Wiki 回归缺失的虚构夹具并注册 19 项测试。

| 验收 | 结果与实际范围 |
|---|---|
| W1-01-A/B/C/D | PASS，`tests/test_skill_eval.py` 7/7。案例校验 6 条，合成同条件对照 1 对，识别触发与行为回归各 1 项；真实宿主样本为 0。 |
| W1-02-A/B/C/D | PASS，`tests/test_project_verification.py` 6/6。两种合成项目实际调用 V2 verify，覆盖业务失败后复验、超时、受保护材料变化和人工待审。 |
| W1-03-A/B/C | PASS（代码、合成回归与独立只读复核），同 UID 无法提供 OS 隔离，真实会话行为待核实。见 `.opencode/skills/security-review/examples/task-guard-review.md`。 |
| W1-01-E / W1-02-E / W1-03-D / HOST-01–06 | BLOCKED / NOT_TESTED。缺授权真实 OpenCode 2.5.0 宿主、Provider 轨迹、独立账户和真实业务验收数据。 |
| W1-GATE | 离线通过。逐项提交前 17/17、18/18、19/19（末项含 Graphviz）套件通过。架构浏览器检查 NOT_TESTED，需要 Playwright/Chromium。 |

## 2026-12-19 Goal Loop V2 全面迁移与 V1 退役

- 基于 `1cb7a00` 彻底退役 Goal Loop V1：删除 `tools/goal_loop.py`（含 `--legacy-v1-loop` 与 V1 NDJSON 解析）及 `tools/test_goal_loop.py`，在 `tools/validate_package.py` 增加防回归断言禁止 V1 文件复活；不新增 Agent、Skill 或独立插件。
- 收敛唯一 Goal 入口 `PYTHONPATH=tools python3 -B -m goal_loop_v2`：新增 `verify`（不调用模型与 Adapter 的单次独立外部验收）、`run`、`status`、`resume`（未加 `--confirm-reconciled` 拒绝盲目重派不确定写入）四大子命令；明确区分 `PASS` / `FAIL` / `REWORK` / `RETHINK` / `STALLED` / `REPLAN_REQUIRED` / `RECOVERING` / `USER_REVIEW` / `BUDGET_LIMIT` / `BLOCKED`；接入 Task Guard `REPLAN_REQUIRED` 检测且不阻断只读诊断、Chief 或其他独立 Builder。
- 完整迁移 V1 回归用例至 `tests/test_controller.py`（18/18 PASS：单次外部验收 fail→pass、超时/防篡改 `BLOCKED`、`RETHINK`、不完整回执拦截、`resume` 安全恢复、Task Guard `REPLAN_REQUIRED` 停止与审批后恢复、`status` 查询、最终预算独立核算等）。
- 同步清理 `chief.md`、`goal-contract/SKILL.md`、`AGENTS.md`、`README.md`、`docs/GOAL_LOOP_V2.md`、`docs/INSTALL_AND_TEST.md`、`docs/RUNTIME_AND_SECURITY.md`、`docs/PRD_v0.4.md`、`docs/MEMORY_ENGINEERING.md`、`engineering-writing/INTEGRATION.md`、`tools/run_all_tests.py` 与 `SHA256SUMS.txt`（294 → 292 条）。
- 离线验证通过：`python3 -B tools/run_all_tests.py`（14/14 套件全 PASS，0 FAIL，292/292 清单校验通过）与 `git diff --check`。
- **BLOCKED / NOT_TESTED（环境限制）**：当前机器未安装真实内网 OpenCode 2.5.0 二进制，因此**真实 OpenCode 2.5.0 V2 宿主验证（插件加载、父子 Session API、后台完成事件、Usage/Cache 字段含义、Compaction/Abort/Recovery 接口、Task Guard 自动绑定）以及至少一个真实工程 Goal Loop 任务尚未执行**，不得将模拟测试通过视为真实宿主验收通过。

## 2026-12-19 Task Guard UNBOUND 死锁修复与隔离加固

- 基于 `1ecbeb7` 升级 `.opencode/plugins/thinktank-runtime/`（`policy.json`、`task-guard.mjs`、`runtime.mjs`、`admin.mjs`）、`tools/goal_loop_v2/opencode_adapter.py`、相关 Agent/Skill 规则与 `docs/TASK_GUARD.md` / `docs/RUNTIME_V2_INTEGRATION.md`（不新增 Agent、Skill 或独立插件）。
- 核心修复：新增 `task_guard.unbound_policy`（默认 `auto_session`，保留显式 `reject` 严格模式）；区分 Goal ID / Task ID / Session ID / Plan Version（父子继承 Goal，独立 Builder/Verifier 独立 Task ID）；`REPLAN_REQUIRED` 仅暂停该任务写入而不阻断 Chief、独立 Verifier、其他 Builder 与只读诊断；拦截模型直接改写 `.thinktank/runtime-v2/` 状态文件；严格分离 6 类状态/错误码（`UNBOUND` / `SPLIT_REQUIRED` / `REVIEW_REQUIRED` / `REPLAN_REQUIRED` / `STATE_UNAVAILABLE` / `PROVIDER_TRANSPORT_ERROR`）与 Observe/Enforce 计数；加入锁退避重试、`fsync` 原子落盘与事件去重。
- 离线验证通过：`python3 -B tools/run_all_tests.py`（15/15 套件全 PASS，含新会话短命令、乱序 `session.created`、独立 Builder 隔离、跨 Session 恢复、严格模式预绑定、3 次跨工具拒绝、暂停后只读诊断、6 进程并发更新、插件重启、状态损坏与 Observe 隔离单测）与 `git diff --check`。
- **NOT_TESTED**：真实 OpenCode 2.5.0 V2 宿主验证（插件加载、真实事件字段、工具抛错拒绝语义、父子会话关系及同 UID 权限隔离），不得将离线模拟测试视为真实宿主验收通过。

## Wave 0 · 统一离线回归与运行底座

- 上游基线 `beb70308e46b1c6a5040c9cfaf432539f92ec229`。包内 13 个 Agent、35 个 Skill，SHA-256 清单从 290 条增至 294 条。Chief 从 34,748 字节减至 15,895 字节，保留原权限、路由行及委派契约。长文档、恢复和反馈方法移至相应 Skill，Library 走读保存到 `examples/`。
- 单一离线入口 `python3.11 -B tools/run_all_tests.py`（Python 3.11.10、Node 22.22.1）通过 15/15 套件，失败 0。Goal Loop 8/8、Python Runtime Guard 6/6、Controller 11/11、V2 Adapter 5/5。8 个 Node 套件全部通过。Runtime V2 覆盖配额耗尽、模拟只读写入故障、UTF-8 预览和显式透传。
- 结构校验与 Chief 兼容检查通过。另以本机 PyYAML 完整解析全部 Agent 和 Skill frontmatter。清单 294/294 通过，`git diff --check` 通过。
- **NOT_TESTED**：真实 OpenCode 2.5.0 二进制和宿主 SDK、hook、HTTP API，真实 Provider 轨迹、模型路由、计量与 compaction，跨进程权限和共享文件系统行为。GitHub Actions 工作流已配置，本次仅运行本地入口。

## 2026-12-18 Goal Loop V2 控制器候选合入

- 基于 `47146ae` 新增 Goal Loop V2 独立控制器候选（不覆盖旧 `tools/goal_loop.py`，不新增 Agent/Skill）：
  - `tools/goal_loop_v2/__init__.py`、`tools/goal_loop_v2/__main__.py`、`tools/goal_loop_v2/controller.py`（独占 `flock`、原子 `state.json`、`events.jsonl`、受保护输入 SHA-256 篡改检测、回归/停滞检测、预算与 Patch04 V2 边界检查、权威 Builder 完成证据核对）。
  - `tests/test_controller.py`（10 项单测）、`docs/GOAL_LOOP_V2.md`、`templates/GOAL_LOOP_V2_CONTRACT.example.json`。
- 同步更新 `SHA256SUMS.txt`（269 → 275 条）。
- 全量测试全部通过：`python3 -B -m unittest discover -s tests -p test_controller.py -v`（10/10）、`python3 -B tests/test_runtime_guard.py`（6/6）、6 项 Node 插件/控制器测试（`test-runtime-guard` / `test-generation-guard` / `test-context-controller` / `test-failure-breaker` / `test-retry-policy` / `test-recovery`）、`python3 -B tools/validate_package.py`（13 agents / 35 skills）、`python3 -B tools/test_goal_loop.py`（8/8）、`sha256sum -c SHA256SUMS.txt`（275/275）与 `git diff --check`。
- 边界声明：Goal Loop V2 本地仅以模拟 adapter 验证状态机与安全不变量；生产循环依赖经独立验证的受信任宿主 `adapter.py`，内网 OpenCode 2.5.0 真实子孙会话追踪、usage/cache 汇总、原生 compaction 与共享文件系统 `flock` 均为 `NOT_TESTED`。

## 2026-12-18 Patch 04 v2、Patch 06 与 Patch 07 候选模块合入

- 基于 `008d97c` 更新/新增三组独立运行时候选模块（不自动修改既有 Agent、Skill、权限与数据库）：
  - **Patch 04 v2（替换旧 Patch 04）**：替换 `tools/context-controller.mjs`、`tests/test-context-controller.mjs` 与 `docs/RUNTIME_PATCH04.md`，新增 `docs/RUNTIME_PATCH04_MIGRATION.md`；改为纯建议模式（永不调用 `abort`/`compact`/`create`，旧 `enforce` 自动降级为 `observe`，支持按角色软预算与 `usageMode` 校验）。
  - **Patch 06**：新增 `tools/retry-policy.mjs`（V2 `session.hook('retry')` 适配器候选，限制最多 1 次宿主提议重试、veto `attempt>=3` 与非瞬时错误、429 ≥ 10s / 5xx & transport ≥ 2s 退避）、`tests/test-retry-policy.mjs`、`docs/RUNTIME_PATCH06.md`。
  - **Patch 07**：新增 `tools/recovery.mjs`（带锁与证据 SHA-256 校验的会话检查点/恢复引擎，要求操作者确认与旧写者静默）、`tests/test-recovery.mjs`、`docs/RUNTIME_PATCH07.md`。
- 同步更新 `SHA256SUMS.txt`（262 → 269 条）。
- 全量测试全部通过：`node tests/test-context-controller.mjs`、`node tests/test-failure-breaker.mjs`、`node tests/test-retry-policy.mjs`、`node tests/test-recovery.mjs`、`node tests/test-generation-guard.mjs`、`node tests/test-runtime-guard.mjs`（Node v22.22.1）、`python3 -B tests/test_runtime_guard.py`（6/6）、`python3 -B tools/validate_package.py`（13 agents / 35 skills）、`python3 -B tools/test_goal_loop.py`（8/8）、`sha256sum -c SHA256SUMS.txt`（269/269）与 `git diff --check`。
- 边界声明：以上模块均为独立候选，未挂载到 OpenCode 插件入口，亦未自动改写 Phase 1/2 文档或 `tools/runtime_guard.py` 中的旧 32K/48K/64K 阈值（待按 `docs/RUNTIME_PATCH04_MIGRATION.md` 人工审查后统一迁移）；内网 OpenCode 2.5.0 真实事件/V2 hook/SDK 适配均为 `NOT_TESTED`。

## 2026-12-18 Patch 04 & Patch 05 — Context Controller 与 Failure Breaker 候选插件

- 基于 `195db68` 新增两个独立 opt-in legacy event 候选插件（不修改既有 Agent、Skill、权限与数据库）：
  - **Patch 04**：`tools/context-controller.mjs`（观测 `message.updated` 的 `tokens.input`，32K WARN / 48K CHECKPOINT / 64K PAUSE，支持 `observe`/`enforce` 与单次 `session.abort` 请求）、`tests/test-context-controller.mjs`、`docs/RUNTIME_PATCH04.md`。
  - **Patch 05**：`tools/failure-breaker.mjs`（按会话统计连续传输故障 `ECONNRESET` 等，1 次 CHECK_STATE / 2 次 CHANGE_STRATEGY / 3 次 STOP，支持 `observe`/`enforce` 与成功复位）、`tests/test-failure-breaker.mjs`、`docs/RUNTIME_PATCH05.md`。
- 同步更新 `SHA256SUMS.txt`（256 → 262 条）。
- `node tests/test-context-controller.mjs`、`node tests/test-failure-breaker.mjs`、`node tests/test-generation-guard.mjs`、`node tests/test-runtime-guard.mjs`（Node v22.22.1）、`python3 -B tests/test_runtime_guard.py`（6/6）、`python3 -B tools/validate_package.py`（13 agents / 35 skills）、`python3 -B tools/test_goal_loop.py`（8/8）、`sha256sum -c SHA256SUMS.txt`（262/262）与 `git diff --check` 全部通过。
- 边界声明：两份插件均为未挂载候选（本地测试仅覆盖合成事件），内网 OpenCode 2.5.0 真实事件结构、`client.session.abort` 签名以及双 abort 插件交互尚未实测（`NOT_TESTED`）；不得在未完成交互验证前同时启用两者的 `enforce` 模式。

## 2026-12-18 Patch 03 — Generation guard 候选插件

- 基于 `446c262` 新增独立候选插件 `tools/generation-guard.mjs`（`tool.execute.before` 参数 UTF-8 字节预算守卫，支持 `observe` / `enforce`，不覆盖 Phase 2、不修改既有角色或权限）、`tests/test-generation-guard.mjs` 与 `docs/RUNTIME_PATCH03.md`，同步更新 `SHA256SUMS.txt`（253 → 256 条）。
- `node tests/test-generation-guard.mjs`（Node v22.22.1）通过（`PASS: assessment, disabled, observe, enforce`）；`node tests/test-runtime-guard.mjs`、`python3 -B tests/test_runtime_guard.py`（6/6）、`python3 -B tools/validate_package.py`（13 agents / 35 skills）、`python3 -B tools/test_goal_loop.py`（8/8）、`sha256sum -c SHA256SUMS.txt`（256/256）与 `git diff --check` 全部通过。
- 边界声明：该候选插件默认未挂载至 `.opencode/plugins/`；内网 OpenCode 2.5.0 对 legacy `tool.execute.before`、`input.tool`、`output.args` 及抛错拦截语义的兼容性尚未实测（`NOT_TESTED`），须按 `docs/RUNTIME_PATCH03.md` 在隔离项目先以 `THINKTANK_GENERATION_MODE=observe` 验证。

## 2026-12-18 运行整改补丁（Phase 2 — opt-in tool guard）

- 基于 `c2ae99b` 应用 `thinktank-phase2`：升级 `tools/runtime_guard.py`（支持 `--json` 独立输出 `context_action` / `retry_action`、`--timeout` 进程组超时与精确 UTF-8 序列化字节截断）与 `tests/test_runtime_guard.py`，新增 `tools/runtime-guard.mjs`（opt-in `observe`/`enforce` legacy `tool.execute.after` 插件候选）、`tests/test-runtime-guard.mjs`、`docs/RUNTIME_PHASE2.md`，同步更新 `AGENTS.md` 与 `SHA256SUMS.txt`（250 → 253 条）。
- `python3 -B tests/test_runtime_guard.py` 通过（6/6）；`node tests/test-runtime-guard.mjs`（Node v22.22.1）通过（`PASS: disabled, observe, enforce, evidence preservation`）。
- `python3 -B tools/validate_package.py`（13 agents / 35 skills）、`python3 -B tools/test_goal_loop.py`（离线模拟）、`sha256sum -c SHA256SUMS.txt`（253/253）与 `git diff --check` 全部通过。
- 边界声明：插件候选默认未安装，需按 `docs/RUNTIME_PHASE2.md` 在隔离项目先以 `THINKTANK_GUARD_MODE=observe` 实测；内网 OpenCode 2.5.0 真实插件 hook 兼容性、自动 token/重试拦截与 A/B 成本验收尚未实测（`NOT_TESTED`）。

## 2026-12-18 运行整改补丁（第一阶段）

- 基于 `7c7aee5` 应用 `thinktank-runtime-patch`：更新 `AGENTS.md`、3 个 Agent（`chief`、`builder`、`verifier`）、6 个 Skill（`context-management`、`harness-engineering`、`engineering-delivery`、`decision-analysis`、`project-memory-management`、`memory-consolidation`），新增 `docs/RUNTIME_ENGINEERING.md`、`tools/runtime_guard.py` 与 `tests/test_runtime_guard.py`。
- `python3 tests/test_runtime_guard.py` 通过（4/4：阈值判定、连续失败停止、41,046 B 超长单行 4096 B 截断预览、`run` 独占写日志与退出码保留）。
- `python3 tools/validate_package.py`（13 agents / 35 skills）与 `python3 tools/test_goal_loop.py`（离线模拟）全部通过；`git diff --check` 无告警；`SHA256SUMS.txt` 已更新并通过校验（250 条）。
- 边界声明：`tools/runtime_guard.py` 为显式调用工具，未自动挂载 OpenCode hook；真实 OpenCode 2.5.0 会话下的预算控制、路由遵循及 A/B 成本验收尚未实测（`NOT_TESTED`）。

## 2026-12-18 项目记忆与工程写作集成

- 集成 `project-memory-management`、`memory-consolidation`（含 `docs/MEMORY_ENGINEERING.md` 与 `tests/memory-cases.json`）及 `engineering-writing`（含 `references/`、`examples/`、`evals/`）。
- 项目级结构检查 `tools/validate_package.py` 通过，包含 13 个 Agent、35 个 Skill（含前置信息、相对引用与 `SKILL_MATRIX.md` 映射）。
- `tools/test_goal_loop.py` 离线模拟回归通过。
- 真实模型行为评估（`tests/memory-cases.json` 与 `.opencode/skills/engineering-writing/evals/cases.json`）及目标 OpenCode 环境自动选路尚未实测（`NOT_TESTED`）。

## 2026-12-14 架构导航集成

- 项目级结构检查通过，包含 13 个 Agent、32 个 Skill。
- 使用 Graphviz 14.1.2 和静态 12.2.1 分别运行架构导航的 12 项测试。模型校验、可重复渲染和增量修改测试均通过。
- 内网真实模型的自动路由与目标 Linux 主机仍需实测。

## 2026-12-14 当前能力基线

| 检查 | 结果 | 范围 |
|---|---|---|
| 包结构与路由清单 | PASS | 13 个 Agent、31 个 Skill，包含前置信息、文件引用与映射。已用 PyYAML 和标准库两种模式检查 |
| Goal Loop 与验收用例 | PASS（模拟） | `tools/test_goal_loop.py` 和 `tools/test_oracle_demo.py` |
| 新增八个 Skill 的加载 | PASS（本地模拟） | 在 OpenCode 2.5.0 用脚本化模型调用 `skill`，八次均返回正文 |
| 真实内网模型的自动选路、交付质量及效果对照 | NOT_TESTED | 需要用目标模型和代表性任务，以同一验收条件比较 |

以下章节记录各自日期的历史验收。

**核验环境：** 本次容器内离线测试。尚未进入用户内网 OpenCode/HPC。

## 完成的检查

| 检查 | 结果 | 说明 |
|---|---|---|
| 上一版 ZIP `unzip -t` | PASS | 原压缩包存在且 CRC 正常，不代表客户端一定可下载 |
| v0.4 Agent 数量/角色前置信息 | PASS | 11 个：Chief + 八位领域专家 + Builder/Verifier |
| v0.4 Skill 数量/命名/必要章节 | PASS | 12 个；方法/反例/输出契约基本检查 |
| 架构图 | PASS | 三张 PNG 可打开、提供 Graphviz DOT 源 |
| PRD Word | PASS | 由 Markdown 生成并渲染成 6 页 PNG，已目视检查版面 |
| Loop fail→pass | PASS（模拟） | 假 OpenCode 执行器成功生成预期文件 |
| Loop LIMIT | PASS（模拟） | 达到最大轮次退出，不宣称成功 |
| Loop Goal 篡改检测 | PASS（模拟） | 受保护输入哈希变化会阻塞运行 |
| Loop 断点恢复 | PASS（模拟） | 从 BUILD_DONE 第 2 轮恢复验收 |
| 实际 `opencode run` 内网模型调用 | NOT_TESTED | 需要内网版本和实际凭证环境 |
| Agent 权限强制隔离 | NOT_TESTED | 需要 V1/V2 配置及 OS/容器权限验证 |
| tmux 多窗自动分配 | NOT_TESTED | 需要匹配插件并确认后台任务行为 |
| 真实 Library/HPC 案例 | NOT_TESTED | 需要真实项目数据与用户验收真值 |

**重要限制：** 静态结构检查及模拟用例不能证明 LLM 在真实工程中有专业判断能力；该能力须依据 `docs/ACCEPTANCE_PLAN.md` 的真实案例检验。

**文档一致性：** PRD、Agent、Skills、映射和安装说明在本版均采用相同名称，项目特定脚本不混入通用 Skill。

## 2026-11-06 设计补充与静态复核

| 检查 | 结果 | 边界 |
|---|---|---|
| 完整目录结构检查 | PASS | `tools/validate_package.py` 已覆盖 11 个 Agent、12 个 Skill、YAML、相对引用和矩阵映射；不代表模型实际加载 |
| 子 Agent 委派权限意图 | PASS（静态） | 子 Agent 均声明 `task: deny`，Chief 声明 `task: allow`；内网版本生效情况待测 |
| Goal / Verifier 状态术语 | PASS（文档对齐） | 单项 AC 统一为 PASS、FAIL、BLOCKED、NOT_TESTED、INCONCLUSIVE；仍需真实案例验证使用 |
| PRD Word 排版 | PASS | 更新后的六页 DOCX 已渲染并目视检查；不代表内网运行能力 |
| 新增专业场景 AC-12 至 AC-14 | NOT_TESTED | 需实际 Agent/Skill 调用及独立评价 |

本节是后续补充，不改变上表所记录的此前离线模拟结果。未执行内网 OpenCode、真实业务数据或 OS 权限隔离验证。

## 2026-12-12 OpenCode 2.5.0 二级委派与故障恢复

使用官方 OpenCode 2.5.0 Linux 二进制、隔离临时工作区和本地脚本化 OpenAI 兼容模拟模型。运行实际 Chief、系统架构师和数据专家的子会话。向一条独立子会话故意延迟模型响应头，直至 OpenCode 发出明确的超时错误。依据工具事件和后台结果核对子会话状态。

| 检查 | 结果 | 观察 |
|---|---|---|
| 二级委派及独立工作继续 | PASS | Chief → 系统架构师 → 数据专家完成。两轮独立分支分别在注入后约 0.53 秒和 0.61 秒完成，早于超时分支恢复。 |
| 原子会话续跑 | PASS | Chief 收到超时错误，在同一父会话按原子会话 ID 再派发，收到完成结果并汇总。 |
| 替代会话重派 | PASS | 另一次超时后，Chief 为同一逻辑任务发起新子会话，事件显示新 ID，最后汇总两个分支。 |
| 白名单外二级委派 | PASS | 系统架构师尝试委派 Builder，OpenCode 拒绝且 Builder 未运行。 |

以上结果验证了 OpenCode 2.5.0 的会话与权限机制。调度动作由模拟模型按预设场景触发。内网模型自主执行恢复规则、真实网关挤兑和大文件写入故障仍待验证。

## Patch 03 V2

Standalone Node tests passed in patch build environment. Repository regression and real OpenCode hook validation pending.

## Runtime V2 integration candidate

Local synthetic hook tests and controller regression passed. Real OpenCode 2.5.0, full repository regression, HTTP adapter schema and recovery remain NOT_TESTED.

## Task guard candidate
Standalone synthetic tests PASS; actual V2 session identity, operator isolation, Goal Loop integration NOT_TESTED.

## Reference dispatch migration

Source rules and static tests updated; real host dispatch, timeout and deterministic adapter NOT_TESTED.
