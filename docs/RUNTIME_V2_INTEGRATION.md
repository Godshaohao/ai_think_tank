# Runtime V2 integration candidate

基线 8ea8df43c927c71fbe99914b1ab382ce17daf691。仅一个 V2 入口 `.opencode/plugins/thinktank-runtime/index.ts`，支持模块同目录。旧独立插件归档于 `tools/legacy_plugins/`，仅供历史回归。先核对全局和项目插件配置，移除旧入口（备份），不得覆盖其他团队插件。默认 disabled；tcsh `setenv THINKTANK_RUNTIME_MODE observe` 后重启。不要在真实宿主验收前使用 enforce。依赖宿主兼容的 @opencode/plugin；离线环境需预装匹配版本，不自动联网安装。若版本或注册失败，停止验收，不宣称已加载。

官方依据：https://opencode.ai/docs/build/plugins/server/ ，https://opencode.ai/docs/build/plugins/migrate-v1/ ，https://opencode.ai/docs/build/api 。当前公开文档并非固定 2.5.0 类型快照；必须用实际 SDK 和二进制验证。V2 使用单事件 hook 和异步事件流，不再依赖 message.updated。context_preflight 的 serializedBytes 不是 token。step.ended 的 data 字段需要真实样本核对，未知记录 schema_unknown，不猜测。缓存口径默认 unverified。观察模式不改请求、结果或重试；enforce 仅拦工具参数、截断纯文本工具结果、调整宿主重试并注入短生成提示。失败与上下文只建议，不 abort。结构化文件/混合输出保留不截断。原始证据是 hook 收到的内容，不保证宿主未预截断。输出保存失败时按下文的溢出策略处理。每次加载的证据额度64MiB，不是跨重启磁盘硬配额；人工清理。私有目录要求0700，勿对共享目录盲目 chmod。日志不记录正文，证据文件含正文，不上传。

Goal adapter 是显式启用的 HTTP 候选，限定独立 loopback server，禁止共享生产服务。先用真实宿主核对 /api/session、active、message、prompt、分页、usage/cache、agent/outcome 字段及创建/提交 body；未知结构停止。配置 THINKTANK_HOST_CONFIG 指向可信 JSON：workspace, base_url, host_contract_verified（实测后才 true）, usage_mode（inclusive/exclusive 实测选择）, writer_check_argv（可信外部写入者检查命令，不能用 true 冒充）。可选 THINKTANK_HOST_AUTH 由用户设置，不写日志。使用现有 Goal CLI --adapter 指向 tools/goal_loop_v2/opencode_adapter.py。该候选只接受新 Builder 会话成功证据，不接受复用 Builder；没有可靠 admission/turn correlation、外部 writer fencing、自动 compaction/recovery 或 RETHINK 结构化信号，不能作为生产自动循环。boundary 返回 False，要求人工处理。Goal controller 保存 wait 后动态子会话及最终功能/预算状态。单次独立验收通过 Goal V2 的 `verify` 执行，无需模型或 Adapter。不得伪造 host_contract_verified。

真实验收：隔离项目启动 OpenCode 2.5.0，确认 loaded；分别执行短写、5000B写、超过32KiB写、41046B纯文本输出、混合输出；核对磁盘与完整证据。注入429/503/reset，核对物理请求次数及不重复写。观察 Chief/Builder step usage 和 cache；确认64K不 abort。用批准 Goal 运行 fail→Builder→pass，核对动态子孙、排队、全部结束、外部写入者、最终预算、断线后不重派。对 compaction、恢复、人审、连续指标、后台结果裁剪分别验收；当前未实现/未验证，禁止标 PASS。回退 unsetenv THINKTANK_RUNTIME_MODE，移除统一入口并重启；保留证据，不自动恢复旧插件。


## 并行汇合与会话恢复

以下是 V2 集成的目标契约，实际回执与后台结果投递仍需真实宿主验证（NOT_TESTED）。

OpenCode 2.5.0 的 `subagent` 返回后台子会话 ID。Chief 记录回执后可以结束本轮，收到后台结果时继续调度。没有新的调度动作时，等待运行时回报。只收到启动回执、会话暂时空闲或子任务仍有后台工作时，保留运行状态。只有拿到本任务的最终结果才释放后续依赖。

