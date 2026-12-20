# Transport Adapter P2.3A：成熟开源实现调研、技术收敛与原型验证报告

> **调研基线**：`b93e8fff9f4ddd9e8786b62dcebbc3785620d1c2`（并对照当前隔离收敛提交 `3af53f54999d92b49328927386ecdc2e3fd8faad`）
> **调研日期**：2026-12-20
> **严格边界**：本阶段不修改生产 `.opencode/plugins/thinktank-runtime/`、不新增 Agent/Skill/任务控制器、不宣称尚未完成的内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14` 实机测试已通过。

---

## 1. 调研对象清单、固定 Commit、源码路径与许可证核查

除用户指定的 8 项资料外，在阅读 `DeepInfer/doc/inference_deployment_qa.md` 第 19 行与第 352–374 行时，定位到 DeepSeek 官方与 DeepInfer 同步开源的 **Rust 版 DSML 编码与流式解析核心库 `deepseek-ai/deepseek-recipe`**，一并纳入一级源码审计。

| # | 项目 / 资料 | 固定 Commit / Tag | 关键源码与测试路径 | 许可证 | 核心依赖与运行形态 |
|---|---|---|---|---|---|
| 1 | **vLLM Issue #42878 & PR #42879** | Bug 复现基线 `0fa888465e5a30b797bdf2cdcd0f57fc77541cef`；修复提交 `8bbd79c3c33b05509ea644a8e216b73bcf781a07` | `vllm/tool_parsers/deepseekv32_tool_parser.py`<br>`tests/tool_parsers/test_deepseekv32_tool_parser.py`<br>`tests/tool_parsers/test_deepseekv4_tool_parser.py` | **Apache-2.0** | Python, `regex`, vLLM OpenAI protocol |
| 2 | **vLLM `v0.20.2` DSML Parser** | `bc150f50299199599673614f80d12a196f377655` (`refs/tags/v0.20.2`) | `vllm/tool_parsers/deepseekv32_tool_parser.py`（322 行）<br>`tests/tool_parsers/test_deepseekv32_tool_parser.py` | **Apache-2.0** | 整块 `invoke` 缓冲后一次性发射（“假流式”） |
| 3 | **vLLM `v0.23.0` DSML Parser** | `0fc695fc6d1d82e9a5ac6835ac8e4e1c83703665` (`refs/tags/v0.23.0`) | `vllm/tool_parsers/deepseekv32_tool_parser.py`（561 行）<br>`vllm/tool_parsers/deepseekv4_tool_parser.py`（31 行）<br>`tests/tool_parsers/test_deepseekv32_tool_parser.py`（46 KB） | **Apache-2.0** | 已合入 PR #42879：增量 DSML 状态机 + `string="true"` 实时 JSON 转义 + `object/array` 透传 + 标量缓冲强转 |
| 4 | **DeepSeek DeepInfer** | `cdd32f0ce5827ccdb817745d961d27c5353ec61e` (`HEAD`) | `doc/inference_deployment_qa.md`（374 行）、`LICENSE` | **Apache-2.0** | C++/CUDA/TileLang/Python 分布式推理引擎；协议编解码外置至 `deepseek-recipe` |
| 4b | **DeepSeek `deepseek-recipe`（官方配套 Rust 库）** | `935817c66f5d6e64838f419692545f06787e485f` (`HEAD`, `v0.2.0`) | `deepseek-recipe/src/stream/output_parser.rs`（888 行）<br>`deepseek-recipe/src/stream/processor.rs`（1145 行）<br>`deepseek-recipe/src/protocol/openai/chat_completion/response/chunk_generator.rs`<br>`deepseek-recipe-encoding/src/v4/dsv4.rs` & `dsv41.rs`<br>`deepseek-recipe-core/src/special_tokens.rs` | **MIT** | **Rust Edition 2024** + PyO3 Python 绑定 + `server-rs`；字节级 KMP 增量状态机 + Token ID 区分特殊控制符 |
| 5 | **Project Maya Issue #403** | `HEAD` `83f43b71fd85cf6a8bfa7590293d7ebe3063ff13`；修复提交 `c8cb6ea85cfa9f14463a88ad54660d24d91f39e2` / `d42efa08978099695f18169a4851da9c33531979`（`v1.1.26`） | `serve/frontend.py`（`DsmlRewriter` L1178–1293，`OutputParser` `jstr` 路径 L2277–2353）<br>`serve/ds41_encoding.py`（vendored 官方 `DeepSeek-V4.1-Flash-1214` `encoding.py` rev `8108c1f4` / `1017` `1bae0e10`）<br>`serve/test_ds41_conformance.py` | **MIT**（主仓库与 `LICENSE.deepseek-v41` 均为 MIT） | Python 推理前端；在无 GPU 下复现并修复了 DeepSeek-V4.1-Flash 长字符串参数静默超时问题 |
| 6 | **Tesseract Issue #153 / PR #154** | `HEAD` `0a48309b03ce7ed8873e11341325d8962da58d47`；实施提交 `f80985468b58a9e9739aa8a34599686217152405` | `tesseract/Features/Server/ArgumentTranscoder.swift`（1150 行）<br>`docs/adr/0020-streaming-tool-calls-transcoder-authoritative.md`<br>`tesseractTests/ArgumentTranscoderTests.swift` | **无 LICENSE 文件（默认 All Rights Reserved）** | Swift / MLX；**严禁复制源码**，仅借鉴其针对 OpenCode / AI SDK 的架构约束与设计决策 |
| 7 | **DeepSeek Web to OpenCode** (`lvxsynce/deepseek-web-to-opencode`) | **不可访问（HTTP 404）** | 2026-12-20 `git ls-remote` 返回 `Repository not found`，`curl -sSI` 返回 `HTTP/2 404` | 未知（已删除或设为私有） | **诚实标记为源码不可得，不臆测其实现细节** |

---

## 2. 11 项核心机制深度分析（基于源码事实）

### 2.1 DSML 协议三代演进与特殊 Token（重大发现）
直接核对 `deepseek-recipe-encoding/src/v4/{dsv4.rs, dsv41.rs}`、`vllm/tool_parsers/{deepseekv32,deepseekv4}_tool_parser.py` 与 `project-maya/serve/ds41_encoding.py`，DeepSeek DSML 存在**三代正式变体**，而 `dsv4.1-flash-1017-nx14` 属于 **V4.1 带前导空格变体**：

| 模型代际 | 特殊 Token | 外层块标签 | 调用标签 | 参数标签 |
|---|---|---|---|---|
| **DeepSeek V3.2** | `｜DSML｜`（U+FF5C） | `<｜DSML｜function_calls>` | `<｜DSML｜invoke name="N">` | `<｜DSML｜parameter name="K" string="true\|false">` |
| **DeepSeek V4** | `｜DSML｜`（U+FF5C） | `<｜DSML｜tool_calls>` | `<｜DSML｜invoke name="N">` | `<｜DSML｜parameter name="K" string="true\|false">` |
| **DeepSeek V4.1 (`1017`/`1214`)** | `｜DSML｜`（U+FF5C） | **`<｜DSML｜ calls>`**（前导空格！） | **`<｜DSML｜ invoke name="N">`** | **`<｜DSML｜ parameter name="K" string="true\|false">`** |

> **关键发现**：我们当前 `_build/transport_adapter/codecs/dsml.mjs`（`b93e8ff` 与 `3af53f5`）的正则写死为 `<[|｜]DSML[|｜]parameter\b`，**既未允许 `｜DSML｜` 与标签名之间的空格，也未兼容 V4 的 `tool_calls`**。这解释了此前内网真机截图中为何观察到 `<｜DSML｜ calls>` 带空格格式。

### 2.2 增量状态机与跨 Chunk 边界
四套成熟实现高度收敛到同一套轻量确定性状态机：
- **`deepseek-recipe/src/stream/output_parser.rs`**：字节级 KMP 增量匹配器（`kmp_table` + `kmp_next`），每个阶段（`Content → ToolCalls → ToolName → ToolCallArguments → ToolCallArgumentName → ToolCallArgumentStringAttribute → ToolCallArgumentValue → Finished`）仅保留 `matching_len` 字节的尾部重叠，**O(1) 驻留缓冲、单遍扫描、绝不回溯重扫历史**。
- **`vLLM v0.23.0` (`deepseekv32_tool_parser.py` L394–524)**：从 `v0.20.2` 的“等整个 `</｜DSML｜invoke>` 到达再一次发射”彻底重写为增量状态机，用 `partial_tag_overlap(buf, "</｜DSML｜parameter>")` 只扣留可能成为闭合标签前缀的尾部（≤ 19 字符）。
- **`project-maya` (`DsmlRewriter` L1204–1222)**：明确指出进入 `in_param` 后**唯一的结构化边界就是完整闭合标签 `</｜DSML｜ parameter>`**；参数正文内的任何 `<`、HTML/XML 或其他 DSML 标签都必须作为字面值直接流出，防止参数中出现 `</｜DSML｜ para` 碎片与真闭合标签粘连吞掉后续调用。

### 2.3 长字符串 JSON 增量转义
- **`vLLM v0.23.0`**（L176）、**`deepseek-recipe`**（`processor.rs` L435）、**`project-maya`**（L1196）与 **`tesseract`**（L423）全部采用**同态分片 JSON 字符串转义**：`escape_json_string(chunk)` = `JSON.stringify(chunk)[1:-1]`（逐字符转义 `"`、`\`、`\n`、`\r`、`\t` 及 `< 0x20` 控制字符，UTF-8 多字节字符需在完整码点边界解码后再转义）。
- 对 `string="false"` 的参数：
  - `vLLM v0.23.0`：仅对 schema 为纯 `object`/`array` 的参数直接流式透传原始 JSON，对标量/联合类型（`int`/`bool`/`number`/`union`）及 `arguments`/`input` 包装字段缓冲至 `</｜DSML｜parameter>` 再做类型强转，确保流式与非流式结果严格一致。
  - `project-maya` 与 `tesseract`：同样对 `string="true"` 逐块实时流出，对非字符串参数缓冲至参数闭合后整体序列化发出。

