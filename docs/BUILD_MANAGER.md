# Rust 并发构建操作指南

适用范围为单机 Linux、同一可信操作者管理的多个会话。已有 Goal Loop、派发和宿主权限继续生效。仅对要并发构建的任务启用。无常驻服务，无自动重试，无数据库迁移。

## 先运行隔离验收

工作站预置 Python 3.11+、Git、Rust、Cargo、rustfmt、Clippy、系统链接器和标准库。运行完整回归还需 Node 22+。工具不会安装依赖。确认本地输出目录的父目录已存在、可写、无项目或 Cargo 配置，具有至少 3 GiB 空间、5 个可用逻辑核和 2 GiB 内存预算。示例使用新路径，每次运行换一个。

```sh
python3 -B tools/bench_tt_build.py --output /local/tt-proof-01
```

也可运行全套检查并追加一次实验。

```sh
python3 -B tools/run_all_tests.py --cargo-evidence /local/tt-proof-02 --json
```

脚本在指定目录复制 tools/build_probe，在临时项目中创建四个真实 worktree。先执行 fmt、check、clippy 与 test。按共享 target、同源独立槽、独立 worktree 分组，每组分别跑 2/4 进程，每种至少 3 次冷、热对照。保留报告 report.json、私有日志与产物。缺少工具为 BLOCKED，未观察到共享锁等待或独立编译区间无重叠均不能通过。检查 concurrency、checks、samples 和 changes。脚本同时比较实际执行文件摘要、编译时常量与磁盘、feature 变化和构建脚本 OUT_DIR，避免用日志里一行 PASS 作为验收。

## 可信操作者一次性配置

在本机私有磁盘预留空间。默认使用 $HOME/.tt-build。如果 home 在 NFS，使用宿主统一指定的本地 TT_BUILD_HOME。所有项目共用同一个管理目录，禁止由模型选择。下面按 8 核、系统及 EDA 预留 4 核、构建预算 4096 MiB、磁盘最低余量 1024 MiB 举例。按实机配置，勿照搬配额。以下命令用 env 前缀，兼容 csh 和 bash。

```sh
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build init --cpu 8 --reserve 4 --memory-mib 4096 --disk-mib 1024
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build register --project chip --task parse-a --root /work/chip-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build register --project chip --task parse-b --root /work/chip-b
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build inspect --project chip
```

根目录须为 Git 工作树顶层，含常规 Cargo.toml 与 Cargo.lock。同项目须共享 git-common-dir。Task ID 在管理目录内唯一，登记幂等，禁止重绑。项目和任务标识限定 1 至 64 个 ASCII 字母、数字、下划线或连字符，首字符为字母或数字。集成任务另加 `--candidate 完整提交号`，只允许匹配的干净候选。操作者预审构建脚本、测试、宏、工具链、配置和依赖缓存，确保不写入共享源码、固定路径、端口或数据库。依赖未预置时停止，不允许回退在线获取。

授权入口固定 Python、脚本、PATH、HOME、Cargo Home、工具链及管理目录。模型只能选择已授权的任务与有限构建参数，禁止授予自选 shell、环境、init 或 register 的权限。登记时冻结受支持的环境与 Cargo 配置指纹，变化需重新审核并使用新任务登记。管理目录及各子目录须属当前用户、权限 0700，文件默认私有。不得用共享账号作为多租户安全边界。

## 会话执行与查询

```sh
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build claim --task parse-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build run --task parse-a --jobs 2 --memory-mib 2048 --timeout 600 -- cargo test -p parser --locked
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build status --task parse-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build reclaim --dry-run
```

- claim 验证并准备稳定槽位，退出时释放临时锁，reserved 为 false。可用相同的双横线传入目标参数。run 在启动时再次原子准入，独立完成环境注入。另一个会话用 parse-b 即可同时运行。无需先 claim。
- 命令仅接受 cargo check、build、test 及 --locked，允许 -p、--workspace、--lib、--release、--features、--no-default-features、--target、--offline。禁止任意 Shell、额外测试命令、配置覆盖或指定输出目录。默认每次申请 1 个 job、1024 MiB，排队及运行分别限时 300 秒，Rust 测试线程为 1。
- 同一任务、工作树、兼容工具链与配置复用增量结果。运行环境单次注入 CARGO_TARGET_DIR、CARGO_BUILD_BUILD_DIR 和 TMPDIR。通过 Cargo metadata 核对输出，旧版不回报 build_directory 时，若配置另设 build-dir 则拒绝，否则标注未独立核实。最终以真实 OUT_DIR 和 artifact 实验为准。
- 标准输出仅返回 JSON。schema_version 为 1，receipt_id 对应 runs 下的运行记录，evidence_refs 指向本机过滤后的日志。进程退出 0 表示该命令成功，1 为 Cargo 失败，2 为前置或准入阻塞，3 为结果未知。status 本身查询成功返回 0，另读 status 字段核对构建结果。只查询最后进入排队的 run，早期参数或预检失败直接看本次返回。旧 PASS 经指纹复核可能变为 STALE 或 UNKNOWN，原回执保留。
- 同槽等待为 slot_busy。cpu_budget、memory_budget 和 low_disk 分别对应资源排队。reasons 依据日志区分 build_lock、cache_lock、lockfile、nested_build_suspected、guard 等。未知信息不推断为 target 锁。不要删除 Cargo.lock、运行中的锁或依赖缓存。
- reclaim 仅支持 --dry-run。ACTIVE 表示内核锁仍被持有，REVIEW 表示有终态可复核，UNKNOWN 需要检查实际进程、工作树和日志。没有自动删除。父进程异常终止时由继承文件描述符的子进程继续持锁，依赖会主动关闭描述符或脱离进程组时需额外隔离。中断后应先对账。

## 回退与证据

停止新请求，查看 inspect、status、reclaim，确认旧 Cargo 及外部进程结束。保留私有管理目录，撤销代码补丁或停止使用入口即可，旧 Runtime、Goal、Wiki 无需恢复。旧构建证据不得复用为新候选的验收结论。日志可能含路径及业务信息，仅供本机复核，外发前须人工脱敏。
