# ThinkTank In-Process HTTP Transport Adapter（P2.3 缺陷收敛与生产前验收隔离版）

严格隔离于 `_build/transport_adapter/`：不合并至生产 `.opencode/plugins/thinktank-runtime/`、不改全局 OpenCode 配置、不删 `tools/tool_stream_proxy/`、不新增 Agent/Skill 或任务控制器。

**设计原则**：协议严格、格式兼容、请求隔离、任务调度自由。本层只负责 HTTP/SSE 协议转换、请求级隔离与流完整性，绝不接管 Agent 调度、任务归属、Goal 状态或独立网络重试。

## 模块结构

```text
_build/transport_adapter/
├── index.mjs / index.ts      # 2.5.0 平铺导出 / @opencode/plugin 入口
├── adapter.mjs               # 多 Provider/Model Profile 路由、requestID 冲突防护、身份冲突核验、索引归属校验清理、孤儿请求超时回收、HTTP 422 本地非网络错误与定向 retry Hook 守卫
├── request.mjs               # 严格提取 Tool Schema（拒重复工具名/非 function 工具/非法 tool_choice）、记录 rewriteMs
├── history.mjs               # 保留 tool_call_id 对应关系、[UNTRUSTED_TOOL_OUTPUT] 边界转义（防注入系统指令）、末条前导 system/developer 注入、保留多模态分块
├── response.mjs              # 复用 OutsideProtocolScanner 统一增量与完整解析、实时透传普通文本与围栏示例、仅缓冲协议块（4 MiB 上限）、记录 peak_buffered_bytes 与异常生命周期兜底
├── sse.mjs                   # 严格 UTF-8 增量 SSE 解析 + 单事件缓冲上限（maxEventBytes）防 OOM
├── telemetry.mjs             # 多进程 PID 隔离（{pid} / isolateByPid）、有界非阻塞异步队列、10 MiB 轮转、统计 dropped / write_errors / active_requests / rss_mb / rewrite_ms / ttfb_ms / peak_buffered_bytes
├── validation.mjs            # 部分结构预校验（保留 Boolean Schema true/false、键序无关 enum/const、allOf/anyOf/oneOf/not、pattern、排他上下界、uniqueItems；$ref/复杂约束显式交由宿主执行器最终校验）
├── codecs/
│   ├── index.mjs             # 显式单请求 Codec 选择（dsml | sentinel | fixed-sentinel）
│   ├── scanner.mjs           # 统一 Protocol-First / Markdown-Outside-Only 增量状态机（协议外识别围栏/反引号；进入协议正文后严格逐字原样读取；超长无换行普通文本 64 KiB 分块冲刷）
│   ├── dsml.mjs              # DeepSeek DSML Codec（复用 scanner.mjs；严禁重复属性/非法 string 属性/参数正文内嵌结束标签静默截断；正文 100% 字节保真）
│   └── sentinel.mjs          # 随机 / 固定 Sentinel Codec（复用 scanner.mjs；正文内嵌结束哨兵明确报错；检出非围栏 DSML 直接报错）
├── bench_protocols.py        # 第一阶段：真模型 DSML Unicode 探针 + 6×5 协议选型对照脚本
└── tests/
    ├── test-codecs.mjs       # 协议正确性、Markdown/反引号/heredoc/Unicode 保真、单字节/随机分块/整块等价、历史与 Schema 边界测试
    ├── test-reliability.mjs  # 并发隔离、requestID/身份冲突、孤儿回收、下游取消、HTTP 422/retry 守卫、SSE 上限、PID 遥测隔离测试
    ├── test-perf.mjs         # 32K / 100K / 200K 历史上下文性能与内存清理基准
    └── test_opencode_264_host.py  # OpenCode 2.6.4 + Mock 网关端到端宿主测试（含 Markdown/反引号/heredoc 与协议错误零重试验证）
```

## 多 Provider / Model 配置方式

### 方式 A：单模型快速启用（`tcsh`）
```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_MODEL dsv4.1-flash-1017-nx14
setenv THINKTANK_TRANSPORT_CODEC dsml
setenv THINKTANK_TRANSPORT_DSML_BAR fullwidth
# setenv THINKTANK_TRANSPORT_PROVIDER corp_ds
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p23_{pid}.jsonl
```

### 方式 B：多模型 / 多 Provider Profile（JSON 字符串或文件路径）
```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_PROFILES /path/to/transport_profiles.json
```
`transport_profiles.json` 示例（其他未命中模型自动保持 `native` 原生透传）：
```json
{
  "profiles": [
    { "provider": "corp_ds", "model": "dsv4.1-flash-1017-nx14", "mode": "text-tool", "codec": "dsml", "dsmlBar": "fullwidth" },
    { "provider": "corp_alt", "model": "alt-buffered-model", "mode": "text-tool", "codec": "fixed-sentinel" },
    { "provider": "other_provider", "model": "other_model", "mode": "native" }
  ]
}
```

## 错误分类与宿主传播契约

实测 OpenCode 2.6.4 宿主会**自动重试 HTTP 502** 及流内 `{"error": ...}`；因此 P2.3 将本地非网络错误统一改为 **HTTP `422`**（非流式）并在 `ctx.session.hook("retry")` 仅针对本 Adapter 明确标识的非网络错误码（`TOOL_PROTOCOL_MISMATCH`、`TOOL_SCHEMA_INVALID`、`UNSUPPORTED_TOOL_SCHEMA`、`INVALID_TOOL_CHOICE`、`CORRELATION_*`、`BUFFER_LIMIT_EXCEEDED`、`SSE_EVENT_TOO_LARGE`）阻断无意义网络重试，**绝不干预** `INCOMPLETE_TOOL_CALL` 或真实上游 502/503/504/ECONNRESET。

| 错误码 (`code`) | 错误类别 (`type`) | 宿主传输状态 | 期望上层处理 |
|---|---|---|---|
| `TOOL_PROTOCOL_MISMATCH` | `protocol.mismatch` | SSE 错误 + 禁网络重试 | 模型重新表达工具动作（非网络故障） |
| `TOOL_SCHEMA_INVALID` | `protocol.schema_invalid` | SSE 错误 + 禁网络重试 | 模型修正参数（非网络故障） |
| `UNSUPPORTED_TOOL_SCHEMA` / `INVALID_TOOL_CHOICE` | `protocol.unsupported_schema` / `protocol.invalid_tool_choice` | HTTP `422` | 拒绝不合法请求配置，不触发网络重试 |
| `INCOMPLETE_TOOL_CALL` | `protocol.incomplete_call` | SSE 错误（允许宿主按策略处理） | 确认零执行后重新生成 |
| `CORRELATION_UNAVAILABLE` / `CORRELATION_AMBIGUOUS` / `CORRELATION_CONFLICT` | `adapter.infrastructure` | HTTP `422` | Adapter 宿主契约/冲突故障，阻断串扰 |
| `BUFFER_LIMIT_EXCEEDED` / `SSE_EVENT_TOO_LARGE` | `adapter.resource_limit` | HTTP `422` / SSE 错误 + 禁网络重试 | 单请求/单事件缓冲超限，不限制累计任务输出 |
| `UPSTREAM_TRANSPORT_ERROR` | `provider.transport` | 保留上游状态 | 交由既有 Runtime Retry 处理 |

## 本地回归与性能命令

```bash
node _build/transport_adapter/tests/test-codecs.mjs
node _build/transport_adapter/tests/test-reliability.mjs
node _build/transport_adapter/tests/test-perf.mjs
python3 -B -m unittest -v _build/transport_adapter/tests/test_opencode_264_host.py
```
