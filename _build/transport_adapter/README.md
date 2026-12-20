# ThinkTank In-Process HTTP Transport Adapter（`_build/transport_adapter/` 隔离验收版）

面向内网 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 的进程内双向 `http.request` / `http.response` 文本工具协议适配器。

- **严格隔离**：仅部署于独立测试工作区；P2/P3 实机通过前**不合并进 `.opencode/plugins/thinktank-runtime/`**、不修改全局 OpenCode 配置、不删除 `tools/tool_stream_proxy/`、不新增 Agent/Skill。
- **不直接执行任何工具**：仅将模型输出的随机哨兵文本协议流式还原为标准 OpenAI `delta.tool_calls` SSE，所有文件写改与 Shell/Subagent 均由 OpenCode 原生执行器与原生权限/Runtime Guard 接管。
- **零第三方依赖**：纯 Node/Bun 标准 Web Streams（`ReadableStream` / `TransformStream` / `TextDecoder`）。

## 文件结构

- `index.mjs`：沿用已验证通过的 OpenCode 2.5.0 `hook-probe` 平铺导出格式 `{ id, setup }`
- `index.ts`：`@opencode/plugin` `Plugin.define` 入口（若宿主要求 `.ts` 入口使用此文件）
- `adapter.mjs`：Hook 注册、`(provider, model)` 与 `kind` 过滤、3 级并发请求关联（`WeakMap<Request>` → `WeakMap<AbortSignal>` → `(sessionID:kind)` FIFO 队列）、Abort 清理、脱敏遥测
- `request.mjs`：动态提取 `tools` Schema、移除原生 `tools`/`tool_choice`/`parallel_tool_calls`
- `history.mjs`：历史 `assistant.tool_calls` 与 `role: tool` 双向转换（保留原系统提示、Agent 知识、Compaction 摘要与 `reasoning_content`）
- `protocol.mjs`：每请求随机哨兵（`<<<TT_CALL_tok>>>` / `<<<TT_FIELD_tok:field>>>` / `<<<TT_END_tok>>>`）+ 原始未转义正文块 + 动态 Schema 校验
- `sse.mjs`：增量 UTF-8 SSE 行/事件解析器与序列化器
- `response.mjs`：`TransformStream` 增量流式转换、`reasoning_content` 隔离、真实 `usage` 保留、中途断流 `INCOMPLETE_TOOL_CALL` 阻断与耗时统计

## 内网 OpenCode 2.5.0 隔离部署（`tcsh`）

1. 在**独立测试工作区** `.opencode/plugins/transport-adapter/` 放入本目录核心文件（按 2.5.0 实际加载习惯保留 `index.mjs` 或 `index.ts` + 6 个 `.mjs` 模块；不要修改全局 `~/.config/opencode`）。
2. 设置隔离环境变量后启动 OpenCode 2.5.0：

```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_MODEL dsv4.1-flash-1017-nx14
# 可选：限定精确 Provider ID（与 opencode.json 中 provider 键名一致）
# setenv THINKTANK_TRANSPORT_PROVIDER corp_ds
setenv THINKTANK_TRANSPORT_KINDS primary
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p2p3_telemetry.jsonl
```

3. 如需同时测试 50KB 写入与 Runtime V2 Guard 共存，按原方式设置：

```tcsh
setenv THINKTANK_RUNTIME_MODE enforce
setenv THINKTANK_TOOL_STREAM_PROXY 1
setenv THINKTANK_MODEL_PROFILE dsv4.1-flash-1017-nx14
```

## 内网 P2 / P3 实机验收核对点

- **核对遥测**（`/tmp/transport_p2p3_telemetry.jsonl`，不含 API Key 或文件正文）：
  - `step: "request-rewritten"`：`beforeTools > 0`, `afterTools: 0`
  - `step: "response-stream-attached"`：确认 `correlation`（优先 `request_ref`，记录 2.5.0 实际命中路径）
  - `step: "response-stream-summary"`：核对 `upstream_first_sse_ms`、`transformed_first_sse_ms`、`upstream_last_sse_ms`、`upstream_stream_ok`、`local_synthesis_ok`、`tool_calls[].arg_bytes/arg_sha256`、`usage`
  - `step: "tool-executed"`：核对 OpenCode 原生执行器 `tool`、`status`、`tool_exec_ms`
- **P2 实机项**：自主 Read；2,000 / 5,000 / 15,000 / 50,000 字符 Write；至少一次真实生成 >60s 成功落盘；大型 Edit 与 Shell；中途断线确认无半成品落盘且 `incomplete_abort: true`。
- **P3 实机项**：连续 20 轮真实工具调用；Chief → Builder → Verifier 完整链路；两个独立 Chief Session 并发；多个 Subagent 并发；Context Compaction 后继续；原生权限与 Runtime Guard 共存；非目标模型完全不进入改写。

## 本地离线与 2.6.4 宿主验证命令

```bash
node tests/test-protocol.mjs
node tests/test-adapter.mjs
python3 -B -m unittest -v tests/test_opencode_264_host.py
```

## 回退

退出测试 OpenCode，删除测试工作区 `.opencode/plugins/transport-adapter/`，并执行：

```tcsh
unsetenv THINKTANK_TRANSPORT_ENABLED
unsetenv THINKTANK_TRANSPORT_MODEL
unsetenv THINKTANK_TRANSPORT_PROVIDER
unsetenv THINKTANK_TRANSPORT_TELEMETRY
```
