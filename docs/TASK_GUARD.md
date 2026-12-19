# Runtime V2 Task Guard（任务级生成预算与绑定契约）

> **默认状态说明（Step 1 精简落地）**：默认 `THINKTANK_RUNTIME_MODE=enforce` 下，插件仅执行无状态单次参数预算检查（超限单次返回 `SPLIT_REQUIRED`，不累计锁死会话、不启用 `ownership.mjs` 跨会话所有权拦截）。本文档描述的跨会话持久化账本（`task-guard.json` / `ownership.mjs`）现仅在显式设置 **`THINKTANK_STRICT_ORCHESTRATION=1`** 时启用。

本模块内嵌于统一 V2 入口 `.opencode/plugins/thinktank-runtime/`（非独立插件，不新增 Agent/Skill），策略真值位于 `.opencode/plugins/thinktank-runtime/policy.json`。

## 一、任务绑定与四元身份模型

系统严格区分四个标识：**Goal ID**、**Task ID**、**Session ID**、**Plan Version**：

- **`task_guard.unbound_policy`**（位于 `policy.json`，也可用环境变量 `THINKTANK_TASK_UNBOUND_POLICY` 覆盖）：
  - **`auto_session`（默认）**：适合日常交互与多子 Agent。
    - 订阅 V2 `session.created` 事件提前登记；若工具执行早于 `session.created` 到达（事件延迟、插件重启或历史会话），在 `tool.execute.before` 自动兜底登记 `auto_<sessionID>`，**未预绑定本身不构成拒绝理由**。
    - 后续到达的 `session.created` 仅补全 `parent_session_id`、`agent` 与从父会话继承的 `goal_id`，不重置已有计数。
    - 父子会话继承 **Goal 关联**，但独立 Builder / Verifier **必须拥有独立 Task ID**，互不连带暂停。
    - 只有同一逻辑任务的恢复或续跑（由可信操作者或受控 Adapter 显式 `admin.mjs bind <new_session> <existing_task>`）才继承原 `task_id`、`plan` 与拒绝计数。
  - **`reject`（严格模式，按需显式启用）**：仅用于明确纳管的严格任务（如 Goal Loop V2 严格运行，配合 `THINKTANK_HOST_CONFIG` 中 `"task_guard_strict": true`）。必须在派发前通过 `admin.mjs bind` 或 `opencode_adapter.py` 完成可信绑定；未绑定会话在 `enforce` 下返回明确错误 `UNBOUND`。

## 二、参数预算、拒绝升级与恢复

- 保留现有 `policy.json` 参数预算（`write`/`edit` 8/16/32 KiB、`apply_patch` 16/32/64 KiB、`shell`/`bash` 4/8/16 KiB），**不增加累计写盘硬配额**。
- 跨工具统计同一 `task_id` 的策略拒绝：
  1. 第 1 次超限 → **`SPLIT_REQUIRED`**（阻断该次超限调用，要求按逻辑单元拆分）；
  2. 第 2 次超限 → **`REVIEW_REQUIRED`**（阻断并提示复核策略）；
  3. 第 3 次超限 → **`REPLAN_REQUIRED`**（暂停该任务的写入操作并要求 Chief 重新规划）。
- **不连带、不阻断诊断**：
  - `REPLAN_REQUIRED` 仅作用于该 `task_id` 的写入/非只读操作，**不阻断 Chief 协调、独立 Verifier、其他独立 Builder，以及该任务上的可信只读诊断命令**（如 `read`/`grep`/`glob` 及受控只读 `ls`/`git status`/`git diff`/`find` 无 `-exec`/`-delete` 等）。
- **不可清零与可信恢复**：
  - 无关成功调用、切换工具、重启插件或同一任务更换 Session 均不清除 `rejections`。
  - Runtime 在 `enforce` 下拦截模型直接 `write`/`edit`/`apply_patch` 改写 `.thinktank/runtime-v2/` 状态目录（`PROTECTED_STATE_WRITE`）。
  - 恢复必须由可信操作者执行 `admin.mjs approve` 递增 `plan` 并提供审批证据：`progress` 仅登记验证证据，不解锁。

## 三、错误分类、并发原子持久化与 Observe 隔离

