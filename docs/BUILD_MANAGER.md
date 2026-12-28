# Rust 并发构建操作指南

适用范围为单机 Linux、同一可信操作者管理的多个会话。已有 Goal Loop、派发和宿主权限继续生效。仅对要并发构建的任务启用。无常驻服务，无自动重试，无数据库迁移。

## 先运行隔离验收

工作站预置 Python 3.11+、Git、Rust、Cargo、rustfmt、Clippy、系统链接器和标准库。运行完整回归还需 Node 22+。工具不会安装依赖。确认本地输出目录的父目录已存在、可写、无项目或 Cargo 配置，具有至少 3 GiB 空间和 5 个可用逻辑核（4 路实验默认 4 job + 1 预留核；仅 3–4 核时可用 `--jobs-matrix 2` 做 2 路 smoke，不代表 4 路 PASS）。当前阶段**不管控内存**，无强制内存准入预算。示例使用新路径，每次运行换一个。

```sh
python3 -B tools/bench_tt_build.py --output /local/tt-proof-01
```

也可运行全套检查并追加一次实验。

```sh
python3 -B tools/run_all_tests.py --cargo-evidence /local/tt-proof-02 --json
```

脚本在指定目录复制 tools/build_probe，在临时项目中创建四个真实 worktree。先执行 fmt、check、clippy 与 test。按共享 target、同源独立槽、独立 worktree 分组，每组分别跑 2/4 进程，每种至少 3 次冷、热对照。保留报告 report.json、私有日志与产物。缺少工具为 BLOCKED，未观察到共享锁等待或独立编译区间无重叠均不能通过。检查 concurrency、checks、samples、changes 与 v2 回执（`evidence_status == VERIFIED`、`acceptance_eligible == true`）。脚本同时比较实际执行文件摘要、编译时常量与磁盘、feature 变化和构建脚本 OUT_DIR，避免用日志里一行 PASS 作为验收。

## 可信操作者一次性配置

在本机私有磁盘预留空间。默认使用 $HOME/.tt-build。如果 home 在 NFS，使用宿主统一指定的本地 TT_BUILD_HOME。所有项目共用同一个管理目录，禁止由模型选择。下面按 32 核、系统及 EDA 预留 8 核、磁盘最低余量 1024 MiB 举例（**不要求内存配额**；旧 `--memory-mib` 仅作可选兼容参数并被忽略）。按实机配置，勿照搬配额。以下命令用 env 前缀，兼容 csh 和 bash。

```sh
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build init --cpu 32 --reserve 8 --disk-mib 1024
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build register --project chip --task parse-a --root /work/chip-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build register --project chip --task parse-b --root /work/chip-b
# 若需追踪 git-ignored 或外部受控输入，可登记操作者批准的声明式清单：
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build register --project chip --task parse-c --root /work/chip-c --inputs-manifest /local/hao/inputs/chip.json
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build inspect --project chip
```

根目录须为 Git 工作树顶层，含常规 Cargo.toml 与 Cargo.lock。同项目须共享 git-common-dir。Task ID 在管理目录内唯一，登记幂等，禁止重绑。项目和任务标识限定 1 至 64 个 ASCII 字母、数字、下划线或连字符，首字符为字母或数字。集成任务另加 `--candidate 完整提交号`，只允许匹配的干净候选。可选 `--inputs-manifest` 指向可信 JSON 清单（`schema_version: 1`、`project_id`、`allowed_external_roots`、`inputs` 支持 `file` / 有上限 `glob` / `artifact_ref` 摘要），仅检查显式声明输入，禁止全盘扫描或越界符号链接。操作者预审构建脚本、测试、宏、工具链、配置和依赖缓存，确保不写入共享源码、固定路径、端口或数据库。依赖未预置时停止，不允许回退在线获取。

授权入口固定 Python、脚本、PATH、HOME、Cargo Home、工具链及管理目录。模型只能选择已授权的任务与有限构建参数，禁止授予自选 shell、环境、init 或 register 的权限。登记时冻结受支持的环境与 Cargo 配置指纹，变化需重新审核并使用新任务登记。管理目录及各子目录须属当前用户、权限 0700，文件默认私有。不得用共享账号作为多租户安全边界。

## 会话执行与查询

```sh
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build claim --task parse-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build run --task parse-a --jobs 4 --timeout 600 -- cargo test -p parser --locked
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build status --task parse-a
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build status --task parse-a --receipt <run_id>
env TT_BUILD_HOME=/local/hao/tt python3 -B tools/tt build reclaim --dry-run
```

