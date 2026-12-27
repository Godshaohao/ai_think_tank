# 智囊团并行构建实施报告 · 2026-12-27

上游 main 为 b3c65240a372284ea48edfd2415db29ae79e2e5a。交付范围为 P0.0 审计和 P0.1 可试用的构建管理器。P0.1 真实验收 BLOCKED。未推送，未运行生产任务。

## 修改和使用

1. 先读 [基线](BASELINE_AUDIT.md) 和 [设计决定](docs/ADR_BUILD_SLOTS.md)。保留 14 个角色、37 个 Skill 和唯一插件。未变更两位协调角色已有派发权限、Task Guard 默认值、Goal 验收契约、Wiki、WASM 或历史工具调用处理。
2. [操作和回退](docs/BUILD_MANAGER.md) 覆盖安装条件、可信登记、诊断、命令、JSON、证据和清理边界。工具入口为 tools/tt。tools/tt_build 下 project.py 核对 Git、配置、工具链与输出，state.py 管理私有登记和共享预算，runner.py 监督子进程并生成凭据。Builder 仅对已启用的项目按需使用。
3. [受控实验](tools/bench_tt_build.py) 使用 [零第三方依赖的 Rust 测试工作区](tools/build_probe/Cargo.toml)。tests/test_tt_build.py 覆盖本地真实文件系统和受控子进程。tools/run_all_tests.py 默认只加进程测试，显式指定 --cargo-evidence 才执行工作站实验。CI 仅使用预装工具检查 Rust 样例，缺组件发出警告。CI 绿灯不等于真实并行验收。
4. [验收矩阵](docs/evidence/acceptance.json) 包含 AC-001 至 AC-034，记录被测代码提交、命令、限制和证据摘要。变更按审计、实现、CI、交付整理分提交。发布使用 Git 跟踪文件与 SHA256SUMS.txt，未改写 project_bundle 内的历史归档。

## 阶段判定

|阶段|结果|证据和边界|
|---|---|---|
|P0.0|PASS|已核对 Git 树，记录现有写者、基线和未知项|
|P0.1|BLOCKED|实现及进程替身回归已交付，缺预置 Rust 与 Cargo。没有真实并行或提速结论|
|P0.2 至 P2.1|NOT_TESTED|按规范第 11 节保留阶段门槛，未实施新的跨会话服务、消息、恢复和索引|

解除 P0.1 阻塞需在已预置工具链的隔离工作站运行构建实验，复核共享目录确有等待、2/4 路独立编译区间真实重叠、产物及候选正确、无越权与配额异常。随后才能进入 Rust 只读投影。详见 [已知限制](KNOWN_LIMITATIONS.md)。
