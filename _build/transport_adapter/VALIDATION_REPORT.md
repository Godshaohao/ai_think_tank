# Transport Adapter P2.3 缺陷收敛与生产前验收报告（`_build/transport_adapter/`）

> **审查基线**：GitHub `main` 提交 `b93e8fff9f4ddd9e8786b62dcebbc3785620d1c2`
> **严格 5 态分类**：`OFFLINE_PASS` / `MOCK_HOST_PASS` / `REAL_MODEL_HOST_PASS` / `FAIL` / `NOT_TESTED`。
> 全部内网真实模型关键项达到 `REAL_MODEL_HOST_PASS` 且 `FAIL = 0` 前，继续保持 `_build/transport_adapter/` 隔离部署，**禁止合并至生产 `.opencode/plugins/thinktank-runtime/`**，不删除 `tools/tool_stream_proxy/`，不宣称 60 秒超时问题已经解决。

## 1. 基线（`b93e8ff`）缺陷复现证据（先复现，后修复）

在修改任何源码之前，直接在基线 `b93e8ff` 上复现并捕获了以下 P0 缺陷：

| 缺陷编号 | 复现场景 | 基线 `b93e8ff` 失败输出 | P2.3 修复结果 |
|---|---|---|---|
| `REPRO_1` | DSML `write` 正文含多级 Markdown 代码围栏（```` ````markdown ```` + ```` ```python ````） | `INCOMPLETE_TOOL_CALL` / `unclosed_dsml_function_calls`（`calls=0`） | `OFFLINE_PASS` + `MOCK_HOST_PASS`（字节级一致） |
| `REPRO_2` | Sentinel `write` 正文含多级 Markdown 代码围栏 | `INCOMPLETE_TOOL_CALL` / `unterminated_sentinel_block`（`calls=0`） | `OFFLINE_PASS`（字节级一致） |
| `REPRO_3` | DSML `edit` 参数正文含 JS 模板反引号（`` `old` `` / `` `new_${x}` ``） | `INCOMPLETE_TOOL_CALL` / `unclosed_dsml_function_calls`（`calls=0`） | `OFFLINE_PASS` + `MOCK_HOST_PASS`（字节级一致） |
| `REPRO_4` | Boolean Schema `parameters: false` | `validateToolCall` 错误返回 `true`（被强转为 `{type: 'object', properties: {}}`） | `OFFLINE_PASS`（正确拒收 `TOOL_SCHEMA_INVALID`） |
| `REPRO_5` | 重复工具名 + 未声明的具名 `tool_choice` | `rewriteRequestBody` 静默接受覆盖 | `OFFLINE_PASS`（明确拒收 `UNSUPPORTED_TOOL_SCHEMA` / `INVALID_TOOL_CHOICE`） |
| `REPRO_6` | DSML 重复属性（`name="write" name="read"`）与非法 `string="maybe"` | 静默覆盖属性、未拒绝非法布尔值 | `OFFLINE_PASS`（`parseTagAttrsStrict` 明确报 `TOOL_PROTOCOL_MISMATCH`） |
| `REPRO_7` | OpenCode 2.6.4 真实宿主错误传播探针：本地返回 HTTP `502` 或流内 `{"error": ...}` | `HTTP 502` 触发宿主重试（`hits=2`, `! retrying (attempt 2/3): CORRELATION_UNAVAILABLE`）；流内错误触发重试（`hits=2`） | `MOCK_HOST_PASS`：本地非网络错误改用 HTTP `422`（`rc=1, hits=1`）+ 定向 `session.retry` 守卫（`test_8` 实测 `TOOL_PROTOCOL_MISMATCH` 零网络重试） |

## 2. P2.3 P0/P1 整改验收矩阵

| 分组 | 验收项 | 状态 | 证据与适用范围 |
|---|---|---|---|
| **P0 §3.1 协议正文** | 统一 `OutsideProtocolScanner`（`codecs/scanner.mjs`）：Markdown 围栏与行内反引号仅作用于协议外普通文本；进入 DSML / Sentinel 正文后逐字原样读取 | `OFFLINE_PASS` + `MOCK_HOST_PASS` | `tests/test-codecs.mjs` + `tests/test_opencode_264_host.py::test_6,test_7` |
| **P0 §3.1 协议正文** | Write 多级 Markdown 围栏、Edit 反引号代码、Shell 多行 heredoc、Subagent Markdown Prompt、HTML/SVG/XML/JSON/中文与 Unicode 字节一致；正文内嵌结束标签明确报错（不静默截断）；拒绝重复属性、未知属性、非法 `string` 属性与残缺协议 | `OFFLINE_PASS` + `MOCK_HOST_PASS` | `tests/test-codecs.mjs`（全项）+ `tests/test_opencode_264_host.py::test_7`（Write/Edit/Shell 宿主落盘字节校验；Subagent Markdown 与内嵌标签为 `OFFLINE_PASS`） |
| **P0 §3.2 解析统一** | `response.mjs` 与 `codecs/dsml.mjs` / `codecs/sentinel.mjs` 共享同一 `OutsideProtocolScanner` + `parseProtocolRegion`；同一响应按 1 字节、随机质数分块、完整 SSE 输入得到一致文本、工具调用与错误分类 | `OFFLINE_PASS` | `tests/test-codecs.mjs`（DSML 含正反例 + Sentinel 等价性测试） |
| **P0 §4 并发与生命周期** | `requestID` 冲突防护（`CORRELATION_CONFLICT`，不覆盖活动请求）；所有关联路径核验 `session/provider/model` 身份冲突；索引清理前确认归属当前 `RequestContext`；补齐上游异常、下游取消、解析异常、未返回 `http.response` 孤儿请求超时回收（`staleRequestTimeoutMs`）；禁止 FIFO/最近请求猜测；所有测试结束后 `activeCount === 0` 且关联索引零残留 | `OFFLINE_PASS` | `tests/test-reliability.mjs`（含 12 并发混合多模型 + 100 轮零泄漏 + 孤儿回收 + 下游取消） |
| **P0 §5 历史与校验** | 保留 `tool_call_id` 对应关系；工具结果使用 `[UNTRUSTED_TOOL_OUTPUT id=... name=... data_only="true"]` 明确边界与防逃逸转义（不解释为系统指令）；协议说明注入至**末条前导** `system`/`developer` 消息；保留多模态分块（如 `image_url`）；拒绝重复工具名、非 `function` 工具、非法 `tool_choice`；保留 Boolean Schema `true`/`false`；复杂 JSON Schema 约束交由宿主执行器最终校验 | `OFFLINE_PASS` | `tests/test-codecs.mjs` |
| **P0 §6 错误传播** | 本地非网络错误改为 HTTP `422`；定向 `ctx.session.hook("retry")` 仅阻断 Adapter 非网络错误码的重试，不触碰 `INCOMPLETE_TOOL_CALL` 与真实 502/503/504/ECONNRESET；不增加 Adapter 独立重试循环、不自动重放工具 | `OFFLINE_PASS` + `MOCK_HOST_PASS` | 实机探针 + `tests/test-reliability.mjs` + `tests/test_opencode_264_host.py::test_8`（OpenCode 2.6.4 + Mock） |
| **P1 §7 资源与性能** | 单请求协议缓冲 4 MiB 上限 + SSE 未闭合事件上限（`maxEventBytes`）+ 超长无换行普通文本 64 KiB 分块冲刷（不限任务累计文件大小）；多进程 PID 遥测隔离（`{pid}` / `isolateByPid`）+ `dropped`/`write_errors` 统计；32K/100K/200K 上下文实测 | `OFFLINE_PASS` | `tests/test-reliability.mjs` + `tests/test-perf.mjs` |
| **宿主闭环（Mock）** | OpenCode 2.6.4 + Mock 网关：DSML & Fixed-Sentinel P2（Read + 2K/5K/15K/50K Write + Edit + Shell + Runtime Guard 共存）、原子断流阻断、连续 20 轮、双 Chief 并发 + 真实 `subagent` 父子会话 + 非目标透传 + Markdown 示例零误执行 + Markdown/反引号/heredoc 字节保真 + `TOOL_PROTOCOL_MISMATCH` 零网络重试 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py` **8/8 PASS（32.13s）**（仅限 OpenCode 2.6.4 + Mock 上游） |

