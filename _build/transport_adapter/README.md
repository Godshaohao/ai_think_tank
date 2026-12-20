# ThinkTank In-Process HTTP Transport Adapter（P2.5 可靠性收敛 + 生产灰度集成版）

本目录 `_build/transport_adapter/` 为研发、基准测试与 Rust WASM 构建源目录；经过 P2.5 收敛后的运行时模块已同步集成至单一生产插件入口 `.opencode/plugins/thinktank-runtime/transport/`（**生产默认关闭 `THINKTANK_TRANSPORT_ENABLED=0`**，不新增独立插件，不删 `tools/tool_stream_proxy/`，维持 13 Agent / 37 Skill）。

**设计原则**：协议严格、格式兼容、请求隔离、任务调度自由。本层只负责 HTTP/SSE 协议转换、请求级隔离与流完整性，绝不接管 Agent 调度、任务归属、Goal 状态或独立网络重试。

## 核心架构（P2.5 收敛要点）

- **Rust 核心引擎（零依赖 WASM）**：[`rust_transcoder/`](rust_transcoder/)（`edition = "2024"`、`std` 零外部 crate）编译为 67 KB [`codecs/dsml_transcoder.wasm`](codecs/dsml_transcoder.wasm)（`wasm32-unknown-unknown`），零 glibc/N-API 依赖，在 OpenCode（Bun）与 Node.js 中同步直调，零子进程 IPC 开销。同时保留 100% 语义等价的纯 JS 引擎（`THINKTANK_TRANSPORT_ENGINE=js`，完全不加载 WASM）用于差异测试与应急回退。
- **严格上游结束契约（P2.5 P0-1）**：默认 `sse_end_contract: "stop_and_done"`（支持配置 `done_only`），严格要求干净 `finish_reason: "stop"` + 上游 `[DONE]` 才释放延迟闭合符 `}`；`stop` 无 `[DONE]`、`[DONE]` 缺失 `finish_reason`、未知结束原因、`length`、`content_filter` 与用户取消均释放 0 个 `}`。同时保留 V4.1 空格兼容与干净 `stop + [DONE]` 下所有内部 `</parameter>`/`</invoke>` 均闭合时省略外层 `</｜DSML｜ calls>` 的安全放行。
- **WASM Handle 统一生命周期（P2.5 P0-2）**：`transcoder.dispose()` 注册入 `RequestContext.registerDisposer()` 并绑定 `AbortSignal` 与插件卸载清理；无论正常完成、上游异常、取消、孤儿超时，终止后 `activeCount = registeredSlots = hostReqIds = wasmHandles = 0`。
- **三级独立开关与防双重转换（P2.5）**：
  - 全局开关 `THINKTANK_TRANSPORT_ENABLED`（生产默认 `0`；关闭时零 WASM 加载、零 Hook 注册、零 Prompt 注入）；
  - 引擎开关 `THINKTANK_TRANSPORT_ENGINE=rust|js`；
  - 模式/模型白名单 `THINKTANK_TRANSPORT_STREAMING_MODE=incremental|buffered`，非目标及未知模型默认 `native`；
  - 禁止与 `THINKTANK_TOOL_STREAM_PROXY=1` 同时开启（启动即报 `TRANSPORT_PROXY_CONFLICT`），并用进程级 `WeakSet` 防止误留旧独立插件时重复改写。
- **三代官方 DSML 方言统一**：完整支持 V3.2（`<｜DSML｜function_calls>`）、V4（`<｜DSML｜tool_calls>`）与 **V4.1 前导空格（`<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`）**；对 `dsv4.1-flash-1017-nx14` 自动选用 `v41` 方言。
- **延迟 JSON 闭合（Deferred JSON Close）**：识别 `<｜DSML｜ invoke name="...">` 即刻下发 `tool_start`，`string="true"` 参数内容实时增量转义下发 `delta.tool_calls[].function.arguments`（解析器尾部驻留缓冲 `<= 20 B`）；单个 `</｜DSML｜ invoke>` 结束时暂缓 `}`，待上游完整校验通过后统一释放。

## 模块结构

