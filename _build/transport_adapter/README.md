# ThinkTank In-Process HTTP Transport Adapter（P2.2 多 Agent / 多 Session 并发与兼容性隔离版）

严格隔离于 `_build/transport_adapter/`：不合并至生产 `.opencode/plugins/thinktank-runtime/`、不改全局 OpenCode 配置、不删 `tools/tool_stream_proxy/`、不新增 Agent/Skill 或任务控制器。

**设计原则**：协议严格、格式兼容、请求隔离、任务调度自由。本层只负责 HTTP/SSE 协议转换、请求级隔离与流完整性，绝不接管 Agent 调度、任务归属、Goal 状态或独立网络重试。

## 模块结构

```text
_build/transport_adapter/
├── index.mjs / index.ts      # 2.5.0 平铺导出 / @opencode/plugin 入口
├── adapter.mjs               # 多 Provider/Model Profile 路由、稳定 RequestID/Request/1对多 AbortSignal 关联、显式生命周期与幂等清理、重复 Response Hook 幂等忽略
├── request.mjs               # 动态提取完整 Tool Schema、保留 tool_choice 与 parallel_tool_calls 语义
├── history.mjs               # 按选定 Codec 双向转换 assistant.tool_calls 与 role:tool
├── response.mjs              # 普通文本与 Markdown 代码块实时透传 + 仅缓冲未围栏协议块（4 MiB 上限）+ 完整校验后原子提交 + 错误分类隔离
├── sse.mjs                   # 严格 UTF-8 增量 SSE 解析（识别截断/未闭合行）
├── telemetry.mjs             # 有界非阻塞异步遥测队列、批量写入、10 MiB 自动轮转、记录并发数/缓冲/RSS/耗时
├── validation.mjs            # 结构预校验（键序无关 enum/const、allOf/anyOf/oneOf/not、pattern、排他上下界、uniqueItems、Boolean Schema、$ref 交由宿主执行器）
├── codecs/
│   ├── index.mjs             # 显式单请求 Codec 选择（dsml | sentinel | fixed-sentinel）
│   ├── markdown.mjs          # Markdown 围栏（``` / ~~~）与行内反引号切分器（防止文档/日志示例误执行）
│   ├── dsml.mjs              # DeepSeek DSML Codec（兼容全角/半角竖线、calls/function_calls、空行缩进、属性乱序、单双引号；绝不篡改 Write/Edit 正文）
│   └── sentinel.mjs          # 随机 / 固定 Sentinel Codec（检出非围栏 DSML 直接报错）
├── bench_protocols.py        # 第一阶段：真模型 DSML Unicode 探针 + 6×5 协议选型对照脚本
└── tests/
    ├── test-codecs.mjs
    ├── test-reliability.mjs
    └── test_opencode_264_host.py
```

## 多 Provider / Model 配置方式

### 方式 A：单模型快速启用（`tcsh`）
```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_MODEL dsv4.1-flash-1017-nx14
setenv THINKTANK_TRANSPORT_CODEC dsml
setenv THINKTANK_TRANSPORT_DSML_BAR fullwidth
# setenv THINKTANK_TRANSPORT_PROVIDER corp_ds
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p22_telemetry.jsonl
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

## 错误分类（不再全部归入 `provider.transport`）

| 错误码 (`code`) | 错误类别 (`type`) | 期望上层处理 |
|---|---|---|
| `TOOL_PROTOCOL_MISMATCH` | `protocol.mismatch` | 模型重新表达工具动作（非网络故障） |
| `TOOL_SCHEMA_INVALID` | `protocol.schema_invalid` | 模型修正参数（非网络故障） |
| `INCOMPLETE_TOOL_CALL` | `protocol.incomplete_call` | 确认零执行后重新生成 |
| `CORRELATION_UNAVAILABLE` / `CORRELATION_AMBIGUOUS` | `adapter.infrastructure` | Adapter 宿主契约故障，阻断串扰 |
| `BUFFER_LIMIT_EXCEEDED` | `adapter.resource_limit` | 单请求缓冲超限，拆小单次输出 |
| `UPSTREAM_TRANSPORT_ERROR` | `provider.transport` | 交由既有 Runtime Retry 处理 |

## 本地回归命令

```bash
node _build/transport_adapter/tests/test-codecs.mjs
node _build/transport_adapter/tests/test-reliability.mjs
python3 -B -m unittest -v _build/transport_adapter/tests/test_opencode_264_host.py
```
