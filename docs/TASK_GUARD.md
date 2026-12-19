# Runtime V2 task guard candidate
基于上一份 Runtime V2 Integration ZIP 的实际 runtime.mjs 接口；当前内网仓库未重新核对。不是独立插件。先提交/备份已有修改，运行 `python3 apply.py /repo` 预检查，再加 `--apply`。锚点不匹配则停止，不强行覆盖。安装非事务性，失败用 Git 检查并恢复。

默认 disabled。tcsh: `setenv THINKTANK_TASK_GUARD_MODE observe`，配合已有 Runtime observe。可信操作者在仓库执行 `node .opencode/plugins/thinktank-runtime/admin.mjs /absolute/workspace bind SESSION TASK`，每个相关会话（包括替代会话）绑定同一逻辑任务 ID。观察实际 V2 execute.before 的 sessionID 是否存在；未知会话记录 UNBOUND。确认后才同时设置 Runtime 和 Task Guard 为 enforce。未绑定的受管工具在 enforce 下拒绝，故必须先完成登记。不要在生产会话直接启用。

三次超限拒绝后，同一任务所有受管工具暂停（包括短 Shell 命令；独立 Read 不受此门控）。第二次仅提示复核；正常小写允许，成功工具不清零。可信操作者核对新拆分计划后运行 `node .../admin.mjs ROOT approve TASK 2 'review evidence'`；plan 必须递增。`progress TASK EVIDENCE` 仅登记外部验证证据，不自动解锁。计数按任务跨会话持久化；不设累计写盘配额。生成字节为受管工具参数累计，不是模型 token 或实际磁盘写入量。命令分类仅启发式。observe 记录候选拒绝，不代表真实拒绝，切换 enforce 前使用新的隔离测试任务。日志锁冲突或残留锁需人工核对，无自动删除。共享 HPC 锁语义需验证。状态文件未 fsync，非抗崩溃数据库。

安全边界：操作者 CLI 与 Agent 同 UID 时不是权限隔离，Agent 不得调用 admin 或修改 ledger，生产须用独立权限服务；未实现自动可信 task ID 绑定、自动 Chief 派发、Goal Loop 状态桥、模型输入统计、运行中硬熔断、真正的语义绕过识别。第三次阻止受管工具不等于停止模型生成。原有 Goal Loop 累计 token 预算保留。不能声称防止所有 Shell 间接写入。真实 V2 宿主未测试。

测试：`node tests/test-task-guard.mjs`、`node tests/test-runtime-v2.mjs`，再运行原有 package、goal loop、SHA 校验。实际宿主必须验证 sessionID、跨工具拒绝、重启/新会话绑定、并行任务、短脚本大产物、重新规划及权限隔离。未验证前保持 observe。回退 unsetenv THINKTANK_TASK_GUARD_MODE，重启；保留 ledger 供审计。