### 2.4 多工具调用 ID 与 Index
- 所有四套实现均遵循 OpenAI Chat Completions 流式规范：
  - **首次（Name-Lock）**：当 `invoke name="..."` 完整解析后立即发出 `delta.tool_calls: [{ index, id, type: "function", function: { name, arguments: "" } }]`。
  - **后续分片**：只带 `{ index, function: { arguments: "<fragment>" } }`，不再重复发 `id`/`type`/`name`。
  - **多调用递增**：每次新 `invoke` 严格递增 `index = 0, 1, 2, ...` 并铸造唯一 `id`；`deepseek-recipe`（`chunk_generator.rs` L169）还将 `index` 与 `empty_thinking` 编码进 `tool_call_id` 以便下游关联与诊断。

### 2.5 工具参数完成与执行边界（针对 OpenCode / AI SDK 的决定性发现）
**Tesseract ADR-0020 揭示了 OpenCode（`@ai-sdk/openai-compatible`）最关键的底层行为**：
1. **禁止提前发出可解析的严格 JSON 前缀（No Parseable Strict Prefix）**：AI SDK 会在每个 chunk 上检查已累积的 `arguments` 是否可被 `JSON.parse`；若转码器在调用尚未结束前发出可解析的 JSON（如先发 `{}` 再续发），SDK 会过早定型工具调用。因此 `{` 随第一个参数前缀发出，`}`（或无参 `{}`）**必须在 `</｜DSML｜invoke>` 闭合时仅发射一次**。
2. **流式分片即在线真值（Wire-Authoritative）**：一旦分片流出，结束时只发 `finish_reason: "tool_calls"`，绝不可再次重发完整 `arguments`（客户端会拼接导致双 JSON 损坏）。
3. **本项目的关键修正——拒绝照搬 Tesseract 的 Wire-Valid Close**：
   - Tesseract 在流异常中断（cancel / malformation / max-tokens）时会**主动补齐 `"}`**（Wire-Valid Close），让客户端通过工具报错循环恢复。
   - **但我们在真实 OpenCode 2.6.4 上的实测证明（见第 5 节）**：对 `write`/`edit`/`shell` 等编码工具，若在断流时合成 `"}` + `finish_reason: "tool_calls"`，**OpenCode 会真的把半截截断的内容写盘覆盖文件**（`truncated_file_written=True`）！
   - 相反，在采用 **`fail_closed`**（断流时不补 `}`，直接发显式 SSE 错误并终止流）时，尽管此前已流出 15+ 个增量参数分片，**OpenCode 绝不会执行未闭合的 `write`（`aborted.txt` 未创建）**。

