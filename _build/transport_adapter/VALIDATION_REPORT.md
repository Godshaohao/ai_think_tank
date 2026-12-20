# Transport Adapter P2.2 多 Agent 并发与兼容性验收报告（`_build/transport_adapter/`）

> **严格 5 态分类**：`OFFLINE_PASS` / `MOCK_HOST_PASS` / `REAL_MODEL_HOST_PASS` / `FAIL` / `NOT_TESTED`。
> 全部关键实机项达到 `REAL_MODEL_HOST_PASS` 且 `FAIL = 0` 前，继续保持隔离部署，不删除本地代理，不合并至生产 `.opencode/plugins/thinktank-runtime/`。

## 1. P2.2 P0/P1 整改验收矩阵

| 优先级 | 验收项 | 状态 | 证据与适用范围 |
|---|---|---|---|
| **P0 并发** | 两个请求共享同一个 `AbortSignal` 时不误关联（缺 Request ID/引用时报 `CORRELATION_AMBIGUOUS`，原请求状态不受损） | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P0 并发** | 稳定 `requestID` > `Request` 引用 > 1对多 `AbortSignal` 关联；彻底禁止 FIFO 猜测；移除计数器重复扣减漏洞（改用 `Set<RequestContext>`） | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P0 并发** | 重复 `http.response` Hook 幂等忽略；`signal_ref` 消费后清理原 `byRequest`；统一请求生命周期（`REGISTERED→ATTACHED→STREAMING→VALIDATED→COMPLETED/FAILED/CANCELLED`）且清理幂等 | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P0 并发** | 单请求取消、单 Agent 协议失败互不影响其他并发 Agent；原生与改写模型混合并发互不干扰 | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P0 协议** | 无歧义 DSML 兼容（全/半角竖线、`calls`/`function_calls`、空行缩进、属性乱序、单双引号）；Write/Edit 正文原样保真 | `OFFLINE_PASS` | `tests/test-codecs.mjs` |
| **P0 协议** | Markdown 围栏代码块（```` ``` ```` / `~~~`）与行内反引号中的完整/残缺 DSML 示例不误执行、不误报协议错误 | `OFFLINE_PASS` + `MOCK_HOST_PASS` | `tests/test-codecs.mjs` + `tests/test_opencode_264_host.py::test_6`（OpenCode 2.6.4 + Mock） |
| **P0 协议** | 保留 `tool_choice`（`none`/`required`/具名）与 `parallel_tool_calls: false` 语义约束 | `OFFLINE_PASS` | `tests/test-codecs.mjs` + `tests/test-reliability.mjs` |
| **P0 协议** | 错误分类隔离（`protocol.mismatch` / `protocol.schema_invalid` / `protocol.incomplete_call` / `adapter.infrastructure` / `adapter.resource_limit` / `provider.transport`）；结构预校验补齐键序无关 `enum`/`const`、`allOf`/`not`/`pattern`/`exclusiveMinimum`/`uniqueItems`/Boolean Schema 与 `$ref` 透传 | `OFFLINE_PASS` | `tests/test-codecs.mjs` + `tests/test-reliability.mjs` |
| **P1 流式** | 普通文本与 `reasoning_content` 实时透传（首块早于上游 EOF 到达）；仅缓冲未围栏协议块并完整校验后原子提交 | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P1 资源** | 有界非阻塞异步遥测队列 + 10 MiB 自动轮转 + `active_requests`/`rss_mb`/`buffered_bytes`/`request_elapsed_ms`/`cleanup_ok` | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **P1 并发** | 4 Chief + 8 Subagent（12 并发混合多 Provider/Model Profile：`dsml` / `fixed-sentinel` / `native`）+ 连续 100 轮零泄漏（`active_requests === 0`） | `OFFLINE_PASS` | `tests/test-reliability.mjs` |
| **宿主闭环（Mock）** | OpenCode 2.6.4 + Mock 网关：DSML & Fixed-Sentinel P2（Read + 2K/5K/15K/50K Write + Edit + Shell + Runtime Guard 共存）、原子断流阻断多调用、连续 20 轮 DSML、双 Chief 并发 + 真实 `subagent` 父子会话 + 非目标透传 + Markdown DSML 零误执行 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py` **6/6 PASS（26.8s）**（仅限 OpenCode 2.6.4 + Mock 上游） |
| **真实宿主 keepalive** | SSE `: tt-keepalive` 注释在超过 60 秒长生成时是否真正重置 OpenCode 2.5.0 SDK 超时计时器 | `NOT_TESTED` | 需在内网 OpenCode 2.5.0 + 真实长生成实测验证 |
| **内网真机 Stage 1 + Stage 4** | 内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14`：`bench_protocols.py` 原始 DSML Unicode 实测与 6×5 协议选型、真实 >60s 生成、双 Chief + 多 Builder + Verifier 并发协作、Compaction 后继续、原生权限交互确认 | `NOT_TESTED` | 本机无法直连内网 OpenCode 2.5.0 与企业网关；需现场实测转为 `REAL_MODEL_HOST_PASS` |