本包启用二级委派。决策专家（Decision Expert）、系统架构师、信息设计师和知识架构师可向各自权限白名单的专家派发只读辅助工作（严禁派发 Builder 或与 Chief 递归互派），并负责收集、恢复和汇总其直接子会话；真实宿主的嵌套权限放行与只读隔离仍待实机验证（NOT_TESTED）。Chief 协调直接子会话及其汇总结果。所有层级沿用同一模型容量约束。

收到错误或明确超时后先核对磁盘、任务记录和写入者状态。只在原会话不可恢复且旧写入者已停止时安排替代写入会话。排队、限流和批量超时按网关指示退避。应用层的完整操作步骤见 `context-management`。


## 超长输出与证据保存

`enforce` 达到单次运行的 64 MiB 证据配额或证据文件写入失败时，默认仍按各工具的 UTF-8 字节预算截断首尾，标注 `evidence_not_saved: quota_exceeded` 或 `write_failed`。完整证据只有成功写入才提供路径。`output_overflow_policy: "passthrough"` 明确选择在这两种失败时保留原始输出。`observe` 只报告超限，不修改输出。

## 默认轻量护栏核 vs 实验性严格编排锁（`THINKTANK_STRICT_ORCHESTRATION`）

遵循“插件只做无状态/单次软拦截与观测，不做跨会话持久锁”原则：
- **默认模式（`THINKTANK_RUNTIME_MODE=enforce`，未设 `THINKTANK_STRICT_ORCHESTRATION=1`）**：仅启用 **4 项零死锁核心能力**——① 瞬时网络 2 次退避重试（`retry.mjs`，共 3 次请求）；② 单次参数超预算拒绝并提示拆分（`generation.mjs`，纯单次 `SPLIT_REQUIRED`，不累计停写）；③ 超长纯文本工具输出截断预览与原文落盘；④ Context 观测与脱敏 `events.jsonl` 审计留痕（含 `dispatch_intent` 仅审计不阻断）。角色权限交由 OpenCode 原生 `permissions`（Chief 已原生放行常用只读 `shell` 命令），并行写隔离建议采用 `git worktree`，完成判定交由外部 `goal_loop_v2 verify`。
- **实验性严格编排锁（需显式设 `THINKTANK_STRICT_ORCHESTRATION=1`）**：仅在专项实验或受控自动循环联调时开启 `ownership.mjs` 所有权拦截、`task-guard.json` 跨工具累计停写、`dispatch-state.json` 派发互斥与 `recovery-executor.mjs` 外部桥。

## Task Guard 绑定与错误隔离（需 `THINKTANK_STRICT_ORCHESTRATION=1`）

Task Guard 默认 `task_guard.unbound_policy: "auto_session"`，新会话首次调用受管工具自动登记独立会话任务，不因未预绑定而拦截正常短命令；严格任务按需启用 `reject` 并在派发前经 `admin.mjs` 或 `opencode_adapter.py`（`"task_guard_strict": true`）预绑定。六类错误 `UNBOUND`、`SPLIT_REQUIRED`、`REVIEW_REQUIRED`、`REPLAN_REQUIRED`、`STATE_UNAVAILABLE` 与 `PROVIDER_TRANSPORT_ERROR` 严格分离；`REPLAN_REQUIRED` 仅暂停该任务写入，不阻断只读诊断、Chief 或其他独立 Builder/Verifier。详见 `docs/TASK_GUARD.md`。

## 瞬时网络故障容错、7 态派发与分层恢复

