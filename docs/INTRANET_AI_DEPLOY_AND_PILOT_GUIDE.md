# 内网 AI 代理操作指南：应用本次 Chief 热修包与推进多 Chief 实机联调

> **读者**：在内网 OpenCode 2.5.0 环境中负责部署、配置、验证和调优 `AI_Think_Tank`（Chief 协作运行时）的 AI 代理或运维工程师。  
> **适用基线**：`codex/chief-collab-p0`（基于 `28d69ed` 的内网实机兼容性热修）。

---

## 0. 硬性红线（内网 AI 必须遵守）

1. **禁止手改运行层核心代码偏离主仓**：此前为排查心跳而在内网手工把 `DEFAULT_TT` 从 `../../..` 改成 `../..` 的临时改动，**必须用本包覆盖回统一主仓版本**，不要把硬编码 `../..` 提交到 Git（那会破坏仓库级 `.opencode/plugins/thinktank-runtime/` 加载与离线回归测试）。
2. **不要修改 `index.ts`**：内网实测已证实 OpenCode 2.5.0 原生支持解包 `import { Plugin } from '@opencode/plugin'; export default Plugin.define({...})`，保持原样即可。
3. **禁止降级安全权限门槛**：`TT_STATE_HOME` / `TT_COORD_HOME` / `TT_BUILD_HOME` 必须位于本机非 NFS 盘（如 `/var/tmp` 或本机 XFS/ext4）且目录权限为 **`0700`**、属主为当前用户、非符号链接。
4. **不要在内网维护两份手工漂移副本**：`~/.config/opencode/plugins/thinktank-runtime` 与仓库内的 `.opencode/plugins/thinktank-runtime` 应保持**同一份代码**（优先用软链指向仓库目录，见 Step 2）。
5. **严禁伪造或夸大验收**：未经真实 OpenCode 2.5.0 运行验证的功能一律标记 `NOT_TESTED`；测试故障注入与冲突拦截必须在独立测试仓库进行，严禁在生产业务分支直接演练。

---

## 1. 本次热修包解决了什么（5 项改动）

| 编号 | 文件 | 改动说明 | 解决的内网实机问题 |
|---|---|---|---|
| **1** | `.opencode/plugins/thinktank-runtime/coord-client.mjs` | 新增 `resolveDefaultTtPath(HERE)` 与 `cleanPythonEnv()` | 自动兼容 **仓库 3 级布局**（`.opencode/plugins/thinktank-runtime/` → `../../../tools/tt`）、**全局 2 级布局**（`~/.config/opencode/plugins/thinktank-runtime/` → `../../tools/tt`）、软链目录（`realpathSync`）及 `TT_BIN`/`THINKTANK_TT_BIN` 显式覆盖；子进程调用 `tools/tt` 前自动删除 `PYTHONHOME` |
| **2** | `.opencode/plugins/thinktank-runtime/tui.mjs` | 复用 `resolveDefaultTtPath`、`cleanPythonEnv`，补齐 `process.env.PYTHON3 ?? 'python3'` | 修复此前热修漏改 `tui.mjs` 导致的 `/tt-panel` 仍受 `PYTHONHOME` 3.11 污染崩溃及找不到 `tools/tt` 的问题 |
| **3** | `.opencode/plugins/thinktank-runtime/recovery-executor.mjs` | 外部恢复桥子进程 env 删除 `PYTHONHOME` | 防止后续启用 Python 恢复桥（如 `recovery_bridge.py`）时因 `PYTHONHOME` 跨版本冲突启动崩溃 |
| **4** | `.opencode/plugins/thinktank-runtime/runtime.mjs` | ① `TT_STATE_HOME` 权限/不存在报错附带真实路径、八进制权限与 `chmod 700` 修复提示；② `cleanup()` 退出前给所有活跃 `liveSessions` 补发 `EXITED` 心跳；③ `sendHeartbeat()` 遇 `HOST_INSTANCE_CONFLICT` 自动移出 `liveSessions` | ① 报错一目了然不再盲猜；② 正常退出会话立即在 Monitor 显示 `EXITED`（不必等超时变 `STALE`）；③ 跨宿主冲突会话不会每 20s 定时刷错 |
| **5** | `tools/tt_config/doctor.py` | 新增 `state_home`（`0700` 校验 + `chmod 700` 提示）与 `python_env`（`PYTHONHOME` 冲突预警）诊断项 | 启动 OpenCode 前运行 `tt doctor --json` 即可提前发现目录权限或 `PYTHONHOME` 问题 |

