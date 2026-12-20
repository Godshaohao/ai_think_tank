# ThinkTank In-Process HTTP Transport Adapter（P2.1 协议解耦与可靠性加固隔离版）

面向内网 OpenCode 2.5.0 + `dsv4.1-flash-1017-nx14` 的进程内 `http.request` / `http.response` 适配器（`_build/transport_adapter/` 严格隔离，未合并至生产 Runtime，不改全局配置，不删本地代理，不增 Agent/Skill）。

## 模块结构（协议层与传输层解耦）

```text
_build/transport_adapter/
├── index.mjs / index.ts      # 2.5.0 实证平铺导出 / @opencode/plugin 入口
├── adapter.mjs               # Hook 注册、模型过滤、严格 Request/AbortSignal 关联（已删 FIFO 猜测）
├── request.mjs               # 动态提取完整 Tool Schema、按选定 Codec 改写请求并移除原生 tools
├── history.mjs               # 按选定 Codec 双向转换 assistant.tool_calls 与 role:tool
├── response.mjs              # Phase-1 正确性优先：4MiB 有界缓冲 + 完整校验后再原子提交原生 tool_calls
├── sse.mjs                   # 严格 UTF-8 增量 SSE 解析（识别截断/未闭合行）
├── validation.mjs            # 递归 JSON Schema 校验（嵌套对象/数组/enum/anyOf/oneOf/数值长度约束）
├── codecs/
│   ├── index.mjs             # 显式按请求选定 Codec：dsml | sentinel | fixed-sentinel
│   ├── dsml.mjs              # DeepSeek DSML Codec（支持全角 ｜ U+FF5C 与 ASCII |，防普通 XML 误执行）
│   └── sentinel.mjs          # 随机 / 固定 Sentinel Codec（检出 DSML 漂移直接报错，绝不静默成功）
├── bench_protocols.py        # 第一阶段：真模型 DSML Unicode 探针 + 6×5 协议选型对照脚本
└── tests/
    ├── test-codecs.mjs
    ├── test-reliability.mjs
    └── test_opencode_264_host.py
```

## 第一阶段（内网必先执行）：真模型 DSML Unicode 核查与 6×5 协议选型

> 严禁以单次成功或 Mock 结果作为协议选型依据。脚本永不打印 API Key 或完整敏感正文。

1. **抓取真实 DSML 原始字符与 Unicode code point（`U+FF5C` 全角竖线 vs `U+007C` ASCII 竖线）**：

```tcsh
setenv OPENAI_API_KEY "<轮换后的新内网密钥>"
python3 -B _build/transport_adapter/bench_protocols.py \
  --base-url https://<内网网关>/v1 \
  --model dsv4.1-flash-1017-nx14 \
  --mode inspect-dsml \
  --json-out /tmp/dsml_unicode_inspect.json
```

2. **6 组协议配置 × 5 类工具 + 1 组普通 XML 误执行对照（先 `--runs 3` 快速筛选，优胜方案再跑 `--runs 10` / `--runs 30`）**：

```tcsh
python3 -B _build/transport_adapter/bench_protocols.py \
  --base-url https://<内网网关>/v1 \
  --model dsv4.1-flash-1017-nx14 \
  --mode matrix \
  --runs 3 \
  --dsml-bar fullwidth \
  --json-out /tmp/protocol_matrix_r3.json
```

> 可追加 `--host-system-file <真实 OpenCode System Prompt 文件>` 隔离验证宿主提示词与 Code Mode 语法冲突；若内网使用自签证书追加 `--insecure`。

## 第四阶段：内网 OpenCode 2.5.0 隔离宿主接入（`tcsh`）

将 `_build/transport_adapter/` 核心文件（`index.mjs`/`index.ts`、`adapter.mjs`、`request.mjs`、`history.mjs`、`response.mjs`、`sse.mjs`、`validation.mjs`、`codecs/`）放入**独立测试工作区** `.opencode/plugins/transport-adapter/`，设置环境变量后启动：

```tcsh
setenv THINKTANK_TRANSPORT_ENABLED 1
setenv THINKTANK_TRANSPORT_MODEL dsv4.1-flash-1017-nx14
# 显式选择经第一阶段实测胜出的协议：dsml | fixed-sentinel | sentinel
setenv THINKTANK_TRANSPORT_CODEC dsml
# 按 inspect-dsml 实测结果设置：fullwidth (｜ U+FF5C) 或 ascii (| U+007C)
setenv THINKTANK_TRANSPORT_DSML_BAR fullwidth
# 可选：限定 Provider ID 与遥测日志路径（0600 权限，不含密钥/源码）
# setenv THINKTANK_TRANSPORT_PROVIDER corp_ds
setenv THINKTANK_TRANSPORT_TELEMETRY /tmp/transport_p21_telemetry.jsonl
```

### 6 类显式响应结果码（消灭静默失败）

| 结果码 | 含义 | 响应行为 |
|---|---|---|
| `TEXT_RESPONSE_OK` | 正常纯文本回复（含普通 XML/HTML/日志示例，无误执行） | 正常返回文本 + `finish_reason: "stop"` + `[DONE]` |
| `TOOL_CALL_VALIDATED` | 全部工具调用通过名称、重复参数与递归 Schema 校验 | 原子输出全部 `delta.tool_calls` + `finish_reason: "tool_calls"` + `[DONE]` |
| `TOOL_PROTOCOL_MISMATCH` | 模型输出未匹配/残缺协议标记（如 Sentinel 下输出 DSML） | **绝不返回 `stop` 或 `[DONE]`**，显式报传输错误阻断静默成功 |
| `TOOL_SCHEMA_INVALID` | 未声明工具、缺必填项、重复参数或嵌套类型错 | **零工具执行**，显式报错 |
| `INCOMPLETE_TOOL_CALL` | 未闭合块或 `finish_reason: "length"` 截断 | **零工具执行**（即使前置 Call #1 已闭合也不执行），显式报错 |
| `UPSTREAM_TRANSPORT_ERROR` | 上游异常 EOF、超过 `maxBufferBytes`（默认 4 MiB）、4xx/5xx、取消或 `CORRELATION_UNAVAILABLE` | 保留真实错误/显式报错，绝不猜 FIFO 或伪造成功 |

## 本地回归命令

```bash
node _build/transport_adapter/tests/test-codecs.mjs
node _build/transport_adapter/tests/test-reliability.mjs
python3 -B -m unittest -v _build/transport_adapter/tests/test_opencode_264_host.py
```

## 回退

退出测试进程，删除测试工作区 `.opencode/plugins/transport-adapter/`，并 `unsetenv THINKTANK_TRANSPORT_ENABLED THINKTANK_TRANSPORT_MODEL THINKTANK_TRANSPORT_CODEC THINKTANK_TRANSPORT_PROVIDER THINKTANK_TRANSPORT_TELEMETRY`。