### 2.6 SSE 正常结束、异常断流与取消
- **`deepseek-recipe/src/stream/processor.rs`**：区分 `Stop`（含 `has_tool_calls` → `tool_calls`）、`Length`、`ContentFilter`、`StopSequence` 与 `EndOfStream`；并且专门在 backend finish 时刻冻结 `had_tool_calls_at_finish`，防止尾缓冲 flush 误把 `stop` 改写为 `tool_calls`。
- 在客户端 HTTP Hook 层，必须以 `sawDone && !hadUnterminatedLine && fsm.isAtCleanBoundary()` 作为完整结束判据，任何断流/取消都触发 `fail_closed` 并清理活动上下文。

### 2.7 Keepalive 对客户端空闲超时的影响（Maya #403 关键证据）
- **Project Maya Issue #403**（引用 **Strata #1951**）给出了极其重要的生产教训：
  1. 即使模型仍在 16–18 tok/s 正常生成长文件，**整块缓冲导致长达数分钟 0 个参数事件下发**，触发客户端 stream-idle timeout（如 pi-ai 300s 超时后重试 5 次耗尽 31 分钟）。
  2. **纯 SSE 注释（`: keep-alive`）在部分客户端/SDK 中并不会重置流空闲计时器**；真正可靠的解法是**服务端/转码层增量流式输出 `delta.tool_calls[].function.arguments` 分片**（或在必须缓冲时发送有效空 chunk，而非仅靠注释行）。

