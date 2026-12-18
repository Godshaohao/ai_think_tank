# Goal Loop V2 — 控制器候选补丁

基于 main 当前 goal_loop.py 的默认 verify-once / legacy-v1 分支设计。新增模块，不覆盖旧入口，不新增 Agent/Skill。Python 3.11+ Linux；不要使用 -O。将 tools/goal_loop_v2 和 tests/test_controller.py 复制到仓库对应目录。先执行 `python3 -m unittest discover -s tests -p test_controller.py -v`。实际执行：`PYTHONPATH=tools python3 -m goal_loop_v2 --workspace /absolute/project --contract /absolute/protected/contract.json --adapter /absolute/trusted/adapter.py`（tcsh 使用 `env PYTHONPATH=tools python3 ...`）。没有真实 adapter 时不能运行生产循环。adapter 是受信任代码，不是沙箱。

## 接入契约
- quiescent(session_ids): 必须确认所有相关写入者（包括后台子孙、外部进程）已停止；空列表也要检查 workspace 是否已有执行者。未知返回 False。
- recorded_input(session_ids): 所有相关会话去重累计的已记录输入，未知返回 None。不能把失败请求或缺失 usage 当零；预算不是精确计费。初始无调用可以返回 0。
- context_advice(chief): Patch04 V2 最新非 stale 建议；UNKNOWN 不继续。不得用旧64K Abort。其他子会话也需由 adapter 监测并汇总风险。
- boundary(state, advice): 已确认静止时保存检查点，必要时原生 compaction，验证结果；不能确认返回 False。当前控制器不自动创建替代 Chief；需要人工协调或后续扩展。
- dispatch(packet): 按 Goal 委派，复用 chief（首次为空）；回执 {chief,children,builders}，children 必须包含全部相关子孙；不能把启动回执当完成。若新子任务在 wait 中产生，adapter 必须内部追踪并在 quiescent / usage 中纳入；生产版建议扩展动态注册接口。
- wait(receipt, remaining_seconds): 等真实后台结束，返回 COMPLETED/RETHINK/BLOCKED；必须执行超时及取消策略，未知返回 BLOCKED。控制器不强杀后台任务。
- completed_builders(receipt): 从宿主事件核对 Builder 真正完成，不接受模型文字自证。

## 状态与安全
独占 flock（共享 HPC 文件系统需验证锁语义），原子 state.json，集中 events.jsonl，验收日志单独保存。批准 Goal、contract、verify_assets 位于 workspace 外并校验 SHA256；这不是 OS 权限隔离，需实际只读授权。每个 workspace 当前只支持一个 Goal run；终态后需人工归档 goal-runtime 再启动新任务。中途崩溃非 READY 状态不自动重派；先核对旧执行者和文件。禁止直接编辑 state.json 伪造完成。人审项 PENDING 不算 PASS，USER_REVIEW 后人工签核流程尚待实现。日志含业务信息，目录应由用户独占，勿上传。可信 adapter 必须保证实际权限、路径、事件完整性，不能依赖提示词。

## 迁移清单
1. 保留旧 tools/goal_loop.py 供单次验收和 V1 兼容；README 明确默认不自动循环。新 V2 使用显式入口。
2. Chief：批准 Goal 后进入 Controller；只做诊断、决策和委派；packet.decision_review 为 true 时复核方案，必要时 Decision Expert。Builder 不改 Goal/验收真值；Verifier 输出逐 AC 证据；不要把后台 receipt 当完成。
3. goal-contract Skill / GOAL.md：稳定 goal_id/version，必须项与人工项，批准范围，验收命令，轮数/时间/累计输入预算。示例 `templates/GOAL_LOOP_V2_CONTRACT.example.json` 需替换真实路径和验收命令后批准。
4. Patch04 V2 仅观测；Patch05/06/07 由 adapter/协调器接入，避免多个 Abort/重试。保留 600K 模型容量，Chief 64K观察/128K压缩建议，Builder 100K观察/160K压缩建议，180K风险复核。旧 32/48/64K 硬规则须同步迁移。
5. 生产接入前核实真实 OpenCode 2.5.0 API、后台子孙发现、事件顺序、模型 usage/cache、原生压缩、恢复及重试；禁止直接启用 legacy-v1-loop 冒充 V2。
6. 合入后更新 SHA256SUMS、VALIDATION_REPORT，运行仓库原有 package/goal loop 测试。此包未修改远端或既有文件。

## 验收边界
已实现独立 AC 命令执行、必需项判断、回归/停滞检测、预算边界检查、状态持久化、后台等待与完成证据接口、风险建议接口、崩溃后拒绝盲目重派。未实现真实 SDK adapter、自动恢复/压缩、人工签核继续、细粒度指标进展、运行中硬预算/超时、跨进程 writer lease、统一 runtime coordinator。预算在轮次边界检查，可能超出；adapter 调用及 verifier 子孙进程的超时清理需生产实现。测试仅 fake adapter，不能证明真实后台行为。状态目录需可信、无符号链接；本实现未做恶意本地文件系统防护。