---

## 2. 内网 AI 逐步执行清单（按顺序执行，不要跳步）

### Step 1：清理并回退旧手工热修（防分叉）

如果此前手工修改过 `coord-client.mjs` 或 `tui.mjs`，先核对并归档旧备份：

```bash
# 确认当前仓库路径（请替换为内网实际路径，例如 /usr2/m01288/.config/opencode 或独立仓库目录）
export AI_TT_ROOT="<内网 AI_Think_Tank 根目录>"

# 若是 git 仓库，先检查手工 diff，避免把旧的硬编码 ../.. 混入提交
git -C "$AI_TT_ROOT" status -s
```

### Step 2：应用本次增量包并统一双路径（仓库目录 + 全局插件目录）

1. **只读校验并还原增量包到 `$AI_TT_ROOT`**：
   ```bash
   python3 -B restore_<本次增量包名>.py --verify-only --bundle <本次增量包名>.json
   python3 -B restore_<本次增量包名>.py --bundle <本次增量包名>.json "$AI_TT_ROOT"
   ```
2. **校验仓库完整性**：
   ```bash
   cd "$AI_TT_ROOT"
   sha256sum -c SHA256SUMS.txt
   node tests/test-host-env-compat.mjs
   ```
3. **统一全局加载路径（消除两份副本漂移）**：
   - 检查 `opencode.json` 实际加载的插件目录（如 `~/.config/opencode/plugins/thinktank-runtime`）。
   - **推荐方式（软链统一）**：备份旧的 `~/.config/opencode/plugins/thinktank-runtime` 后，将其软链到 `$AI_TT_ROOT/.opencode/plugins/thinktank-runtime`（新代码会自动通过 `realpathSync` 找到 `$AI_TT_ROOT/tools/tt`）：
     ```bash
     mv ~/.config/opencode/plugins/thinktank-runtime ~/.config/opencode/plugins/thinktank-runtime.bak.$(date +%s)
     ln -s "$AI_TT_ROOT/.opencode/plugins/thinktank-runtime" ~/.config/opencode/plugins/thinktank-runtime
     ```
   - **备选方式（独立拷贝）**：若宿主环境不允许软链，则将 `$AI_TT_ROOT/.opencode/plugins/thinktank-runtime/` 完整同步到 `~/.config/opencode/plugins/thinktank-runtime/`，并确认 `~/.config/opencode/tools/tt`（或环境变量 `TT_BIN=$AI_TT_ROOT/tools/tt`）存在且与 `$AI_TT_ROOT/tools/` 同步。

### Step 3：环境前置体检（本地盘 + `0700` + `tt doctor`）

在启动 OpenCode 前，**务必保证所有运行时/协调目录都在本机非 NFS 盘且权限为 `0700`**：

```bash
export TT_ROOT="/var/tmp/thinktank-$(id -u)"
mkdir -p "$TT_ROOT/coord" "$TT_ROOT/state" "$TT_ROOT/build"
chmod 700 "$TT_ROOT" "$TT_ROOT/coord" "$TT_ROOT/state" "$TT_ROOT/build"

# 若 shell 导出了与目标 python3 不一致的 PYTHONHOME，手工执行 python3 CLI 时请先 unset PYTHONHOME（或使用 env -u PYTHONHOME）
env -u PYTHONHOME \
  TT_COORD_HOME="$TT_ROOT/coord" \
  TT_STATE_HOME="$TT_ROOT/state" \
  TT_BUILD_HOME="$TT_ROOT/build" \
  TT_COORD_PROJECT="<你的测试项目ID>" \
  python3 -B "$AI_TT_ROOT/tools/tt" doctor \
    --workspace "<隔离测试仓库路径>" \
    --cli-path /tools/dk/tools/opencode/2.5.0/opencode.bin \
    --json
```

