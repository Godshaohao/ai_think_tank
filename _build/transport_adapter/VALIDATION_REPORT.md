# Transport Adapter P2.1 协议兼容性整改验收报告（`_build/transport_adapter/`）

> **严格 5 态分类**：`OFFLINE_PASS` / `MOCK_HOST_PASS` / `REAL_MODEL_HOST_PASS` / `FAIL` / `NOT_TESTED`。
> 严禁将 `MOCK_HOST_PASS` 表述为真实模型或内网 OpenCode 2.5.0 验收通过。全部关键实机项达到 `REAL_MODEL_HOST_PASS` 且 `FAIL = 0` 之前，**禁止合并至生产 `.opencode/plugins/thinktank-runtime/`**。

## 1. 安全与隔离约束核对

| 检查项 | 状态 | 证据 |
|---|---|---|
| GitHub 仓库密钥审计 | `OFFLINE_PASS` | 扫描 `c7a8fee` 全部跟踪文件，无真实 API Key 或内部密钥泄露（提醒：用户截图曾暴露内网密钥，请立即轮换） |
| 生产 Runtime / 全局配置 / 本地代理未改动 | `OFFLINE_PASS` | `.opencode/plugins/thinktank-runtime/`、`tools/tool_stream_proxy/`、`~/.config/opencode/` 零改动；仍为 13 Agent / 37 Skill |
| 插件不直接执行任何工具或修改工程文件 | `OFFLINE_PASS` | 仅改写 HTTP/SSE 传输层，工具执行完全由 OpenCode 原生执行器与权限机制负责 |

## 2. P0/P1 整改与测试矩阵

| 阶段 / 验收项 | 状态 | 实测证据与范围边界 |
|---|---|---|
| **Stage 1 工具**：真模型 DSML Unicode 探针 + 6×5 协议选型脚本（`bench_protocols.py`） | `OFFLINE_PASS` | 语法校验通过；尚未对内网真实 `dsv4.1-flash-1017-nx14` 执行 |
| **Stage 2 解耦**：`codecs/dsml.mjs`（全角 `｜` + ASCII `|` + `string="false"` JSON）+ `codecs/sentinel.mjs` + `validation.mjs`（递归嵌套 Schema、重复参数检查）+ Codec 一致历史转换 | `OFFLINE_PASS` | `node tests/test-codecs.mjs`（含 50KB 中文/HTML、普通 XML/日志/工具结果零误执行） |
| **Stage 3 P0/P1 修复**：消灭静默失败（`TOOL_PROTOCOL_MISMATCH` / `TOOL_SCHEMA_INVALID`）、完整校验后原子提交（Call #2 失败时 Call #1 零执行）、严格 SSE EOF/`length` 检查、移除不安全 FIFO 猜测（`CORRELATION_UNAVAILABLE` fail-closed）、4 MiB 有界缓冲、同 Session 乱序无串扰、零密钥日志 | `OFFLINE_PASS` | `node tests/test-reliability.mjs` |
| **宿主闭环（Mock 上游）**：OpenCode 2.6.4 + DSML Codec：Read + 2K/5K/15K/50K Write + Edit + Shell + Runtime Guard 共存 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py::test_1`（真实 OpenCode 2.6.4 + Mock 网关，**非真模型**） |
| **宿主闭环（Mock 上游）**：OpenCode 2.6.4 + Fixed Sentinel Codec 兼容对照 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py::test_2`（Mock 网关） |
| **宿主闭环（Mock 上游）**：OpenCode 2.6.4 原子中断保护（多调用中 Call #2 断流，Call #1 与 Call #2 均未落盘）+ 次轮重试恢复 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py::test_3`（Mock 网关） |
| **宿主闭环（Mock 上游）**：OpenCode 2.6.4 连续 20 轮 DSML 工具循环 | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py::test_4`（Mock 网关） |
| **宿主闭环（Mock 上游）**：OpenCode 2.6.4 双 Chief 并发 + 非目标模型透传 + 真实 `subagent` 父→子 Builder 会话经同一 Hook | `MOCK_HOST_PASS` | `tests/test_opencode_264_host.py::test_5`（Mock 网关） |
| **Stage 1 内网真模型调研**：原始 DSML Unicode 字节核实 + 6 组协议 × 5 类工具（每项 3→10→30 次）与误执行率统计 | `NOT_TESTED` | 需在内网用 `bench_protocols.py` 对真实 `dsv4.1-flash-1017-nx14` 实测 |
| **Stage 4 内网真机 P2/P3**：OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14`：自主 Read、2K/5K/15K/50K Write、**真实生成 >60s 成功写入**、多字段 Edit 保真、Shell 原生权限确认、Chief→Builder→Verifier 完整链路、多并发与 Compaction、非目标模型原样透传 | `NOT_TESTED` | 需在内网 OpenCode 2.5.0 隔离工作区实测后回填 `REAL_MODEL_HOST_PASS` |
