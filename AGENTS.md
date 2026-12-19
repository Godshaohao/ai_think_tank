# AI Think Tank 项目协作协议

本项目用于设计和验证通用专家能力。开始时先阅读 `docs/PRD_v0.4.md` 与 `docs/SKILL_MATRIX.md`；如果是试点工程，额外读取项目的真实材料和 `GOAL.md`。

1. 以 Chief 作为主要用户接口，针对实际问题按需加载最少的 Skill / 调用子 Agent。
2. 复杂设计时明确一个主导领域，其他专业只针对具体争议提供独立判断。
3. 未核实的外部工程事实不伪造；重要结论标明证据和假设。
4. 用户确认目标与写入范围前，不自动修改外部项目；有可观察结果的 Goal 才可启动 Build。
5. 业务项目的路径、脚本、验收文件与私密配置保留在目标项目，不写入通用 Skill。
6. Builder 与 Verifier 职责不同；正式验收依据应外置/限制写权限。
7. 如发现需求或模型有误，返回 Think 请求确认，不用补丁掩盖。
8. 避免无效冗长报告、重复专家和不必要抽象；核心以真实质量和完成结果衡量。

## 运行规则（所有 Agent）

- 已授权的多文件实现、完整 HTML、长报告由 Chief 委派 Builder；简单修改可直接执行。已委托的工程任务由任务账本登记所有者。Builder 不可用时保留原所有权，进入 V2 恢复或报告 BLOCKED。Chief 只维护协调资料、只读诊断、拆分与重规划。接管须由可信操作者独立批准并限定路径，Chief 无权自批。
- 多阶段任务开始前加载 context-management；实施者加载 engineering-delivery；运行机制变更加载 harness-engineering。重大路线冲突才调用 Decision Expert。
- 工具输出先限字节再进入模型；完整证据留在授权目录。禁止无界回显 HTML、SVG、EDA 报告或日志。普通 Shell 预览 4096 字节，Read 8192 字节。显式 Guard 使用 --json 获取独立预算与重试动作；两者均须满足。插件启用与部署见 docs/RUNTIME_V2_INTEGRATION.md。
- 以 .opencode/plugins/thinktank-runtime/policy.json 为唯一运行策略：Chief 64K 观察、100K 检查点、128K 压缩建议；Builder 100K/128K/160K；180K 风险复核。均非自动 Abort。无 token 观测时使用保守的阶段边界，不声称精确预算。
- 瞬时网络故障（504/503/ECONNRESET/429）由 Runtime V2 Retry Hook 统一控权（最多 4 次额外重试、初始 5s 指数退避+抖动、429 遵循 Retry-After），认证/策略拒绝/上下文超限不进网络重试；严禁 SDK/宿主/Adapter/Goal Loop 各自重试相乘。委托断线后先查真实子会话状态（未创建才重派、已创建则跟踪该原子会话、不确定则暂停 `DISPATCH_UNKNOWN`），重试耗尽转入检查点 Session Recovery 并受累计耗时/Token/恢复次数与进展约束，不得无限重试。关键事件脱敏持久化至 `.thinktank/runtime-v2/events.jsonl`。
- 任务状态与 Wiki 分离；只向主控返回结论、证据路径和未决项。运行控制未安装或不可用时明确降级。
- 唯一 Goal 入口为 `PYTHONPATH=tools python3 -B -m goal_loop_v2`（`verify` / `run` / `status` / `resume`）；旧版 Goal Loop V1 已彻底退役，宿主不可用时明确 `BLOCKED`，绝不回退 V1。详见 `docs/GOAL_LOOP_V2.md`。

## 大文件操作

处理超过 100 行的文件时，先用搜索定位，再按需读取具体行段。只有任务确实需要时才读取全文。

1. 新建超过 150 行的文件时，按逻辑拆成每次最多 150 行的写入。首段用 `cat << 'EOF' > target_file`，后续用 `cat << 'EOF' >> target_file`。将 `EOF` 保持为带单引号的字面量，避免 Shell 展开正文。
2. 局部编辑时，每次只带 2–3 行周边上下文，单次编辑块最多 50 行。相距较远的改动按顺序分别提交给编辑工具。
3. 批量替换、重复编辑或结构调整时，通过短 `python3` 脚本转换目标片段。完成后用 `git diff` 检查。若目录没有 Git 工作树，先保存原文件，再用 `git diff --no-index` 对照。

长文档先保存提纲，再逐节生成、写入和检查。每次工具调用只提交一个小节或小段。遇到密集表格、代码块或工具参数过长时，即使行数未达上限也要继续拆分。中断后先核对目标文件和差异，再修补不完整的小段，已写完的章节直接复用。

同一长文件同时只安排一个写入子会话。确认旧会话已结束写入后，再根据磁盘内容把剩余小段交给下一会话。模型排队或限流时，由 Chief 降低并发，并继续处理不依赖失败结果的工作。

## 项目记忆

开工、重要修改、用户纠错、任务关闭时按需加载 `project-memory-management`；整理时加载 `memory-consolidation`。任务记录与正式 Wiki 分离，禁止直接追加任务流水到 Page。正式知识仍走原有审批与发布流程。

## 工程写作与文案

编写或审查技术文档、报告、管理汇报、HTML/UI 文案时，按需加载 `engineering-writing`；普通任务由当前 Agent 直接使用，不强制委派；最终成果不附无必要的过程报告。

此文件是协作指导而不是操作系统级安全策略。


### 跨工具生成预算
Task Guard 默认 `unbound_policy: "auto_session"`（普通交互会话自动登记独立任务，不因未绑定拦短命令；严格任务按需启用 `reject` 并在派发前预绑定）。区分 Goal ID、Task ID、Session ID 与 Plan Version：父子共享 Goal，独立 Builder/Verifier 各自独立 Task ID。保留参数预算、不设累计写盘配额；跨工具拒绝依次为 `SPLIT_REQUIRED` → `REVIEW_REQUIRED` → `REPLAN_REQUIRED`，暂停写入但不阻断 Chief、独立 Verifier、其他 Builder 或只读诊断，且与 `UNBOUND`、`STATE_UNAVAILABLE`、`PROVIDER_TRANSPORT_ERROR` 严格分离。无关成功、换工具、重启或同任务换 Session 不清零；模型不得自改状态文件，恢复须经可信 `admin.mjs approve`。详见 `docs/TASK_GUARD.md`。