- claim 验证并准备稳定槽位，退出时释放临时锁，reserved 为 false。可用相同的双横线传入目标参数。run 在启动时再次原子准入，独立完成环境注入。另一个会话用 parse-b 即可同时运行。无需先 claim。
- 命令仅接受 cargo check、build、test 及 --locked，允许 -p、--workspace、--lib、--release、--features、--no-default-features、--target、--offline。禁止任意 Shell、额外测试命令、配置覆盖或指定输出目录。默认每次申请 1 个 job，排队及运行分别限时 300 秒，Rust 测试线程为 1。旧 `--memory-mib` 可选传入但已弃用且不参与准入（返回 `deprecated_ignored: ["--memory-mib"]`），旧 `registry.json` 中的 `memory_mib` 同样被忽略。
- 同一任务、工作树、兼容工具链与配置复用增量结果。运行环境单次注入 CARGO_TARGET_DIR、CARGO_BUILD_BUILD_DIR 和 TMPDIR。通过 Cargo metadata 核对输出，旧版不回报 build_directory 时，若配置另设 build-dir 则拒绝，否则标注未独立核实。最终以真实 OUT_DIR 和 artifact 实验为准。
- 标准输出仅返回 JSON，`schema_version` 为 `2`，将以下维度显式分离（绝不重写不可变历史回执）：
  - `execution_status`：真实执行记录（`QUEUED`/`RUNNING`/`PASS`/`FAIL`/`BLOCKED`/`UNKNOWN`/`AVAILABLE`/`REGISTERED`）。
  - `candidate_status`：当前候选输入核对（`MATCH`/`STALE`/`UNKNOWN`）；若登记了 `inputs_manifest`，同步检查被忽略生成物、glob 成员增删与 `artifact_ref` 摘要。
  - `evidence_status`：过滤后日志与 `run_id` 的规范路径及 SHA-256 校验（`VERIFIED`/`MISSING`/`MISMATCH`/`UNKNOWN`）。
  - `acceptance_eligible`：仅当 v2 回执、`execution_status=PASS`、`candidate_status=MATCH`、`evidence_status=VERIFIED` 且无输入漂移时为 `true`（仅表示证据完整可引用，不等同 Goal PASS）。旧 v1 回执保留 `recorded_status`，但 `acceptance_eligible=false`。
  - 兼容聚合 `status`：证据缺失/篡改或旧 v1 回执时 fail-safe 返回 `UNKNOWN`，候选变化返回 `STALE`，绝不在证据缺失时返回可用于验收的 `PASS`。
  - `evidence_refs`：结构化列表 `[{"kind":"filtered_log","ref":"...","sha256":"..."}]`。
- 进程退出 0 表示该命令成功，1 为 Cargo 失败，2 为前置或准入阻塞，3 为结果未知。status 本身查询成功返回 0，另读上述状态字段核对构建结果。默认查询 `latest`（含最近一次预检 `BLOCKED` 尝试，避免静默沿用旧状态），传入 `--receipt <run_id>` 可精确定位同一任务的任意历史不可变回执（越界或跨任务均拒绝）。
- 同槽等待为 `slot_busy`。`cpu_budget` 和 `low_disk` 分别对应 CPU 预算与磁盘余量排队。`init` 返回 `host_cpu` 与 `cpu_source`（标注源自 `affinity` 或 `cgroup_v2` 限额）。已移除 `memory_budget` 排队条件。`max_rss_kib` 与 `memory_pressure` 日志标签仅作诊断，不参与准入或自动停止。`reasons` 依据日志区分 `build_lock`、`cache_lock`、`lockfile`、`nested_build_suspected`、`guard` 等。未知信息不推断为 target 锁。不要删除 Cargo.lock、运行中的锁或依赖缓存。
- reclaim 仅支持 --dry-run。ACTIVE 表示内核锁仍被持有，REVIEW 表示有终态可复核，UNKNOWN 需要检查实际进程、工作树和日志。没有自动删除。父进程异常终止时由继承文件描述符的子进程继续持锁，依赖会主动关闭描述符或脱离进程组时需额外隔离。中断后应先对账。

## 回退与证据

停止新请求，查看 inspect、status、reclaim，确认旧 Cargo 及外部进程结束。保留私有管理目录，撤销代码补丁或停止使用入口即可，旧 Runtime、Goal、Wiki 无需恢复。旧构建证据不得复用为新候选的验收结论。日志可能含路径及业务信息，仅供本机复核，外发前须人工脱敏。
