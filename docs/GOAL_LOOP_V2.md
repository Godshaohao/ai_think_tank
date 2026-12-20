# Goal Loop V2 — 唯一 Goal 控制器与运行规范

Goal Loop V1（原 `tools/goal_loop.py`、`--legacy-v1-loop`、`tools/test_goal_loop.py`）已**彻底退役并删除**，不再保留双轨架构或任何 V1 回退分支。所有单次独立验收与多轮 Goal 编排统一收敛至 `python3 -m goal_loop_v2`（Python 3.11+ Linux，禁用 `-O`）。

## 一、Goal CLI 入口

```bash
# 1. 单次独立外部验收（不调用模型，不依赖 OpenCode Adapter）
PYTHONPATH=tools python3 -B -m goal_loop_v2 verify \
  --workspace /absolute/project \
  --contract /absolute/protected/contract.json [--json]

# 2. 启动 V2 自动 Goal 循环（需显式批准的受信任本地 Adapter）
PYTHONPATH=tools python3 -B -m goal_loop_v2 run \
  --workspace /absolute/project \
  --contract /absolute/protected/contract.json \
  --adapter tools/goal_loop_v2/opencode_adapter.py [--json]

# 3. 只读状态查询（目标、验收、预算、指纹与 Task Guard 摘要）
PYTHONPATH=tools python3 -B -m goal_loop_v2 status \
  --workspace /absolute/project [--contract /absolute/protected/contract.json] [--json]

# 4. 中断后受控恢复（未加 --confirm-reconciled 绝不重派不确定写入）
PYTHONPATH=tools python3 -B -m goal_loop_v2 resume \
  --workspace /absolute/project \
  --contract /absolute/protected/contract.json \
  --adapter tools/goal_loop_v2/opencode_adapter.py \
  --confirm-reconciled --note "已核对磁盘与旧写入者停止" [--json]
```

> tcsh 使用 `env PYTHONPATH=tools python3 -B -m goal_loop_v2 ...`。退出码约定：`0` = `PASS`、`1` = `FAIL`、`2` = `BLOCKED / BUDGET_LIMIT / STALLED / REPLAN_REQUIRED / RETHINK / USER_REVIEW / RECONCILE_REQUIRED`。

## 二、完整 V2 生命周期与状态语义

- **活动阶段**：`READY` → `VERIFYING` → `EVALUATED` → `REWORK` → `DISPATCHING` → `WAITING`（边界触发 `CHECKPOINT`，恢复经过 `RECOVERING`）。
- **停止与终态**：
  - `PASS`：所有必需 AC 通过 **且** 最终累计输入与耗时在预算内；
  - `FAIL`：单次 `verify` 发现必需 AC 未通过（把日志交回 Chief）；
  - `USER_REVIEW`：自动必需项全部通过，仅剩人工 AC 为 `PENDING`；
  - `RETHINK`：Chief 判定目标、模型或策略本身需重构；
  - `STALLED`：连续 `stall_rounds` 轮无必需 AC 净改善；
  - `REPLAN_REQUIRED`：Task Guard 账本中关联任务进入暂停（或 Chief 要求重规划）；此时仍保留 Chief 协调与可信只读诊断，须经 `admin.mjs approve` 递增计划后方可恢复；
  - `BUDGET_LIMIT`：轮次、总耗时或累计输入超限（即便最后一轮功能通过，也分别记录 `functional_status: "PASS"` 与 `budget_status: "EXCEEDED"`）；
  - `BLOCKED`：受保护输入被篡改、验收超时/崩溃、Usage 未知（绝不当 0）、旧写入者未确认停止、无权威 Builder 完成证据或宿主不可用（绝不回退 V1）。

## 三、Runtime V2 与宿主接口契约

- 统一与 `.opencode/plugins/thinktank-runtime/`（Generation / Output / Context / Task Guard / Retry / Dispatch / Recovery）协同，保留 600K 模型容量、角色差异化软预算、工具单次参数预算与 `task_guard.unbound_policy: "auto_session"` 默认行为；不新增累计写盘硬配额，不创建冲突的重试/压缩回路。
- 分层恢复与防相乘约束：支持可选 `budget.max_recoveries`（默认 `2`），`resume` 同步核验累计恢复次数、总耗时、已记录 Token 与进展，禁止无限恢复。`opencode_adapter.py` 严禁对 `POST /prompt` 自动重试；遇到 `ECONNRESET` 等传输中断时通过 `reconcile_child_dispatch()` 查询真实子 Session（已创建则接管、确认未创建则标记 `DISPATCH_FAILED`、不确定则暂停 `DISPATCH_UNKNOWN`），杜绝重复 Builder。
- Adapter 契约：
  - `quiescent(session_ids)`：确认所有相关会话及外部写入者已停止；未知返回 `False`。
  - `recorded_input(session_ids)`：去重汇总 Chief 与全部子孙会话的可验证输入；未知返回 `None`。
  - `context_advice(chief)`：读取最新有效建议；`UNKNOWN` 不继续。
  - `boundary(state, advice)`：未验证原生 compaction/检查点接口前默认返回 `False`。
  - `dispatch(packet)` / `wait(receipt, remaining)` / `completed_builders(receipt)`：必须凭宿主真实完成状态核对 Builder，不接受模型自述完成或启动回执。