- **统一瞬时重试策略（单一重试控制权）**：由 `.opencode/plugins/thinktank-runtime/retry.mjs` 与 `policy.json`（`single_authority: "runtime_v2_retry_hook"`）统一掌管。默认候选策略为最多 **2 次额外重试**（共 3 次请求），初始退避 **5 秒**、指数退避（×2，上限 60s）并叠加 **±20% 随机抖动**；HTTP `429` 严格遵循 `Retry-After`（秒数或 HTTP-Date）。**认证错误（401/403）、策略拒绝（`POLICY_REJECTION` / `UNBOUND` / `SPLIT_REQUIRED` / `REVIEW_REQUIRED` / `REPLAN_REQUIRED` / `STATE_UNAVAILABLE`）、协议错误（`PROTOCOL_ERROR`）与上下文超限（413 / token limit）永不进入网络重试**。
- **防止多层重试相乘**：通过 `session.hook('model.request')` 统计每会话实际尝试次数并与 `session.hook('retry')` 共同执行总尝试上限，防止 SDK、OpenCode 宿主、Runtime 与 Goal Loop 各自独立重试相乘；`opencode_adapter.py` 严禁对 `POST /prompt` 自动重试。部署到内网时必须核对宿主/SDK 重试配置（期望 `sdk_max_retries_expected: 0`）以及真实 `attempt` 编号口径（`policy.json` 支持 `attempt_base: 2` 或 `1`，未在真实 2.5.0 宿主实测前保持 `attempt_numbering: "1_based_initial_request_verify_on_host"`）。
- **关键事件脱敏持久化**：Runtime V2 默认将关键事件（Retry 决策、实际重试、失败、委托意图/状态/核对、Session 事件、恢复证据与 Task Guard 事件）以 `0600` 权限持久化至 `.thinktank/runtime-v2/events.jsonl`；严格脱敏认证密钥/Token/Cookie 并省略完整业务源码与原始命令正文。
- **7 态确定性任务派发与自动终态回填**：`.opencode/plugins/thinktank-runtime/dispatch.mjs` 维护原子持久化账本 `.thinktank/runtime-v2/dispatch-state.json`，严格区分 `PLANNED`、`DISPATCHING`、`DISPATCHED`、`DISPATCH_UNKNOWN`、`DISPATCH_FAILED`、`RUNNING`、`COMPLETED`。当宿主未提供 `callID` 时自动生成唯一 `dispatchId` 避免误报 `DISPATCH_IDENTITY_UNAVAILABLE`；子会话收到 `session.execution.started` / `succeeded` / `failed` / `deleted`（含同步先完成于 `execute.after` 场景）时自动回填 `RUNNING` / `COMPLETED` / `DISPATCH_FAILED`，已完成任务不再阻断后续新派发。遗留悬空记录可通过可信 `admin.mjs ROOT dispatch-status` / `dispatch-reconcile` / `dispatch-close-stale` 清理。
- **恢复衔接与同会话串行化**：瞬时重试耗尽登记任务级持久请求，同一会话的 `request`/`terminal`/`reconcile` 按队列严格串行（跨会话保持并行），彻底消除 `terminal` 与 `reconcile` 并发抢锁导致的 `RECOVERY_LOCKED` 停滞。默认入口初始化恢复执行器；可信宿主桥缺失时记录 `RECOVERY_UNAVAILABLE`。执行器等待失败或中断事件，再独立核对旧 Session、子孙和外部写入者均已停止。检查点、已批准预算和进展缺失时保持阻塞。旧 Session 可续作则沿用，否则创建同角色 Session，沿用任务 ID、计划版本、累计预算和拒绝历史。
- **回执与执行分别核对**：创建和提示提交前先保存进度。回执丢失只查询原恢复 ID；只有关联的实际执行开始/成功事件才写入 `STARTED`/`SUCCEEDED`。无法确认时保留证据和原任务，拒绝重复派发。恢复耗尽后由 Chief 复盘并提交新计划，重大取舍可请 Decision Expert。


### 内网 OpenCode 2.5.0 故障注入验收清单（当前环境 `NOT_TESTED / BLOCKED`）