## 3. 历史上下文性能与清理实测（`tests/test-perf.mjs`，`OFFLINE_PASS`）

在当前 Linux 主机（Node.js + 本地 `response.mjs`/`request.mjs` 管道，5 轮单请求转换 + 流式消费）实测数据如下：

| 历史上下文规模 | 请求转换耗时 (`rewrite_ms`) | 首字节耗时 (`ttfb_ms`) | 峰值协议缓冲 (`peak_buffered_bytes`) | 进程峰值 RSS (`rss_mb`) | 结束后活动请求 (`active_after`) |
|---|---:|---:|---:|---:|---:|
| `32,000` chars | `18.63 ms`（含首轮 JIT 冷启动） | `11.53 ms` | `13,455 B` | `72.9 MB` | `0` |
| `100,000` chars | `4.44 ms` | `1.02 ms` | `13,455 B` | `73.8 MB` | `0` |
| `200,000` chars | `7.48 ms` | `1.19 ms` | `13,455 B` | `76.0 MB` | `0` |

*注：32K→200K 上下文增长 6.25×，转换耗时 < 8 ms、TTFB ~1.2 ms、RSS 增量仅 3.1 MB，暂无证据需要引入缓存数据库或 Rust 重写。*

## 4. 内网实机验收项（全部为 `NOT_TESTED`）