### 2.8 多请求并发状态隔离
- `vLLM` 为每个请求实例化独立的 `ToolParser`；`deepseek-recipe` 为每个流构造独立的 `StreamProcessor` + `OutputParser` + `ChatCompletionChunkGenerator`；`tesseract` 的 `ArgumentTranscoder` 是无 I/O 的纯值类型（Swift `struct`），单请求独占。
- 对比我们的 `adapter.mjs`：单进程多 Session/多 Subagent 共享一个插件实例，因此必须继续保持**每请求独立 `RequestContext` + 独立状态机实例**，绝不共享全局解析缓冲。

### 2.9 普通文本、Markdown 与工具动作的区分 & 2.10 服务端 Token ID 与客户端纯文本的能力差距
这是本次调研最本质的架构分界线：
- **服务端（DeepInfer + `deepseek-recipe` / `project-maya` `ds41_encoding.py`）拥有 Token ID 边界**：
  - **输入侧**：`_Prompt.special_spans` / `Prompt` 仅对模板显式插入的 `<｜User｜>`、`｜DSML｜`、`<｜image｜>` 编码为特殊 Token ID；用户输入、工具结果、代码正文里字面出现的相同字符串强制按普通 BPE Token 编码，**从根源杜绝特殊 Token 注入**。
  - **输出侧**：`deepseek-recipe` 的 `ChunkKind::SpecialToken` vs `ChunkKind::PlainTokens` 通过 Token ID 识别真正的 `｜DSML｜` 与 `</think>`。模型在 Markdown 代码块或 `write` 文件正文里用普通 Token 拼写 `<｜DSML｜ calls>` 时，服务端 100% 识别为普通文本，**既不会误触发工具调用，也不会截断含 DSML 字面值的源码写入**。
- **客户端（HTTP SSE 纯文本层，等价于 `deepseek-recipe` 的 `ChunkKind::Text` 模式）**：
  - Token ID 在网关序列化为 UTF-8 JSON SSE 时已经永久丢失。
  - 因此客户端必须保留 `OutsideProtocolScanner`（协议外跳过 Markdown 围栏与行内反引号，防止文档/日志示例误执行），但**无法从纯文本区分“模型真的想结束参数”与“模型在 `write` 正文里字面写了 `</｜DSML｜ parameter>`”**——遇到内嵌闭合标签时，客户端只能 fail-closed 报错拒绝静默截断，这是纯文本层的数学上限。

### 2.11 历史消息与工具结果的编码方式
对比 `deepseek-recipe-encoding/src/v4/dsv41.rs`（L190–193, L353–400）与 `project-maya/serve/ds41_encoding.py`（L331–413）：
1. DeepSeek V4.1 没有独立的 `tool` 角色：官方模板把 `role: "tool"` 合并进紧随的 `user` 消息，包裹在 **`<tool_result>{content}</tool_result>`** 中（纯文本客户端层可在保留 `<tool_result>` 语义的同时附带 `tool_call_id` 边界转义，避免工具输出伪装系统指令）。
2. **并行工具结果重排（`sort_tool_results_by_call_order`）**：官方编码器会根据前一条 `assistant.tool_calls` 的 ID 顺序对连续 `tool_result` 重排，防止多工具乱序回填导致模型错位对应！
3. **历史 `assistant.tool_calls` 回显**：V4.1 使用 `<｜DSML｜ calls>` + `<｜DSML｜ invoke>` + `<｜DSML｜ parameter name="..." string="true|false">` 回显历史调用。

