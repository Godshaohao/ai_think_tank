# ThinkTank In-Process HTTP Transport Adapter（P2.4 Rust WASM 增量解析 + 延迟闭合隔离版）

严格隔离于 `_build/transport_adapter/`：不合并至生产 `.opencode/plugins/thinktank-runtime/`、不改全局 OpenCode 配置、不删 `tools/tool_stream_proxy/`、不新增 Agent/Skill 或任务控制器。

**设计原则**：协议严格、格式兼容、请求隔离、任务调度自由。本层只负责 HTTP/SSE 协议转换、请求级隔离与流完整性，绝不接管 Agent 调度、任务归属、Goal 状态或独立网络重试。

## 核心架构（P2.4 Rust WASM 增量引擎 + 延迟 JSON 闭合）

- **Rust 核心引擎（零依赖 WASM）**：[`rust_transcoder/`](rust_transcoder/)（`edition = "2024"`、`std` 零外部 crate）编译为 67 KB [`codecs/dsml_transcoder.wasm`](codecs/dsml_transcoder.wasm)（`wasm32-unknown-unknown`），零 glibc/N-API 依赖，在 OpenCode（Bun）与 Node.js 中同步直调，零子进程 IPC 开销。同时保留 100% 语义等价的纯 JS 引擎（`THINKTANK_TRANSPORT_ENGINE=js`）用于差异测试与应急回退。
- **三代官方 DSML 方言统一**：完整支持 V3.2（`<｜DSML｜function_calls>`）、V4（`<｜DSML｜tool_calls>`）与 **V4.1 前导空格（`<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`）**；对 `dsv4.1-flash-1017-nx14` 自动选用 `v41` 方言，使系统提示、历史回显与响应解析完全一致。
- **延迟 JSON 闭合（Deferred JSON Close）**：
  - 识别到 `<｜DSML｜ invoke name="...">` 即刻下发 `tool_start`，`string="true"` 参数内容实时增量转义下发 `delta.tool_calls[].function.arguments`（解析器尾部驻留缓冲 `<= 20 B`）。
  - 单个 `</｜DSML｜ invoke>` 结束时**暂缓发射 JSON 闭合符 `}` / `{}`**，直至上游正常 `[DONE]` + 干净 `finish_reason` + 零 SSE 异常 + 全部约束校验通过后才统一释放所有工具的闭合符。
  - 若多工具响应中后续任一工具断流、取消或触发 `finish_reason: "length"` / `"content_filter"`，**前面已流完参数的工具也不会释放 `}`**，避免部分写盘/重复派发副作用；绝不在生产模式自动补齐残缺参数。
- **精准处置真实长生成 `unclosed_dsml_calls` 问题**：
  - 兼容 V4.1 空格混用（如开 `<｜DSML｜calls>` 闭 `</｜DSML｜ calls>`）。
  - 当 `finish_reason === "stop"` 且上游 SSE 完整，且**所有内部 `</｜DSML｜ parameter>` 与 `</｜DSML｜ invoke>` 均已干净闭合**、仅省略外层 `</｜DSML｜ calls>` 时，与 DeepSeek 官方 `deepseek-recipe` 和 `vLLM v0.23.0` 一致安全放行（可通过 `THINKTANK_TRANSPORT_ALLOW_OMITTED_OUTER_CLOSE=0` 关闭）。
  - 当内部 `</｜DSML｜ parameter>` 或 `</｜DSML｜ invoke>` 未闭合时，**继续严格 fail-closed** 并精确报告 `unclosed_dsml_parameter:<name>` / `unclosed_dsml_invoke:<tool>`，绝不把半截内容静默写盘。

## 模块结构

```text
_build/transport_adapter/
├── index.mjs / index.ts          # 2.5.0 平铺导出 / @opencode/plugin 入口
├── adapter.mjs                   # Profile 路由（streamingMode/dsmlDialect/engine）、并发关联、生命周期、HTTP 422、定向 retry 守卫
├── request.mjs                   # 严格 Tool Schema 提取、tool_choice 校验、V3.2/V4/V4.1 方言选择
├── history.mjs                   # 并行工具结果按调用 ID 重排（sortToolResultsByCallOrder）、[UNTRUSTED_TOOL_OUTPUT] 防注入边界、末条前导 system/developer 注入
├── response.mjs                  # 增量（Rust WASM + 延迟闭合）与缓冲双模流式管线、严格 SSE JSON/error/finish_reason(stop|length|content_filter) 区分与 Usage 保留
├── sse.mjs                       # 严格 UTF-8 增量 SSE 解析 + 单事件缓冲上限
├── telemetry.mjs                 # 多进程 PID 隔离异步遥测队列、区分 parser_peak_buffered_bytes 与 sdk_accumulated_arg_bytes
├── validation.mjs                # 轻量传输层结构预校验（Boolean Schema/工具白名单/必填/顶层类型/标量强转；复杂 JSON Schema 交由 OpenCode 原生执行器）
├── codecs/
│   ├── index.mjs                 # 单请求 Codec 工厂
│   ├── dsml.mjs                  # V3.2/V4/V4.1 提示/历史/统一解析入口（缓冲与增量共享同一 Rust/JS 引擎）
│   ├── dsml-transcoder.mjs       # Rust WASM 桥接 + JS 差异测试等价实现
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
    └── test_opencode_264_host.py # OpenCode 2.6.4 + Mock 端到端宿主测试（9 组，含多工具延迟闭合断流防覆写与 15KB V4.1 回归）
```

## 快速启用配置（`tcsh`）

```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_MODEL dsv4.1-flash-1017-nx14
setenv THINKTANK_TRANSPORT_CODEC dsml
setenv THINKTANK_TRANSPORT_DSML_DIALECT auto        # 自动识别 dsv4.1 -> v41 (<｜DSML｜ calls>)
setenv THINKTANK_TRANSPORT_STREAMING_MODE incremental # incremental（默认）| buffered（A/B 回退）
setenv THINKTANK_TRANSPORT_ENGINE rust              # rust（默认 WASM）| js（等价回退）
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p24_{pid}.jsonl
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
