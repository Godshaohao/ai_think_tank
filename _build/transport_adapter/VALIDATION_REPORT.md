# Transport Adapter P2.4（Rust WASM 增量解析 + 延迟 JSON 闭合）验收报告

> **审查基线**：`10b61776a90ba139ba259ee63d5aed5ab68bcd11`（P2.3A）
> **严格 5 态分类**：`OFFLINE_PASS` / `MOCK_HOST_PASS` / `REAL_MODEL_HOST_PASS` / `FAIL` / `NOT_TESTED`。
> 全部内网真实模型关键项达到 `REAL_MODEL_HOST_PASS` 且 `FAIL = 0` 前，继续保持 `_build/transport_adapter/` 隔离部署，**禁止合并至生产 `.opencode/plugins/thinktank-runtime/`**，不删除 `tools/tool_stream_proxy/`，不宣称 60 秒超时问题已经解决。

## 1. 上一版内网实测 `unclosed_dsml_calls` 问题根因与处置

上一版内网真机 15 KB `write` 复测出现 2/3 失败（`upstream_stream_ok: True`, `finish_reason: stop`, `unclosed_dsml_calls`），经核查 `codecs/dsml.mjs` 原代码确认该报错实际混叠了三种不同场景，P2.4 做了精确分治：

| 场景 | 真实模型表现 | 上一版行为 | P2.4（Rust WASM）处置 | 安全性判定 |
|---|---|---|---|---|
| **场景 A：V4.1 前导空格漂移** | 开 `<｜DSML｜calls>` 后生成 15 KB 回归训练格式 `</｜DSML｜ calls>`（含空格） | 正则不认空格，误判 `unclosed_dsml_calls` | **已修复**：系统提示/历史/解析全线对齐 V4.1 `<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`，并兼容 V3.2/V4/V4.1 混合空格 | 100% 确定安全 |
| **场景 B：仅省略外层 `</｜DSML｜ calls>`** | 内部 `</｜DSML｜ parameter>` 与 `</｜DSML｜ invoke>` **全部干净闭合**，模型在 `finish_reason: "stop"` 直接 EOS 省略外层块尾 | 整块作废报 `unclosed_dsml_calls` | **已修复**：在 `cleanStop === true` 且 `state === InEnvelope` 且 `>=1` 个已完整闭合 invoke 时安全放行（与 DeepSeek 官方 `deepseek-recipe` 和 `vLLM v0.23.0` 完全一致；`test_9b` 已验证 15 KB 落盘一致） | 100% 确定安全（`</parameter>` 与 `</invoke>` 均已显式结束） |
| **场景 C：内部 `</parameter>` 或 `</invoke>` 未闭合** | 模型停在参数正文内部，未输出 `</｜DSML｜ parameter>` 或 `</｜DSML｜ invoke>` | 报模糊的 `unclosed_dsml_calls` | **严格保持 fail-closed**：释放 0 个 `}`，绝不静默写盘，并精确报错 `unclosed_dsml_parameter:<name>` 或 `unclosed_dsml_invoke:<tool>` | 无法判定内容是否截断，严禁自动补齐 |

## 2. P2.4 核心验收矩阵

