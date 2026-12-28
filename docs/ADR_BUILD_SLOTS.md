# ADR 001　先隔离本机 Cargo 输出（2026-12-27 按 v1.1 修订）

目标是让同机并行任务的增量成果可复用，避免新的全局运行锁。沿用 Python 标准库工具链，显式启用本机 Linux 构建包装器。只有管理员登记的项目、worktree 和任务可被选择。构建登记只负责路径与资源，不能认领业务任务。Goal V2 仍负责验收。身份、派发、重试和 Wiki 权威不变。

本机私有目录保存 v1 登记表与 v2 运行回执。短时文件锁保护准入，共享预算下按槽互斥，**当前阶段不管控内存**（仅保留构建槽、CPU jobs 预算、磁盘下限与进程监督；旧 `--memory-mib` 仅兼容忽略，`max_rss_kib` 仅作非强制诊断）。运行时不持有准入锁。查询时分离 `execution_status`、`candidate_status`、`evidence_status` 与 `acceptance_eligible`，支持 `--receipt` 精确回执查询及可选声明式 `--inputs-manifest` 覆盖显式指定的忽略/外部输入，避免全盘扫描。编译产物与 Git 源码隔离，Cargo Home 只复用预置依赖。构建脚本和测试具有当前用户权限，须先审核并在受控账户执行。同 UID 任意 shell 不属于强隔离范围。

升级兼容旧 v1 `registry.json` 与旧回执（旧 v1 回执保留 `recorded_status` 但 `acceptance_eligible=false`）。回退先停新请求，核实在途进程结束，保留目录及日志，撤回相关提交即可。不可凭会话消失强删锁或输出。部署后先完成同机真实 Cargo 双路和四路试验，才能开始 Rust 状态投影。没有通过验证的宿主不启用严格模式。