核对输出：
- `coord_db` 为 `READY`（未初始化则先运行 `tt setup --local-root /var/tmp --workspace <repo> --project-id <pid> --apply`）
- `state_home` 为 `READY`（绝不能是 `BLOCKED`）
- 若看到 `python_env` 提示 `PYTHONHOME_MISMATCH_WITH_INTERPRETER`，插件侧已自动清除 `PYTHONHOME`，但手工执行 `python3` 时记得加 `env -u PYTHONHOME`

### Step 4：清理旧探针残留，建立干净的测试协调库

1. 停掉此前心跳测试遗留的 tmux 会话（如 `tmux -L tthb kill-server`，不影响其他正常 OpenCode 会话）。
2. 如协调库中残留手工探针行（如 `test-probe-1`、`envtest-1`、`envprobe`、`json-argtest` 等），**不要手工修改生产库**；直接用全新目录（如 `/var/tmp/thinktank-$(id -u)/pilot-k4/{coord,state,build}`，`chmod 700`）做干净的 K4 试点。

### Step 5：按 K4 渐进顺序推进多 Chief 实机验收

> **重要**：OpenCode 2.5.0 默认 agent 可能是 `build`（此前截图已观测到 `ses_... -> build / IDLE`）。跑 Chief 协作验收时，**必须显式以 `chief` 角色启动 Chief 会话**（Monitor 会话设 `THINKTANK_CHIEF_MODE=monitor`）。

#### 阶段 1：2 Chief + 1 Monitor Chief（同 worktree，先跑稳再扩）

在隔离测试 Git 仓库中启动：
- **Chief A**（`THINKTANK_RUNTIME_MODE=enforce`、`THINKTANK_OWNERSHIP_MODE=enforce`、`THINKTANK_RECOVERY_MODE=manual`、`THINKTANK_REVIEW_MODE=observe`、`THINKTANK_AUTO_COORD_CLAIM=1`，显式选 `chief` 角色）
- **Chief B**（同上环境变量，指向同一 `TT_COORD_HOME` 与 `TT_COORD_PROJECT`，显式选 `chief` 角色）
- **Monitor Chief**（`THINKTANK_CHIEF_MODE=monitor`、`THINKTANK_RUNTIME_MODE=enforce`；或在相邻终端跑零 LLM 监控：`env -u PYTHONHOME TT_COORD_HOME=... python3 -B tools/tt panel --project <pid> --watch --interval 2`）

逐项验证并留存客观证据（事件行/命令 JSON 输出）：
1. **注册、心跳与正常退场**：
   - `events.jsonl` 出现 `loaded` 且 `coordEnabled: true`；
   - `tt coord agent list` 显示 Chief A / Chief B（`role=chief`）心跳每 20s 递增；
   - 正常退出一个 Chief 会话，确认其立刻变为 `EXITED`（而非滞留到超时变 `STALE`）。
2. **共享 worktree 写冲突拦截**：
   - Chief A 认领并持有 `src/a.rs` 写意图（通过 `tt coord coord-task register/claim` 或 `THINKTANK_AUTO_COORD_CLAIM=1` 派发）；
   - Chief B 尝试写入 `src/a.rs` → 必须被拦截（`SHARED_WORKTREE_WRITE_CONFLICT`）；
   - Chief B 写入不重叠路径 `src/b.rs` 或读取 `src/a.rs` → 必须放行。
3. **跨 Chief 离线信箱闭环（`read != ack`）**：
   - Chief B 离线时，Chief A 发 `TASK_REQUEST`；
   - Chief B 上线触发 `prompt`/`context` hook 后，消息仍保持 `PENDING`（禁止自动 ACK）；
   - Chief B 响应 `ACCEPTED` + 认领任务 + 显式 ACK；Chief A 收到关联 `RESPONSE`。
