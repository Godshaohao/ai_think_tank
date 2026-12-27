# P0.0 基线审计 · 2026-12-27

GitHub main 为 b3c65240a372284ea48edfd2415db29ae79e2e5a。按远端目录和文件内容重建独立工作副本，git write-tree 与上游均为 68c5ee07b37591ff003127ce18c5360f239c8edb。未引入旧补丁或覆盖已有目录。以下为实施前实际记录。

- git status --short 为空。git rev-parse HEAD 为 3daec523ca1cfbadb4f5d37e297dc6152a15978a（本地快照提交，非上游提交）。git branch -vv 显示 implementation 与本地 main 同点，无 upstream。git worktree list --porcelain 仅一个 impl，HEAD 同上，branch refs/heads/implementation。
- uname -srm 为 Linux 6.18.64 x86_64。df -Th . 为 ext4 20 GiB，可用约 19 GiB。nproc 为 9，/proc/meminfo 总量 10206448 KiB。未发现 cgroup v2 根配额文件。Python 3.12.16，Node 24.24.0，Git 2.56.1。
- rustc --version、cargo --version、opencode --version 均不可用，未找到 sccache、用户 ~/.cargo、Rust 构建日志、Phase 0 ZIP、真实宿主 GUI/SDK 或其 MCP/Hook 实测资料。构建锁原因与本机实测均 UNKNOWN。仓库仅 _build/transport_adapter/rust_transcoder 有 Cargo.toml 和 Cargo.lock，属于 WASM 适配器。
- python3 -B tools/run_all_tests.py --json 返回 34/34，逐项退出码见 docs/evidence/baseline.json。静态包检查实测 14 个 Agent、37 个 Skill。宿主行为仅有离线测试，不采用文档里的宿主版本或外部实验数字替代验收。

## 权威记录和边界

|代码|现有权威、读写、互斥与异常|
|---|---|
|tools/goal_loop_v2/controller.py|读已批准的 version 和 plan_version，写 .thinktank/goal-runtime 下 state.json、last_verify.json、events.jsonl，verify 用非阻塞 flock、seq 与原子替换。status 旁读 Guard。竞争或无效契约不能当作完成。|
|.opencode/plugins/thinktank-runtime/index.ts、runtime.mjs|唯一入口，读 policy.json，按宿主版本和策略初始化。私有目录 .thinktank/runtime-v2，权限或符号链接不合规报错。默认关闭严格持久控制，宿主 Hook 是否可用待现场核对。|
|task-guard.mjs、ownership.mjs、admin.mjs|task-guard.json v2，含 plan_version、owner_sessions，兼容 v1。守卫与可信管理入口协调写，mkdir 锁和原子替换。锁竞争、损坏或旧 owner 未停止需人工对账。|
|dispatch.mjs、recovery-executor.mjs|dispatch-state.json v1 和 events.jsonl 属于 Runtime，与 Goal 事件不同。派发互斥不等同跨主机事务。恢复桥按 recoveryId 写 v2 记录，依赖已验证宿主与计划，未知回执禁止重派。|
|.opencode/skills/llm-wiki-engineering/scripts|scan_sources、lint_wiki、publish_wiki、query_wiki 管理来源、变更验证、版本发布和查询。候选需审批，运行事件无晋升权。发布并发未在真实宿主测量。|

## 阶段地图

P0.0 冻结上述入口和回归。P0.1 在 tools 下添加独立构建入口及受控工作站试验，Builder 按需调用。P0.2 通过后续 Rust 只读投影接入上述两个事件源。P0.3 涉及现有 Guard 和派发写权转移，须另行停写、核账及回退验证。P1.0 再接单一插件的宿主适配和邮箱，P1.1 对接 context 与 recovery，P1.2 对接现有 Wiki 候选。P2.0 派生可重建索引，P2.1 真实规模验收。P0.2 起为计划，未启用。