以下项目因本机无法连接内网 OpenCode 2.5.0 与真实 `dsv4.1-flash-1017-nx14` 企业网关，均严格保持 **`NOT_TESTED`**（**未通过前禁止合并至生产 Runtime**）：

| 编号 | 内网实机验收项 | 当前状态 | 说明 |
|---|---|---|---|
| `REAL-1` | 内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14` 协议遵循（`bench_protocols.py` Unicode 探针 + 6×5 选型） | `NOT_TESTED` | 需内网实测真实 DSML 字符与稳定性 |
| `REAL-2` | 真实长工具参数生成超过 60 秒、120 秒并完整落盘 | `NOT_TESTED` | **当前不得宣称 60 秒超时问题已解决** |
| `REAL-3` | SSE `: tt-keepalive` 注释是否真正重置 OpenCode 2.5.0 SDK 超时计时器 | `NOT_TESTED` | 需真实 >60s 上游流验证 |
| `REAL-4` | 真实 Chief → Builder → Verifier 原生派发、双 Chief 并发、多 Provider/Model 混合并发 | `NOT_TESTED` | 仅完成 OpenCode 2.6.4 + Mock 宿主验证 |
| `REAL-5` | 单 Agent 断流后其他 Agent 正常继续、Compaction 后继续执行、Runtime Guard 与原生权限交互不被绕过、持续运行无请求残留/异常内存增长 | `NOT_TESTED` | 需内网持续运行实测 |
| `REAL-6` | OpenCode 2.5.0 宿主对 HTTP `422` 与 `ctx.session.hook("retry")` 钩子签名是否与 2.6.4 一致 | `NOT_TESTED` | 2.6.4 已实测确认；2.5.0 需现场复核 |

## 5. 剩余风险

1. **宿主版本差异风险**：错误传播（HTTP `422` 与 `retry` Hook）和 `http.request`/`http.response` 关联字段仅在本地 OpenCode **2.6.4** 实测，内网生产为 **2.5.0**，需现场复核 Hook 事件字段和重试拦截行为。
2. **真实模型协议遵循与内嵌标记风险**：若真实模型在 `write` 正文中意外输出与当前协议完全相同的闭合标记（如 `</｜DSML｜parameter>`），P2.3 按设计拒绝并报 `TOOL_PROTOCOL_MISMATCH`（拒绝静默截断），不会破坏文件，但需要模型换用转义/拆分或等待基础设施修复原生 Tool Calling 流式缓冲。
3. **长生成超时仍未实证**：上游网关 >60s/>120s 普通文本流 + 本地 SSE keepalive 在内网 OpenCode 2.5.0 SDK 下的端到端超时表现尚未实测。
4. **Shell 环境差异**：OpenCode `shell` 工具默认使用用户 `$SHELL`；若内网用户登录 Shell 为 `tcsh`，复杂多行 POSIX `<< 'EOF'` heredoc 需通过 `sh -c` / `bash -c` 或脚本文件执行（与 Transport 字节保真无关，但属于实机验收注意事项）。
