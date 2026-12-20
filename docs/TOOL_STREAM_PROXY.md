# 模型级传输兼容：Model Capability Profile 与本地透明 Tool-Stream 代理

面向工具参数被上游网关/推理框架整块缓冲而触发固定 60 秒 `504` 的模型（如 `dsv4.1-flash-1017-nx14`），采用**模型感知传输适配**而非全局缩减 Prompt 或把 Write 切成碎片：

- **不新增 Agent、Skill 或独立 OpenCode 插件**；维持 13 Agent / 37 Skill 与单一 Runtime V2 入口。
- **正常模型零影响**：仅命中 `policy.json` 中 `model_profiles`（`tool_argument_streaming: "buffered"` 且 `long_content_transport: "text_stream"`）且携带 `tools` 的请求走文本协议转换；其余模型、无 `tools` 请求及非 chat 路由全部原样字节透传。
- **保留原生体验**：OpenCode 继续收发标准 OpenAI `delta.tool_calls` SSE，保留原会话上下文、原生 `Read/Write/Edit/Shell/Subagent`、原生 `permissions` 与 Runtime V2 审计。

## 1. Phase 0：内网实测探针（先定性，再上代理）

零依赖单脚本：`tools/transport_diagnostics/probe_tool_stream.py`。

```bash
# bash
export OPENAI_API_KEY="<内网密钥>"
python3 -B tools/transport_diagnostics/probe_tool_stream.py \
  --base-url https://<内网网关>/v1 \
  --model dsv4.1-flash-1017-nx14 \
  --target-chars 10000 \
  --json-out /tmp/probe_ds1017.json
```

```tcsh
# tcsh / csh
setenv OPENAI_API_KEY "<内网密钥>"
python3 -B tools/transport_diagnostics/probe_tool_stream.py \
  --base-url https://<内网网关>/v1 \
  --model dsv4.1-flash-1017-nx14 \
  --target-chars 10000 \
  --json-out /tmp/probe_ds1017.json
```

脚本依次实测 4 组对照：
1. `1_tools_text_only`：携带 `tools` 但要求只输出长文本；
2. `2_tool_choice_none`：携带 `tools` + `tool_choice: "none"`；
3. `3_no_tools_text`：彻底移除 `tools` 输出长文本；
4. `4_sentinel_protocol`：移除 `tools`，实测目标模型对「每请求随机哨兵 + 原始未转义正文块」协议输出 10KB Python 代码的解析率、语法正确率、首字节与最大事件间隔。

> 若内网使用自签证书，追加 `--insecure`。脚本永不打印 API Key。

## 2. 启动本地透明代理（仅监听 `127.0.0.1`）

```tcsh
# tcsh / csh（后台或独立终端启动）
setenv PYTHONPATH tools
python3 -B -m tool_stream_proxy \
  --upstream https://<内网网关>/v1 \
  --host 127.0.0.1 \
  --port 18080 \
  --provider corp_ds
```

就绪检查（零敏感信息）：

```bash
curl -s http://127.0.0.1:18080/health
```

## 3. OpenCode 接入配置与 Runtime V2 联动

将 `opencode.json` 中对应内网 provider 的 `baseURL` 指向本地代理即可（其他 provider 不变）：

```json
{
  "provider": {
    "corp_ds": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:18080/v1",
        "apiKey": "{env:OPENAI_API_KEY}"
      },
      "models": {
        "dsv4.1-flash-1017-nx14": {
          "name": "DeepSeek Flash 1017",
          "tool_call": true,
          "limit": { "context": 600000, "output": 65536 }
        }
      }
    }
  }
}
```

启动 OpenCode 时同时开启代理标记（供 Runtime V2 识别 `generation_override` 与 `retry` 口径）：

```tcsh
setenv THINKTANK_RUNTIME_MODE enforce
setenv THINKTANK_TOOL_STREAM_PROXY 1
setenv THINKTANK_MODEL_PROFILE dsv4.1-flash-1017-nx14
```

- **单次写入上限**：`policy.json` 的 `model_profiles["dsv4.1-flash-1017-nx14"].generation_override` 将 `write` 放宽至 `256 KiB`（`edit` `128 KiB`），使 50KB HTML 经文本流代理后不再被默认 32 KiB 拦截；其他默认模型仍保持 `32 KiB`。
- **60 秒缓冲 504 重试策略**：未开代理（`proxyActive=false`）且遇到接近 `observed_gateway_timeout_ms`（>= 80%）的 504 时，`retry.mjs` 立即停止无效重试并标注 `DETERMINISTIC_BUFFERED_TIMEOUT`；快速瞬时 504（如 3 秒）仍按正常指数退避重试。
- **断流保护**：上游若在 `<<<TT_CALL_...>>>` 未闭合前断流，代理绝不输出 `finish_reason: "tool_calls"` 或 `[DONE]`，而是输出显式传输错误，确保绝不向工作区写入半截文件。

## 4. 一键退场（网关修复原生 `tool_stream` 后）

将 `opencode.json` 中的 `baseURL` 改回原内网网关地址、关闭 `tool_stream_proxy` 进程并取消 `THINKTANK_TOOL_STREAM_PROXY`，无需修改任何 Agent 或 Skill。