4. **人类决定修订 `v1 -> v2` 与作用域隔离**：
   - 批准 `goal:G1` 决定 `v1` 后再修订为 `v2`，验证 `v1` 变为 `SUPERSEDED`，所有 Chief 的 Context Pack 只注入 `v2`；
   - `goal:G10` 的阻塞异议不得串扰到 `goal:G1`。
5. **零 LLM 面板**：
   - Monitor Chief 运行 `/tt-panel` 或旁路终端运行 `tt panel --watch`，确认不触发模型调用且展示活跃 agent、阻塞异议、待处理恢复与写意图。

#### 阶段 2：扩至 4 Chief + 1 Monitor Chief（阶段 1 全绿且落地 v1.6 Schema v6 后执行）

先对既有协调库执行备份优先迁移至 Schema v6：
```bash
env -u PYTHONHOME TT_COORD_HOME="$TT_ROOT/coord" python3 -B "$AI_TT_ROOT/tools/tt" coord migrate
```

按 v1.6 §13（S2-A..S2-G）与 `docs/RUNBOOK_OPENCODE_2_5_0.md` §6 依次验证：
- **S2-A（4 Chief + 1 Monitor + 真实子专家）**：确认 `tt coord agent list` 显示 `registered_verified_chiefs=4`（复验 `ID-01` 不再为 `UNKNOWN`）、`monitor_observers=1`，且实际派发 Builder / Verifier / Decision Expert / 只读专家回执准确。
- **S2-B（4 linked worktrees 与冲突边界）**：在 2 个额外 linked worktree（`wt-c`/`wt-d`）并行写同名文件放行，同 worktree 冲突拦截，并实测 `THINKTANK_AUTO_COORD_CLAIM=1` 自动认领与退出释放。
- **S2-C（跨 Chief 离线信箱 + Member 单处理者 CAS + 恢复审批）**：验证 `tt coord member create/bind` 与 `mail send --recipient-kind member` + `mail claim-handler`（含 v1.6.1 `mail ack`/`mail respond` 的 `--handler-session` 与 `--handler-epoch` 代数防陈旧写）、以及 `WAIT_APPROVAL -> APPROVED -> EXECUTED`（确认未停旧写者被 `ISOLATED_WORKTREE_REQUIRED` 拦截）。
- **S2-D / S2-E（三轴 Decision Policy + Decision Expert 受控提交与主动评审闭环）**：经可信操作者激活政策（`tt coord policy activate --policy-file ... --authorization ...`），验证：
  1. 真实 `session.context` 注入包含三轴（`autonomy`, `risk`, `arch_priority`, `handoff`, `evidence_gate`）；
  2. Decision Expert 无需开放 `shell`/`edit`，通过 MCP `coord_policy_decision_submit`（或受信宿主 `tt coord decision-ref activate-policy --caller-session ...`）走完完整身份/版本/派发回执/证据/作用域校验并产出 `POLICY_AUTHORIZED`；
  3. 架构争议时 System Architect / Verifier / Challenger 实际产生产物与异议，Decision Expert 综合裁决后 Chief 推进 Builder，保留项仍升级给人类，人类修订可随时覆写机器决定并触发 `HUMAN_CORRECTION`。
- **S2-F（2 路 / 4 路 Rust Cargo 构建）**：分开记录 2 路与 4 路真实 target 隔离、锁等待、耗时与 Cargo v2 回执校验。
- **S2-G（零 LLM Monitor 持续刷新、进程重启恢复 & 宿主权限减噪）**：核验 OpenCode 重启后已有 `role_revision >= 2` 的会话能自动对齐 SQLite 水位线递增 `activation_epoch`（无 `STALE_ROLE_REVISION` 死锁）；核验只读 `git`/`tools/tt panel|coord` 查证不再反复弹窗，同时隔离 worktree 无人值守测试需由操作者显式使用 `--auto` 或 worktree 级宿主白名单（不放开全局 `edit:* allow`）。

#### 阶段 3（v1.6.2）：推荐日常环境变量与 `exp4` 环境预注入/探索效率对照实验