```text
_build/transport_adapter/         # 研发/测试/Rust 构建源（同步至 .opencode/plugins/thinktank-runtime/transport/）
├── index.mjs / index.ts          # 隔离实验入口（生产不使用，生产走 thinktank-runtime/index.ts）
├── adapter.mjs                   # 三级开关、配置校验冻结、Profile 路由、并发关联、生命周期/Disposer、HTTP 422、定向 retry 守卫
├── request.mjs                   # 严格 Tool Schema 提取、tool_choice 校验、V3.2/V4/V4.1 方言选择
├── history.mjs                   # 并行工具结果按调用 ID 重排（sortToolResultsByCallOrder）、[UNTRUSTED_TOOL_OUTPUT] 防注入边界、末条前导 system/developer 注入
├── response.mjs                  # 增量（Rust WASM + 延迟闭合）与缓冲双模流式管线、classifyUpstreamEnding 严格结束契约与 Usage 保留
├── sse.mjs                       # 严格 UTF-8 增量 SSE 解析 + 单事件缓冲上限
├── telemetry.mjs                 # 多进程 PID 隔离异步遥测队列、区分 parser_peak_buffered_bytes / emitted_arg_json_bytes / wasm_handles_active
├── validation.mjs                # 轻量传输层结构预校验（Boolean Schema/工具白名单/必填/顶层类型/标量强转；复杂 JSON Schema 交由 OpenCode 原生执行器）
├── codecs/
│   ├── registry.mjs              # 单请求 Codec 工厂（避开 index.mjs 插件入口扫描冲突）
│   ├── dsml.mjs                  # V3.2/V4/V4.1 提示/历史/统一解析入口
│   ├── dsml-transcoder.mjs       # Rust WASM 桥接（含 isWasmLoaded / getActiveWasmHandles）+ JS 差异测试等价实现
│   ├── dsml_transcoder.wasm      # 编译自 rust_transcoder/ 的 67 KB 零依赖 WASM 模块
│   ├── scanner.mjs               # Protocol-First / Markdown-Outside-Only 扫描器
│   └── sentinel.mjs              # 固定/随机 Sentinel 备用 Codec
├── rust_transcoder/              # Rust Edition 2024 零依赖核心源码（cargo test + wasm32-unknown-unknown）
├── bench_protocols.py            # 真模型 DSML Unicode 探针 + 6×5 协议选型脚本
├── P2_3A_RESEARCH_REPORT.md      # 开源实现调研报告
├── VALIDATION_REPORT.md          # 5 态验收报告
└── tests/
    ├── test-codecs.mjs           # Rust-WASM vs JS 差异测试、V3.2/V4/V4.1、延迟闭合、SSE 完整性、历史重排
    ├── test-reliability.mjs      # 并发隔离、冲突/孤儿/取消/HTTP 422/retry 守卫/PID 遥测
    ├── test-perf.mjs             # 32K/100K/200K 上下文性能与内存基准
    └── test_opencode_264_host.py # OpenCode 2.6.4 + Mock 端到端宿主测试（9 组）
```

## 生产灰度开关命令（`tcsh` / `csh`，重启 OpenCode 生效）

```tcsh
# 1. 开启（默认 Rust WASM 增量模式，仅匹配 dsv4.1-flash-1017-nx14；请勿同时设 THINKTANK_TOOL_STREAM_PROXY=1）
setenv THINKTANK_TRANSPORT_ENABLED 1

# 2. 一键关闭（恢复原生调用链，零 WASM 加载，零 Hook 注册）
setenv THINKTANK_TRANSPORT_ENABLED 0

# 3. 应急回退纯 JS 增量引擎（不加载 WASM）
setenv THINKTANK_TRANSPORT_ENGINE js

# 4. 应急回退完整缓冲模式
setenv THINKTANK_TRANSPORT_STREAMING_MODE buffered

# 可选：开启 PID 隔离遥测
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p25_{pid}.jsonl
```

## 本地构建与回归命令

```bash
# 重新编译 Rust WASM（需要 rustup target add wasm32-unknown-unknown）
cargo test --manifest-path _build/transport_adapter/rust_transcoder/Cargo.toml
cargo build --release --target wasm32-unknown-unknown --manifest-path _build/transport_adapter/rust_transcoder/Cargo.toml
cp _build/transport_adapter/rust_transcoder/target/wasm32-unknown-unknown/release/dsml_transcoder_core.wasm _build/transport_adapter/codecs/dsml_transcoder.wasm

# 全量离线与本地宿主回归
node _build/transport_adapter/tests/test-codecs.mjs
node _build/transport_adapter/tests/test-reliability.mjs
node _build/transport_adapter/tests/test-perf.mjs
python3 -B -m unittest -v _build/transport_adapter/tests/test_opencode_264_host.py
```
