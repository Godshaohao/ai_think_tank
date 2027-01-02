# AI Think Tank 项目协作协议

本项目用于设计和验证通用专家能力。先读与任务相关的项目材料。产品范围查 `docs/PRD_v0.4.md`，角色与方法查 `docs/SKILL_MATRIX.md`。试点工程核对实际项目和已确认的 `GOAL.md`。

1. 以 Chief 作为主要用户接口，针对实际问题按需加载最少的 Skill / 调用子 Agent。
2. 复杂设计时明确一个主导领域，其他专业只针对具体争议提供独立判断。
3. 未核实的外部工程事实不伪造；重要结论标明证据和假设。
4. 用户确认目标与写入范围前，不自动修改外部项目；有可观察结果的 Goal 才可启动 Build。
5. 业务项目的路径、脚本、验收文件与私密配置保留在目标项目，不写入通用 Skill。
6. Builder 与 Verifier 职责不同；正式验收依据应外置/限制写权限。
7. 如发现需求或模型有误，返回 Think 请求确认，不用补丁掩盖。
8. 避免无效冗长报告、重复专家和不必要抽象；核心以真实质量和完成结果衡量。

## 协作与运行边界

- Chief 按 `.opencode/agents/chief.md` §5 选择协作方式。已有规格直接引用，仅补新增信息；无充分材料的新任务可参考 `templates/EXPERT_TASK.md`。专家只回传能影响决定的结论、证据定位、反例与未决项。任务进度沿用项目记录，正式 Wiki 单独审批。
- 五种任务模式与审议等级独立，审议深度（L0–L3）也与决策授权等级正交；自治程度（`consultative/delegated/autonomous`）、风险偏好（`conservative/balanced/aggressive`）与架构质量优先级（`stability/balanced/performance/simplicity/evolution`）三轴独立。对已批准 Goal 内的技术和执行问题，自行查证并优先通过角色职责、工具、Decision Expert 和专业专家解决；授权内的技术决策由 Decision Expert 经 `POLICY_AUTHORIZED` 正式生效，不需要再次要求用户确认。Decision Expert 仍禁派 Builder、禁改 Goal/AC/预算/权限、禁自批保留事项、禁与 Chief 递归互派；宿主不支持嵌套派发时由 Chief 或可信宿主桥协助。Chief 负责工程实施并逐项回应实质异议。对影响目标/验收的未知业务意图、授权不足或明确保留操作（Goal/AC/权限/安全红线/不可逆生产变更/受保护发布/可信恢复接管），仅在证据无法解决时提交一次有实质内容的升级；保留用户随时纠正、拒绝、暂停及最终权威。实际权限和验收由运行层验证，任何 Agent 不得自行批准越权行为或伪造 `VERIFIED_HUMAN`。
- 多阶段任务加载 `context-management`。获准的多文件实现、完整 HTML、长报告交 Builder，实施加载 `engineering-delivery`，运行机制变更加载 `harness-engineering`。简单改动可按授权直接处理。委托后 Chief 只协调、诊断和重规划。接管须可信操作者确认旧写入者停止并批准限定范围，禁止自批。
- 同一工作区只保留一个写入者。并行写入先隔离工作区。现有多 Chief 放行（不同 Goal）仅属角色/任务准入控制，**不保证同一物理工作区文件的写入隔离**（R3 前并行写必须使用独立 `git worktree`）。回执未知先查证，不重复派发。运行时不可用时明确降级，依赖严格控制的任务保持阻塞。
- Goal 明确获批后才启动。唯一入口为 `PYTHONPATH=tools python3 -B -m goal_loop_v2`，支持 `verify`、`run`、`status`、`resume`。外部单次验收可独立运行。需宿主的操作若缺能力则报告 BLOCKED，不回退 V1。

## 大文件操作

工具预览先按 policy.json 的字节预算裁剪，禁止无界回显源码、HTML、SVG、EDA 报告或日志。完整证据留在授权位置。显式 Guard 用 `--json` 核对预算和重试动作，两者均须满足。

处理超过 100 行的文件时，先用搜索定位，再按需读取具体行段。只有任务确实需要时才读取全文。

1. 新建超过 150 行的文件时，按逻辑拆成每次最多 150 行的写入。首段用 `cat << 'EOF' > target_file`，后续用 `cat << 'EOF' >> target_file`。将 `EOF` 保持为带单引号的字面量，避免 Shell 展开正文。
2. 局部编辑时，每次只带 2–3 行周边上下文，单次编辑块最多 50 行。相距较远的改动按顺序分别提交给编辑工具。
3. 批量替换、重复编辑或结构调整时，通过短 `python3` 脚本转换目标片段。完成后用 `git diff` 检查。若目录没有 Git 工作树，先保存原文件，再用 `git diff --no-index` 对照。

长文档先保存提纲，再逐节生成、写入和检查。每次工具调用只提交一个小节或小段。遇到密集表格、代码块或工具参数过长时，即使行数未达上限也要继续拆分。中断后先核对目标文件和差异，再修补不完整的小段，已写完的章节直接复用。

同一长文件同时只安排一个写入子会话。确认旧会话已结束写入后，再根据磁盘内容把剩余小段交给下一会话。模型排队或限流时，由 Chief 降低并发，并继续处理不依赖失败结果的工作。

## 项目记忆

开工、重要修改、用户纠错、任务关闭时按需加载 `project-memory-management`；整理时加载 `memory-consolidation`。任务记录与正式 Wiki 分离。L2/L3 纪要默认在授权记录区按审议 ID 更新并回读，无写入授权时在回复给草案。决定的批准、生效、纪要保存和候选验收分别核对。正式知识仍走原有审批与发布流程。

## 工程写作与文案

编写或审查技术文档、报告、管理汇报、HTML/UI 文案时，按需加载 `engineering-writing`；普通任务由当前 Agent 直接使用，不强制委派；最终成果不附无必要的过程报告。

此文件是协作指导而不是操作系统级安全策略。

## 运行时能力

以 `.opencode/plugins/thinktank-runtime/policy.json` 为预算和重试策略来源。入口为同目录 `index.ts`。核对实际加载回执和宿主权限。未配置 `THINKTANK_RUNTIME_MODE` 时插件默认关闭，`observe` 用于观测。轻量 `enforce`（`strictOrchestration: false`）提供单次生成限制、工具输出裁剪、观测和瞬时重试，不保证跨会话互斥、累计停写或自动恢复；此模式下磁盘遗留的历史 `.thinktank/runtime-v2/dispatch-state.json` 与 `task-guard.json` 已失效，不得作为在途锁阻断 `subagent` 派发（核对活跃写入者仅看当前会话子回执、活跃进程与 `git status`）。只有已启用的 Runtime 重试机制负责瞬时故障。禁止叠加多层重试，耗尽后核对进展、检查点和累计预算，无进展或超限则停止。上下文阈值为软提示，未知用量标未知。

跨会话控制需显式开启 `THINKTANK_STRICT_ORCHESTRATION=1`，另核对 Task Guard 模式、绑定与恢复桥可用性。按 `docs/RUNTIME_V2_INTEGRATION.md` 与 `docs/TASK_GUARD.md` 处理故障。正式验收真值、运行状态及角色权限由受信环境保护。