| 分组 | 验收项 | 状态 | 证据与适用范围 |
|---|---|---|---|
| **Rust 核心引擎** | 零依赖 Rust Edition 2024 核心（`rust_transcoder/`）原生单测 + 编译为 67 KB `codecs/dsml_transcoder.wasm`（`wasm32-unknown-unknown`，零 glibc/N-API 依赖） | `OFFLINE_PASS` | `cargo test` **4/4 PASS**；`codecs/dsml_transcoder.wasm`（67 KB） |
| **Rust vs JS 差异测试** | V3.2 / V4 / V4.1 / 混合空格 / 省略外层 `</calls>` / 内部未闭合 `</parameter>` 在 1 字节与 7 字节分块下 Rust WASM 与 JS 镜像 100% 输出一致；结束后 `wasmHandles === 0` | `OFFLINE_PASS` | `tests/test-codecs.mjs` + `tests/test-reliability.mjs` |
| **P0 工具执行安全（延迟闭合）** | 工具名与 `string="true"` 参数实时流式下发，单个 `</invoke>` 后**暂缓 `}`**；多工具中第 2 个工具断流时第 1 个工具也不释放 `}`，已有文件 `keep.txt` 保持原样；断流绝不自动补齐参数 | `OFFLINE_PASS` + `MOCK_HOST_PASS` | `tests/test-codecs.mjs` + `tests/test_opencode_264_host.py::test_9a`（OpenCode 2.6.4 + Mock） |
| **P0 SSE 与结束原因** | 非法 SSE JSON 不再静默跳过（显式 `UPSTREAM_TRANSPORT_ERROR`）；保留真实 `usage`/`model`/`id`；区分 `stop`/`length`/`content_filter`（纯文本保留原 `finish_reason`，工具块触发 `length`/`content_filter` 立即 fail-closed 且零网络重试） | `OFFLINE_PASS` + `MOCK_HOST_PASS` | `tests/test-codecs.mjs` + `tests/test_opencode_264_host.py::test_9c`（OpenCode 2.6.4 + Mock） |
| **P0 并发、历史与轻量校验** | 完整保留 P2.2/P2.3 `adapter.mjs` 并发关联与 HTTP 422 守卫；`history.mjs` 补齐并行工具结果按调用 ID 重排（`sortToolResultsByCallOrder`）；`validation.mjs` 精简重复 JSON Schema 逻辑并明确宿主最终校验职责；单块超大非字符串参数防绕过校验 | `OFFLINE_PASS` | `tests/test-codecs.mjs` + `tests/test-reliability.mjs` |
| **本地宿主闭环（Mock）** | OpenCode 2.6.4（Bun）直接加载 Rust WASM 增量引擎跑通全部 9 组端到端用例（Read/2K·5K·15K·50K Write/Edit/Shell + Runtime Guard、Fixed-Sentinel、断流恢复、连续 20 轮、双 Chief + `subagent` 父子并发 + 原生透传、Markdown 示例零误执行、多级围栏/反引号/heredoc、协议错误零重试、**延迟闭合多工具防覆写 + 15 KB V4.1 省略外层闭合 + `length` 阻断**） | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py` **9/9 PASS（41.74s）**（仅限 OpenCode 2.6.4 + Mock 上游） |

## 3. 性能与内存指标（严格区分解析器驻留缓冲与总内存，`OFFLINE_PASS`）

`node tests/test-perf.mjs`（Rust WASM 增量模式，32K / 100K / 200K 历史上下文）：

| 历史上下文规模 | 请求转换 (`rewrite_ms`) | 首字节 (`ttfb_ms`) | 解析器峰值驻留缓冲 (`parser_peak_buffered_bytes`) | 进程峰值 RSS (`rss_mb`) | 结束后活动请求 / WASM 句柄 |
|---|---:|---:|---:|---:|---:|
| `32,000` chars | `19.70 ms`（含冷启动） | `20.40 ms` | `0 B`（单块测试）/ `<=24 B`（流式分片） | `75.1 MB` | `0` / `0` |
| `100,000` chars | `4.42 ms` | `3.15 ms` | `0 B` | `76.7 MB` | `0` / `0` |
| `200,000` chars | `6.96 ms` | `1.37 ms` | `0 B` | `79.2 MB` | `0` / `0` |

*口径说明：`parser_peak_buffered_bytes` 仅衡量解析器自身尾部标签与非字符串参数的驻留缓冲，不包含 OpenCode SDK 累积的完整参数字符串（另以 `sdk_accumulated_arg_bytes` 单独记录）、历史消息或进程总 RSS。*

## 4. 内网实机验收项（全部为 `NOT_TESTED`）

以下项目必须在实际内网 **OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14`** 完成实机验证，禁止用 Mock 宿主替代：

| 编号 | 内网实机验收项 | 当前状态 |
|---|---|---|
| `REAL-1` | OpenCode 2.5.0（Bun）加载 `codecs/dsml_transcoder.wasm` 并执行 Read / Write / Edit / Shell 与 Markdown / HTML / Tcl / Python / Unicode 正文保真 | `NOT_TESTED` |
| `REAL-2` | OpenCode 2.5.0 SDK 对多工具**延迟 JSON 闭合**（多个未闭合 `index` 并行流式下发，末尾统一释放 `}`）的实际支持情况 | `NOT_TESTED`（已在 2.6.4 验证通过，需在 2.5.0 复核） |
| `REAL-3` | 真实长工具参数生成超过 60 秒及 120 秒（记录上游首字节、首个 Argument Delta、最大事件间隔、实际执行时刻与最终结果） | `NOT_TESTED`（**当前不得宣称 60 秒超时已解决**） |
| `REAL-4` | 复测此前 15 KB `write`（3 次以上），确认 V4.1 提示词对齐 + 省略外层 `</｜DSML｜ calls>` 放行后的真实成功率（并记录若仍有失败时究竟是 `unclosed_dsml_parameter` 还是 `unclosed_dsml_invoke`） | `NOT_TESTED` |
| `REAL-5` | Chief 长 Prompt 派发 Builder、Chief → Builder → Verifier 协作、双 Chief + 多 Subagent 并发、多工具中途断流、独立 Session 取消隔离、Compaction 后继续、Runtime 权限/预算与 Goal V2 验收 | `NOT_TESTED` |