---

## 3. 与当前项目（`b93e8ff` 基线 & `3af53f5` P2.3）逐模块差异矩阵

| 模块 | 当前项目现状（`b93e8ff` / `3af53f5`） | 成熟开源实现共识 | 差异诊断 | 处置建议 |
|---|---|---|---|---|
| `adapter.mjs` | 多 Profile 路由、`requestID` 冲突保护、身份核验、归属清理、孤儿回收、HTTP 422 + 定向 `retry` 守卫 | 服务端无客户端 Hook 关联问题；单请求独占状态对象 | 我们已解决 OpenCode HTTP Hook 并发关联与错误传播核心难点，**属于客户端独有必要资产** | **保留**；下一阶段接入可选 `streamingMode: 'incremental' \| 'buffered'` 开关供 A/B 灰度 |
| `codecs/dsml.mjs` | 正则只认 `<｜DSML｜(function_calls\|calls)>` 与无空格 `invoke`/`parameter`，整块缓冲解析 | V4.1 官方规范为带前导空格 `<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`；V4 为 `tool_calls`；`vLLM 0.23.0` / `deepseek-recipe` / `Maya #403` 全已升级为增量流式转码 | **关键缺口 1**：未兼容 V4.1 前导空格标签与 V4 `tool_calls`。<br>**关键缺口 2**：整块缓冲导致 50 KB 写入驻留 54 KB 且全程无参数 delta | **升级替换**：吸收三代标签兼容（默认面向 `dsv4.1` 提示用 V4.1 语法），用增量 Argument Transcoder 替代整块缓冲（保留 buffered 模式做 A/B 回退） |
| `codecs/scanner.mjs`（`b93e8ff` 为 `markdown.mjs`） | `3af53f5` 已统一 Protocol-First / Markdown-Outside-Only 扫描器，彻底修复正文内 Markdown 围栏/反引号冲突 | 服务端靠 Token ID 无需 Markdown 扫描；客户端纯文本必须隔离围栏示例 | 客户端纯文本层的刚需补偿；`3af53f5` 修复已消除正文损坏风险 | **保留**（与增量 Transcoder 直接组合，无须重写） |
| `response.mjs` | 协议块全量缓冲（4 MiB 上限）+ 10s SSE `: tt-keepalive` 注释 + 结束时一次性发射 `tool_calls` | Maya #403 证实 SSE 注释无法重置所有 SDK 空闲计时器；vLLM 0.23.0 / deepseek-recipe / Tesseract 全部流式发射 `delta.tool_calls[].function.arguments` | **最大演进点**：全量缓冲在 >60s 长生成时存在客户端空闲超时与高并发内存放大风险（4 MiB × 并发数） | **重构升级**：核心流管线切换为增量 Transcoder（O(1) ~24 B 驻留、`fail_closed` 原子防半写），保留 buffered 路径做 A/B 开关 |
| `request.mjs` | 严格提取 Schema、拒重复工具/非 `function`/非法 `tool_choice`、移除原生 `tools` | `vLLM` / `deepseek-recipe` / `Maya` 均原生下发 `tools` 到模板 | 客户端绕开网关工具缓冲的必要入口 | **保留并精简**：提示词中对 DeepSeek V4.1 对齐官方 `<｜DSML｜ calls>` 语法，避免模型自发语法与提示冲突 |
| `history.mjs` | `[UNTRUSTED_TOOL_OUTPUT ...]` 边界转义 + 末条前导 `system/developer` 注入 + 多模态保留；**未按调用顺序重排并行工具结果** | `deepseek-recipe` 与 `Maya` 均按前条 `tool_calls` 顺序执行 `sort_tool_results_by_call_order`，并用 `<tool_result>` 块 | 缺少并行多工具结果顺序归一化 | **保留并增强**：补入 `sort_tool_results_by_call_order`（~25 行纯逻辑），保持防注入转义边界 |
| `validation.mjs` | 约 250 行手工 JSON Schema 预校验器（含 `allOf`/`anyOf`/`oneOf`/`not`/`pattern`/`uniqueItems` 等） | `vLLM 0.23.0`、`Maya`、`Tesseract` 在传输层**仅做工具名存在性 + 参数类型索引/标量强转**，将复杂 JSON Schema 终审交由工具执行器（OpenCode 原生） | **过度管控点**：手工维护复杂 JSON Schema 子集易与 OpenCode 原生校验产生双标准分歧，且无法在流式增量中途校验整对象 | **简化裁剪**：增量路径只保留「声明工具白名单 + 必填字段检查 + `string="false"` 标量强转 + 重复参数/非法属性拒收」，其余复杂 Schema 约束交还 OpenCode 原生执行器 |
| `codecs/sentinel.mjs` | 随机 / 固定 Sentinel 协议 | 开源生态全部直接采用模型原生 DSML，无一强迫 DeepSeek 学习随机哨兵 | 仅作为非 DSML 模型的备用对照 | **降级为可选备用**，不再投入新功能，待内网 V4.1 DSML 实机稳定后可移除随机 Sentinel 变体 |