由于当前开发机未安装 OpenCode 2.5.0 二进制，**要求 1 与要求 11 尚未实测**；迁入内网后必须使用本地故障注入代理（拦截 Provider HTTP 流量）依次实测并保留证据，不得以模拟 Hook 测试冒充验收：
1. 核对真实 `opencode --version`、SDK `maxRetries`、宿主默认重试次数与 `session.hook('retry')` 的真实 `attempt` 起始值（确认 `attempt_base` 为 `2` 或 `1`），直接抓取代理 HTTP 请求计数（不得凭调用栈推断）。
2. 注入首次 `504` 与连续两次 `ECONNRESET`，验证实际 HTTP 请求次数、退避间隔（~5s / ~10s ±20%）、任务成功恢复且 `events.jsonl` 完整落盘且无密钥/源码泄露。
3. 注入 3 次连续 `ECONNRESET` 触发重试耗尽（1 次初始 + 2 次重试），验证进入 Session Recovery、检查点校验、新 Session 续跑与 Task ID/拒绝记录继承，以及累计预算超限正确停止。
4. 在 Chief 委托子 Agent 前/后注入 `ECONNRESET`，核对真实子 Session 数量（确保零重复 Builder）、接管路径及不确定态暂停核对。

## 受信宿主桥与部署

唯一入口保持 `.opencode/plugins/thinktank-runtime/index.ts`。在 `enforce` 时，`setupRuntime` 装配恢复执行器，`loaded.recoveryExecutor` 报告桥配置是否可用。生产须先在独立账户和隔离工作区验证宿主字段、工具覆盖、权限及外部写入者探针。

- 将 `THINKTANK_RECOVERY_CONFIG` 指向候选工作区外由操作者保护的 JSON，字段为 `version: 2`、绝对真实 `workspace`、`host_contract_verified`、`adapter_argv`。宿主实测通过后才可设置 `host_contract_verified: true`。主程序与脚本参数路径均由可信操作者固定，Agent 无写权限。
- 可用仓库的 `python3 -B -m goal_loop_v2.recovery_bridge` 作为桥进程。通过可信环境提供 `PYTHONPATH` 和工作区外 `THINKTANK_HOST_CONFIG`。桥只访问已验证的独立 loopback；目标环境提供 `recovery_evidence_argv`，负责独立读取任务检查点、旧会话和外部写入者状态并查询确切的宿主事件。它不执行模型提供的命令，也不根据时间顺序猜测关联。
- 桥每次在 stdin 接收一个 JSON，stdout 返回一个 JSON。请求包含 `version`、`workspace`、`operation`、`recoveryId`、`taskId`、`goalId`、`planVersion`、`ownerRole`、`oldSession`、`newSession`、`parentSession`、`sessions`。关联回执必须回填 `recoveryId/taskId/planVersion/ownerRole/session/evidenceId`。
- `inspect` 要提供直接宿主终止证据、外部写入者已停止的判断、`resumable`、跨会话累计 `recordedInput/elapsedMs` 和冻结检查点。检查点包括同一任务身份、`next/goal/acceptance/model`、`maxRecordedInput/maxElapsedMs`、`files`（项目相对路径到 SHA-256）。有 Goal 时另需累计 `goalBudget`，预算取外部证据与批准契约中更严格的限制。
- `create` 创建带恢复 ID 的空闲同角色会话；`created` 只查已创建实例，回执含 `idle: true`。 `submit` 只提交已验证剩余任务；`confirm` 只读实际开始/成功/失败证据，提供确切 `state: STARTED|SUCCEEDED|FAILED` 与因果关联。缺证据返回 null。创建或提交不自动重发。

真实验收须观察同一恢复 ID 的旧会话停止、检查点哈希、所有者转移、唯一提交、后续真实执行事件及可核对的工作结果。独立 Builder 可继续。独立验收前 Goal V2 仍需遵守其专用服务器的写入者静默条件。


### OpenCode 2.6.4

Linux 桌面包的 `/usr/bin/opencode` 是 GUI。宿主联调使用同包的 `/usr/share/opencode/opencode-cli serve`。2.6.4 支持观察模式。仅在隔离验收或目标环境权限与宿主契约通过后，方可在可信启动环境设置 `THINKTANK_RUNTIME_HOST_VERSION=2.6.4` 启用 enforce。恢复仍需保护配置、写入者探针和因果证据桥。配置文件应设 0600。

官方 2.6.4 宿主以 loopback 合成 Provider 验证插件加载、任务失败和一次同角色替代续跑。恢复以实际会话事件和持久化转录确认。检查点和预算为合成值，真实模型、生产写入者隔离和同 UID 管理权限仍需现场验收。