日常与 `exp4` 建议补充以下环境变量（不拷 `tools/tt` 进业务仓，依赖运行时注入的全局 `tt_bin`）：
```bash
export THINKTANK_DISPATCH_GUARD_MODE=observe          # 落盘 dispatch_attempts，不阻断日常派发
export THINKTANK_EXTRA_AGENTS="lib-ws,project-steward" # 若 ~/.config/opencode/.opencode/agents/ 含业务自定义 Agent
mkdir -p "$TT_STATE_HOME" && chmod 700 "$TT_STATE_HOME" # 严防 0755 导致插件静默未加载！
```
- **开跑前强制核对**：`events.jsonl` 必须出现 `kind="loaded"`、`coordEnabled: true` 与 `environmentContext.tt_bin`，且 `stderr` 无 `[THINKTANK FATAL]`。
- **`exp4` A/B 对照（外部干净业务仓，无 `tools/tt`，同模型/同任务/同时间预算）**：
  - 对比 `A (consultative)` vs `B (autonomous + performance)` vs `C (autonomous + conservative)`，采用存在**未实测性能/风险争议**的题目；
  - 重点采集 7 项指标：① 环境与插件探查次数（对照此前 57 次）；② 插件源码读取次数（业务仓目标为 0）；③ `coord_context_pack` 中的 `contextHookMs` / `pythonCliCalls` / `pythonCliMs`；④ 首次派发 Builder 耗时；⑤ 外部仓经 MCP 或全局 `tt_bin` 真实写入 `decision_refs (POLICY_AUTHORIZED)`（且缺实测证据被 `POLICY_BEHAVIORAL_EVIDENCE_MISSING` 拦一次）；⑥ 人类再批 `VERIFIED_HUMAN` 覆写闭环；⑦ 完整跑完 Verifier 且人工打断次数清晰可比。

### 2.4 v1.6.3 升级、`exp5` 分阶实机验收（H1–H7）与日常统一入口

- **升级已有 Schema v6 数据库（备份优先，切勿删库）**：
  ```bash
  env -u PYTHONHOME python3 -B "$TT_BIN" coord migrate
  env -u PYTHONHOME python3 -B "$TT_BIN" doctor --json
  ```
- **日常统一入口（先初始化，再按需 opt-in `--launch` 启动并握手确认）**：
  ```bash
  cd /path/to/your_business_repo
  env -u PYTHONHOME python3 -B "$TT_BIN" setup --local-root /var/tmp --workspace "$PWD" --project-id my-proj --apply
  # 仅生成启动计划（默认 plan_only=True，向后兼容）：
  env -u PYTHONHOME python3 -B "$TT_BIN" start --local-root /var/tmp --workspace "$PWD" --project-id my-proj --mode execution
  # 显式拉起 OpenCode 并等待本次进程唯一 TT_LAUNCH_ID 真实 loaded + coordEnabled 握手（可选 --layout single|dual|team 与 --apply-layout --pane-id <id>）：
  env -u PYTHONHOME python3 -B "$TT_BIN" start --local-root /var/tmp --workspace "$PWD" --project-id my-proj --mode execution --launch --layout single --apply-layout
  # 另开只读零 LLM 监控窗格：
  env -u PYTHONHOME TT_COORD_HOME=/var/tmp/tt-coord python3 -B "$TT_BIN" panel --project my-proj --watch --interval 2
  ```
- **受控提案激活（由父 Chief 仅凭不可变 `proposal_id` 与 `--submitter-session` 触发；严禁手写 minutes.json 或传裸身份参数；操作者离线代提须显式加 `--operator-override`）**：
  ```bash
  env -u PYTHONHOME python3 -B "$TT_BIN" coord decision-ref submit --project my-proj --proposal-id PROP-XXXXXXXXXXXX --submitter-session <chief_session_id>
  ```