- 严格区分 6 类状态/错误，**禁止混用文案或重试计数**：
  - `UNBOUND`（仅 `reject` 模式未预绑定）
  - `SPLIT_REQUIRED`（第 1 次超限）
  - `REVIEW_REQUIRED`（第 2 次超限）
  - `REPLAN_REQUIRED`（第 3 次起暂停该任务写入）
  - `STATE_UNAVAILABLE`（账本损坏、符号链接/权限异常或锁超时；`enforce` 拒绝且不静默重置，`observe` 仅告警不阻断）
  - `PROVIDER_TRANSPORT_ERROR`（`session.step.failed` 的传输错误，独立统计，不计入 Task Guard 拒绝）
- **并发与持久化**：目录锁带重试退避（超时报 `STATE_UNAVAILABLE`）、临时文件 `wx` + `0600` + `fsync` + `rename` 原子落盘，并维护有界 `seen_events` 实现事件去重。
- **Observe 隔离**：`THINKTANK_TASK_GUARD_MODE=observe` 仅记录 `observe_attempts` / `observe_rejections` 与预期动作，**永不阻断工具、永不修改 `enforce` 的 `rejections`**。

## 四、操作者 CLI（`admin.mjs`）与部署回退

```csh
# 日常启用（默认 auto_session，先 observe 核对真实事件后再 enforce）
setenv THINKTANK_RUNTIME_MODE observe
setenv THINKTANK_TASK_GUARD_MODE observe
# 核对真实 V2 sessionID 与事件后，再切 enforce：
setenv THINKTANK_RUNTIME_MODE enforce
setenv THINKTANK_TASK_GUARD_MODE enforce

# 严格模式（仅受控任务，须先 bind 再派发）
setenv THINKTANK_TASK_UNBOUND_POLICY reject
node .opencode/plugins/thinktank-runtime/admin.mjs /abs/workspace bind SESSION TASK --goal GOAL_ID --agent builder
node .opencode/plugins/thinktank-runtime/admin.mjs /abs/workspace approve TASK 2 "Chief approved split plan v2"
node .opencode/plugins/thinktank-runtime/admin.mjs /abs/workspace progress TASK "unit tests passed"
node .opencode/plugins/thinktank-runtime/admin.mjs /abs/workspace status [TASK]

# 回退
unsetenv THINKTANK_TASK_GUARD_MODE
unsetenv THINKTANK_TASK_UNBOUND_POLICY
```

## 五、验收边界（真实宿主未实测）

- 离线测试：`node tests/test-task-guard.mjs`、`node tests/test-runtime-v2.mjs`、`python3 -B -m unittest discover -s tests -p test_v2_adapter.py -v` 与 `python3 -B tools/run_all_tests.py` 覆盖模拟事件、并发与损坏恢复。
- **仍为 `NOT_TESTED`**：真实内网 OpenCode 2.5.0 V2 宿主中的插件加载、真实 `session.created` / `execute.before` 字段结构、`sessionID` / `parentID` 投递时序、工具抛错阻断语义、同 UID 权限隔离（生产需独立权限服务或账户隔离）以及共享 HPC 文件系统锁语义。不得将离线模拟通过视为真实宿主验收通过。

## 委托所有权与接管

Runtime 在委托前登记 `task_id`、`owner_role`、`owner_session`、`plan_version`，与派发 ID 和 Goal 关联。可信 Goal Adapter 可用 `admin.mjs ROOT declare-owner TASK PARENT ROLE PLAN DISPATCH GOAL BUDGET_JSON` 预登记；宿主回执验证后绑定具体 Session。失败或超时不转移所有权。Chief 可按授权维护根目录 `GOAL.md`、`PLAN.md`、`DISPATCH.md`、`DECISIONS.md`，使用内置读工具和有限诊断命令。委托期间的普通源码写入、任意 Shell、未识别可写工具及未经确认的重复派发会被拒绝。对真实宿主的所有可写能力仍须做权限覆盖核验。

Chief 接管只能由可信操作者运行 `admin.mjs ROOT transfer-owner /protected/receipt.json`。可信环境配置外置审批公钥 `THINKTANK_OWNERSHIP_APPROVER_KEY` 与固定公钥 SHA-256 `THINKTANK_OWNERSHIP_APPROVER_SHA256`。审批回执是带签名的外置 JSON，其中 payload 为原始 UTF-8 JSON 字符串，包含版本、规范工作区、审批 ID、任务、原会话/角色/计划、新 Chief 会话/角色/计划、旧写入者停止确认、过期时间和限定写路径。恢复和接管均沿用任务历史；计划变化不得暗中清空拒绝记录。无可信回执时交 Chief 协调或报告 BLOCKED。独立 UID、信任锚和账本的实际隔离由部署环境实施。