---

## 4. 可复用组件与许可证合规分析

| 开源组件 | 许可证 | 商用/内部工程复用性 | 建议复用方式 |
|---|---|---|---|
| **`deepseek-ai/deepseek-recipe`**（Rust Edition 2024） | **MIT** | **极高**（宽松开源，仅需保留版权与许可声明） | 1. 服务端/网关/本地代理层可直接作为 Rust crate 依赖或编译静态二进制/PyO3 模块。<br>2. 客户端可借鉴其 KMP 状态机、V4.1 模板与 `sort_tool_results_by_call_order` 语义。 |
| **`vllm-project/vllm` (`deepseekv32_tool_parser.py` v0.23.0)** | **Apache-2.0** | **高**（需保留 NOTICE/Apache-2.0 声明） | 1. **最直接的服务端根治方案**：推动内网推理团队升级 vLLM ≥ 0.23.0 或合入 PR #42879（`8bbd79c3`）。<br>2. 复用其 `string="true"` 增量转义 + 非字符串标量缓冲强转规则。 |
| **`mw00/project-maya` (`DsmlRewriter` / `ds41_encoding.py`)** | **MIT** | **高** | 复用其 `in_param` 单一闭合边界设计及 V4.1 Conformance 测试用例思想。 |
| **`spokvulcan/tesseract` (`ArgumentTranscoder.swift`)** | **无 LICENSE（All Rights Reserved）** | **禁止复用代码** | **仅参考公开技术文档/ADR-0020 概念**（Name-Lock 介入、禁止可解析严格前缀），零代码拷贝；且实测拒绝其 `Wire-Valid Close` 策略。 |

---

## 5. 隔离增量原型、A/B 对照与 OpenCode 2.6.4 实测结果

在隔离目录 [`_build/transport_adapter/transcoder_proto/`](transcoder_proto/) 下实现了最小增量 DSML Argument Transcoder（JS + 零依赖 Rust 双原型），未修改现有 buffered 模式，完成完整 A/B 对照与真实 OpenCode 2.6.4 宿主实测：

- **JS 增量原型**：[transcoder.mjs](transcoder_proto/transcoder.mjs)、[coerce.mjs](transcoder_proto/coerce.mjs)、[test-transcoder-ab.mjs](transcoder_proto/test-transcoder-ab.mjs)
- **Rust 增量原型**：[rust_transcoder/src/lib.rs](transcoder_proto/rust_transcoder/src/lib.rs)、[rust_transcoder/src/main.rs](transcoder_proto/rust_transcoder/src/main.rs)（`edition = "2024"`, `std` 零外部依赖，`rustc 1.97.1` 0.87s 编译通过）
- **OpenCode 2.6.4 SDK 边界实测**：[incremental_plugin.mjs](transcoder_proto/incremental_plugin.mjs)、[test_opencode_264_incremental.py](transcoder_proto/test_opencode_264_incremental.py)

### 5.1 A/B 对照实测（50,000 字符含引号/反斜杠/反引号/HTML/中文/换行 `write` 调用，`OFFLINE_PASS`）

| 指标 | Mode A：现有缓冲模式（`codecs/dsml.mjs`） | Mode B：增量 Transcoder（`transcoder.mjs`） | 对比结论 |
|---|---:|---:|---|
| 兼容 DSML 变体 | 仅无空格 `function_calls`/`calls` | **V3.2 `function_calls` + V4 `tool_calls` + V4.1 带空格 ` calls`/` invoke`/` parameter`** | 补齐 V4.1 官方规范 |
| 1-char / 质数 `[3,7,13,37]` / 整块一致性 | N/A（整块解析） | **100% 一致且与 Mode A 字节等价** | 跨 Chunk 边界零偏差 |
| 首个参数 Delta 到达时机 | 第 785/785 块（100% 结束后） | **第 1/785 块** | 彻底消除长参数传输静默窗 |
| 峰值参数驻留缓冲 | **`54,085 B`**（O(N)） | **`24 B`**（O(1)） | **内存降低 2,253×** |
| 中间态误发可解析严格 JSON 前缀次数 | 0 | **`0`** | 严格遵守 AI SDK 安全边界 |
| 12 路交错并发隔离 & 多工具 `index 0,1,2` | 通过 | **全部通过** | 零串扰 |