- 状态与防篡改：独占 `flock`、原子 `state.json`、`last_verify.json`、`events.jsonl` 与独立验收日志存放在 `.thinktank/goal-runtime/`；批准的 `contract.json`（模板见 `templates/GOAL_LOOP_V2_CONTRACT.example.json`）、`GOAL.md` 与 `verify_assets` 必须位于 workspace 之外并在每次 AC 前后校验 SHA-256。

## 四、测试与未验收边界

- 离线测试：`python3 -B tools/run_all_tests.py`（覆盖 Controller、Adapter、记录、Runtime 与故障恢复）。
- **`NOT_TESTED / BLOCKED`（环境受限）**：本地 OpenCode 2.5.0 已核对角色和会话父子关系。授权模型行为、只读隔离、后台审议完成到 Builder 放行及内网计量待实机验收。结果见 [验收报告](../VALIDATION_REPORT.md)。

### 委托与恢复证据

`run`／`resume` 的默认 HTTP Adapter 仅在真实宿主核验后配置 `task_ownership_enforced: true`。派发前将固定任务、计划、Goal 和剩余预算登记到同一 Runtime 账本。回执不明时查询原任务，保持 `BLOCKED` 或等待。人工确认也不能越过不确定的所有权、重复运行 Builder 或跳过宿主恢复确认。确认的替代会话与旧会话一起计入累计成本，外部验收仍通过 V2 `verify`。


## 五、独立审议关口

批准契约可设置 `review_mode`。默认 `observe` 只记录必审条件和未派发原因。试点获得宿主证据后，可以另行批准 `enforce`。策略与 Runtime 的 `strictOrchestration` 独立。当前默认 HTTP 实施适配器仍要求原有严格所有权；兼容无所有权的实现适配器须受信且另行配置，不能借此绕过生产 Runtime。

首次验收失败按原路径处理。之后按必要 AC 的回归和持续无改善判断，达到既有硬阈值时保留原因且不启动审议。可继续时，强制路径在创建 Builder 任务前检查独立只读意见、Chief 逐项处置、候选指纹、保护资产、预算和会话静止。Git 候选指纹覆盖受跟踪与未忽略的工作区文件，验收依赖应列入契约或工作区快照。需要重规划、改换策略或补证时返回既有终态。相同候选与证据对照原回执，无须重开会。不同候选或证据产生新 ID，并保留原审议。

`status --json` 的 `review_due` 保留当前触发原因，`review` 区分待审、未派发、意图、结果未知和完成；独立记录纪要状态。中断后用已有受控 `resume` 查询原请求，只有宿主确认未创建才允许后续重新尝试。审议累计输入与实施会话分开采集，按会话 ID 去重后累计。模型结果、纪要和生效决定有独立状态。授权 CLI、保存失败单独重试和历史查阅见 [记录配置](../templates/REVIEW_RECORDS.md)。

### 受信只读宿主接口

经实机核对后，操作员可在私有、工作区外的 `THINKTANK_HOST_CONFIG` 中指定 `review_bridge_config`。该值指向工作区外的 0600 JSON，包含 `version: 2`、准确的 `workspace`、稳定的 `host_scope`、`read_only_verified: true` 与工作区外经核准的绝对 `executable`。部署方须保证同身份的候选进程无法修改这些文件、执行器或回执源。桥的标准输入输出均为受限 JSON，未配置时缺失能力会显式阻断强制审议，不影响独立 verify/status。

桥接收 `START`、`RECONCILE`、`QUIESCENCE`，均携带 workspace、scope、candidate、review_id、host_scope。START 和 RECONCILE 带原始请求和证据引用，QUIESCENCE 带会话 ID 列表。回执重复这些绑定以及 `version: 2`、`isolated_read_only: true`。完成回执提供 Chief 及每位专家的已完成角色、会话、结果和证据引用、每会话输入、重大异议、Chief 处置及是否继续。查询未创建必须能核对原 ID，之后才能重试。仓库提供桥协议与验证，实机执行器须在部署环境提供和验证。当前环境没有可验证的生产审议执行器，配置保持 `observe`。

紧急回退时停止发起受强制审议影响的任务，由操作员先核对已发出的审议和写入者，再按批准的旧版本及既有恢复程序运行。保留本次 Goal 状态、保护资产、已花预算和授权历史；契约变更须走原有换版与对账流程。