- **`exp5` 分阶实机必验（`H1–H7`，每臂独立 `/var/tmp/tt-exp5-*` 与 `0700` 目录，证据写入 `docs/evidence/v1_6_3_exp5_acceptance.json`）**：
  - `H1`：无 MCP 只读 DE 返回单个 `DECISION_PROPOSAL` 并干净退出（0 次搜索 `cli.py`/`policy.py`/`tools/tt`）；
  - `H2`：外部干净仓 Runtime 捕获不可变 Proposal、自动同步 `dispatch_attempts`，受控 `decision-ref submit --proposal-id` 激活 `POLICY_AUTHORIZED`；
  - `H3`：DE 正常 `EXITED` 后延迟激活成功；篡改裁决/跨作用域/未完成 DE 被拒；
  - `H4`：缺实测/独立评审被 `POLICY_BEHAVIORAL_EVIDENCE_MISSING` 拒，补真证据后通过；`consultative` 无 `VERIFIED_HUMAN` 批准阻断 Builder；
  - `H5`：完整 L2/L3 `DE → Builder → Verifier` 固定候选全链收尾；
  - `H6`：真实操作者 `VERIFIED_HUMAN` v2 覆写 v1，Context Pack 仅注入 v2，跨 Goal 零串扰；
  - `H7`：2/4 Chief + 1 零 LLM Monitor + WezTerm GUI 独立 linked worktree 实机联调（未测四路不得宣称四路通过）。

---

## 3. 常见异常速查（内网 AI 排障指引）

| 现象 / 报错 | 根因 | 正确处理 |
|---|---|---|
| `failed to load plugin ... TT_STATE_HOME must be a private owned directory (path=..., mode=0755)` | 目录权限过宽或未提前创建 | `mkdir -p <path> && chmod 700 <path>`（严禁删掉权限校验） |
| `loaded` 事件中 `coordEnabled: false` | `TT_COORD_HOME` 或 `TT_COORD_PROJECT` 未导出，或插件副本与 `tools/tt` 路径不匹配 | 检查环境变量，确认存在 `tools/tt` 或显式设置 `TT_BIN=<绝对路径>/tools/tt` |
| 手工运行 `python3 tools/tt ...` 报 `PYTHONHOME = '...python-3.11.10'` | 宿主 shell 继承了 EDA Python 3.11 的 `PYTHONHOME` | 插件已自动剔除；手工命令行前加 `env -u PYTHONHOME` 或用 `unset PYTHONHOME` |
| `HOST_INSTANCE_CONFLICT` | 同一 `agent_instance_id` 在另一活跃 `host_instance_id` 注册或发心跳 | 核对是否有双开/残留进程复用同一 session ID；切勿强改数据库绕过 |
| `reviewMode=enforce` 报 `BLOCKED_UNVERIFIED_BRIDGE` | 开了 `THINKTANK_REVIEW_MODE=enforce` 但未配置 `THINKTANK_REVIEW_BRIDGE_MANIFEST` | 日常先保持 `THINKTANK_REVIEW_MODE=observe`；启用 enforce 前必须配置并核验受信桥清单 |
| `DECISION_CONTEXT_INCOMPLETE` 拦写 | 当前作用域超过 5 条已批准决定被 Context Pack 截断且处于 `ownershipMode=enforce` | 按提示分页查询完整已批准决定后再执行受保护写操作 |

---

## 4. 汇报模板（内网 AI 完成验证后按此格式回传）

回传结果时请严格附带真实证据，不写空泛结论：
1. **环境事实**：OpenCode 版本、Git commit SHA、已脱敏的关键环境变量（含 `TT_COORD_HOME`/`TT_STATE_HOME`/`TT_BIN`）。
2. **变更核对**：`sha256sum -c SHA256SUMS.txt` 结果、`test-host-env-compat.mjs` 输出、是否已用软链消除双副本。
3. **分项验收表**：每项注明 `HOST_PASS` / `FAIL` / `NOT_TESTED` 与对应日志片段（如 `events.jsonl` 的 `loaded` 行、`agent list` 输出、`SHARED_WORKTREE_WRITE_CONFLICT` 报错原文）。
4. **遗留风险与阻塞**：明确列出未测项或任何新发现的 OpenCode 2.5.0 宿主行为差异。