### 5.2 真实 OpenCode 2.6.4 SDK 提前执行与断流边界实测（`MOCK_HOST_PASS`）

在真实本机 `/usr/share/opencode/opencode-cli`（v2.6.4，`@ai-sdk/openai-compatible`）上执行 `python3 -B -m unittest -v transcoder_proto/test_opencode_264_incremental.py`（**2/2 PASS，9.32s**）：

| 实验 | 场景 | 真实 OpenCode 2.6.4 观测证据 | 工程结论 |
|---|---|---|---|
| **实验 1：慢速增量流式写入** | V4.1 `<｜DSML｜ calls>` 写入 30,000 字符 Markdown+中文+Emoji，分 20+ 块耗时 >1.2s 逐块发射 `delta.tool_calls[].function.arguments`，仅在 `</｜DSML｜ invoke>` 发 `}` | 1. 发出 `>=15` 个增量参数分片，首分片早于闭合 `>500ms`，峰值缓冲 `<256 B`。<br>2. **闭合前磁盘 watcher 全程观测 `inc_out.md` 不存在（`file_existed_before_close = False`）**。<br>3. 闭合后执行一次 `write`，30,000 字符字节级完全一致。 | **实证确认：只要不发可解析严格前缀，OpenCode SDK 绝不会提前执行未完成的工具调用！** |
| **实验 2a：断流 `fail_closed`（默认）** | 发送 `path` 与半截 `content="HALF_CONTENT_SHOULD_NOT_WRITE` 后直接断连（不发 `}`、不发 `[DONE]`），Transcoder 发 SSE 错误 | OpenCode 非零退出，**`aborted.txt` 未创建** | **增量流式 + `fail_closed` 同时兼得“实时防超时”与“断流防半写”！** |
| **实验 2b：断流 `wire_valid_close`（对照）** | 同上断连场景，模拟 Tesseract ADR-0020 补发 `"}` + `finish_reason: "tool_calls"` | **`rc=0`，`aborted.txt` 被真实写入磁盘，内容为截断的 `HALF_CONTENT_SHOULD_NOT_WRITE`** | **实证反例：绝不可对编码代理的写/执行工具启用 Wire-Valid Close！** |

### 5.3 Rust 优化实测评估（64 B 分块，UTF-8 中文/Emoji/转义高密度负载，`OFFLINE_PASS`）

| 负载规模 | Node.js ESM (`transcoder.mjs`) | Rust Release (`rust_transcoder`, `std` 零依赖) | 速度比 | Rust 峰值缓冲 |
|---|---:|---:|---:|---:|
| `50 KB` | `5.69 ms` (`6.5 MB/s`, 峰 26 B) | **`2.17 ms`** (`22.7 MB/s`, 峰 14 B) | **2.6×** | `14 B` |
| `500 KB` | `48.04 ms` (`7.6 MB/s`, 峰 26 B) | **`16.89 ms`** (`28.9 MB/s`, 峰 14 B) | **2.85×** | `14 B` |
| `5,000 KB` | `449.42 ms` (`8.1 MB/s`, 峰 26 B) | **`145.75 ms`** (`33.5 MB/s`, 峰 14 B) | **3.08×** | `14 B` |

**关于 Rust 优化的客观工程判断**：
1. **在 OpenCode 进程内插件层（HTTP Hook）不建议立即引入原生 Rust FFI/N-API**：模型解码速率约 `0.1–0.5 KB/s`，Node/Bun 纯 ESM 已达 `6.5–8.1 MB/s`（比解码快 >10,000×），引入原生 `.node` 会增加内网老旧 CentOS/RHEL glibc ABI 兼容与多平台分发负担；若未来确需进程内复用单一 Rust 核心，优先评估 **WASM（`wasm32-unknown-unknown`）** 以保持零 ABI 依赖。
2. **在独立网关 / 本地代理 / 服务端层强烈推荐推动 Rust 落地**：
   - **路线 R1（最治本，推动推理平台团队）**：在推理服务端直接集成 DeepSeek 官方 MIT 协议的 **`deepseek-ai/deepseek-recipe`**（Rust 原生，带 Token ID 级特殊符隔离 + 增量 KMP 解析 + 并行分段分词加速）或升级 **vLLM ≥ `v0.23.0`**。
   - **路线 R2（备用进程外代理升级）**：若内网长期保留 `tools/tool_stream_proxy/`（当前为 Python 实现），可将本次已验证的 `rust_transcoder`（或直接引入 `deepseek-recipe`）升级为**单静态二进制 Rust 代理**（类似 `liberty-facts` / `bundle-relay` 的 musl 静态交付），彻底消除 Python GIL 与运行环境依赖，并在多 Chief/多用户共享代理时获得 ~3× 吞吐与确定性极低内存（~14 B/流）。

---

## 6. 服务端修复 vs 客户端适配的清晰能力边界

| 能力项 | 服务端修复（vLLM ≥ 0.23.0 / DeepInfer + `deepseek-recipe`） | 客户端 HTTP Hook 适配（`_build/transport_adapter/`） |
|---|---|---|
| **根治上游网关 60s 504（原生 Tool Calling 整块缓冲）** | **根治**（服务端直出增量 `delta.tool_calls`，无需移除 `tools`） | **临时绕行**（移除 `tools` 改走普通文本流 + 客户端增量转码；仍需内网实机验证 >60s） |
| **Token ID 级区分真实 DSML 与正文中的字面 DSML** | **完整支持**（`SpecialToken` vs `PlainTokens`，零误判、可无损写含 DSML 标签的文件） | **数学不可达**（HTTP SSE 丢失 Token ID；仅能靠围栏扫描防示例误执行，正文内嵌闭合标签必须报错） |
| **防止用户输入/工具结果注入控制 Token** | **完整支持**（输入分段编码，字面特殊符强制降为普通 Token） | **部分防护**（依赖 `[UNTRUSTED_TOOL_OUTPUT]` 边界与转义） |
| **无权改推理集群时的即时可用性** | 依赖基础设施排期与灰度发布 | **立即隔离部署，且自带 Session/Agent 感知** |
| **长期退场机制** | 上线稳定后成为唯一标准路径 | 关闭 `THINKTANK_TRANSPORT_ENABLED` / Profile 切回 `native`，零侵入退场 |

---

## 7. 下一阶段实施计划（P2.4，不修改生产 Runtime）

1. **P2.4.1（隔离适配器收敛，1 天）**：
   - 将已验证的 `IncrementalDsmlTranscoder`（支持 V3.2 / V4 / V4.1 带空格标签 + `fail_closed` 默认策略）合入 `_build/transport_adapter/`，作为 `streamingMode: "incremental"`（保留 `buffered` 做 A/B 对照开关）。
   - 在 `request.mjs` / `codecs/dsml.mjs` 增加 `dsmlDialect: "v41" | "v4" | "v32"`（面向 `dsv4.1-flash-1017-nx14` 默认匹配 V4.1 `<｜DSML｜ calls>` / `<｜DSML｜ invoke>` / `<｜DSML｜ parameter>`，消除模型训练格式与提示词冲突）。
   - 在 `history.mjs` 补齐 `sort_tool_results_by_call_order`，精简 `validation.mjs` 避免与 OpenCode 原生校验双标准冲突。
2. **P2.4.2（内网真机实测门禁，`NOT_TESTED` → `REAL_MODEL_HOST_PASS`）**：
   - 在内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14` 运行 `bench_protocols.py` 与 `incremental` vs `buffered` A/B 实测，重点核验 >60s / >120s 长文件写入、2.5.0 对增量 `delta.tool_calls` 与 HTTP 422 / `retry` Hook 的实际行为、Chief → Builder → Verifier 并发协作与 Compaction 续跑。
3. **P2.4.3（并行推动服务端根治 & Rust 代理选项）**：
   - 将本报告中的 **vLLM `#42878` / `PR #42879` (`v0.23.0`)** 与 **DeepSeek 官方 Rust `deepseek-recipe` (`935817c6`)** 证据提交给内网推理平台管理员，推动服务端根治。
   - 若内网需要跨工具共享代理，基于本阶段 `rust_transcoder`（或 `deepseek-recipe` MIT crate）构建静态 Linux x86_64 Rust 代理二进制替代 Python 版 `tools/tool_stream_proxy/`。
