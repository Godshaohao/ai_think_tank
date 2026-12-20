# Transport Adapter P2/P3 隔离验收报告（`_build/transport_adapter/`）

> **诚实边界声明**：严格区分 `OFFLINE_PASS`、`HOST_PASS`、`FAIL` 与 `NOT_TESTED`。本机所有 OpenCode 宿主测试均运行在 **OpenCode 2.6.4 + 本地 Mock 网关** 上，仅证明进程内 `http.request`/`http.response` Hook 机制、流式转换与并发隔离在宿主中成立，**不代表内网 OpenCode 2.5.0 或真实 `dsv4.1-flash-1017-nx14` 模型已通过验收**。

## 1. 部署约束核对

| 约束 | 状态 | 证据 |
|---|---|---|
| 仅在 `_build/transport_adapter/` 隔离实现 | PASS | 生产 `.opencode/plugins/thinktank-runtime/` 零改动 |
| 不修改全局 OpenCode 配置 | PASS | `~/.config/opencode/` 未写入任何文件 |
| 不删除现有本地代理 | PASS | `tools/tool_stream_proxy/` 完整保留 |
| 不新增 Agent、Skill 或独立任务控制器 | PASS | 仍为 13 Agent / 37 Skill，主仓 `validate_package.py` PASS |
| 插件不直接写工作区文件或执行 Shell | PASS | 仅在 `http.request`/`http.response` 转换 HTTP/SSE；`adapter.mjs` 仅可选追加脱敏 JSONL 遥测 |

## 2. 逐项验收矩阵

| 类别 | 验证项 | 状态 | 证据 / 适用范围说明 |
|---|---|---|---|
| 语法与离线协议 | 7 个核心 `.mjs` 语法检查（`node --check`） | `OFFLINE_PASS` | `index/adapter/request/history/protocol/sse/response.mjs` 全通过 |
| 离线协议 + Fuzz | 动态 Tool Schema 提取与严格校验（拒绝未声明工具、缺必填参、类型错、额外字段） | `OFFLINE_PASS` | `node tests/test-protocol.mjs` |
| 离线协议 + Fuzz | 2,000 / 5,000 / 15,000 / 50,000 字符含中文与 `<tool_call>` 干扰，素数步长 UTF-8 跨字节切分 | `OFFLINE_PASS` | `node tests/test-protocol.mjs` |
| 离线协议 | 历史 `assistant.tool_calls` + `role: tool` + `reasoning_content` + Compaction 摘要双向转换 | `OFFLINE_PASS` | `node tests/test-protocol.mjs` |
| 离线并发 | 2 个并发 Chief + 2 个并发 Subagent（不同 Schema 交错流）零串扰、`request_ref` 关联、Abort 清理、504 透传、零密钥泄露 | `OFFLINE_PASS` | `node tests/test-adapter.mjs` |
| 本机宿主 P2（Mock 上游） | OpenCode 2.6.4 真实进程内 Hook：自主 Read + 2K/5K/15K/50K Write + Edit + Shell + Runtime V2 `enforce` 共存 + 遥测计时区分上下游 | `HOST_PASS` | `tests/test_opencode_264_host.py::test_1`（**OpenCode 2.6.4 + Mock 网关，非真模型**） |
| 本机宿主 P2（Mock 上游） | OpenCode 2.6.4 中途断流零半成品写入（`incomplete_abort: true`, `upstream_stream_ok: false`, `local_synthesis_ok: false`）+ 自动重试次轮恢复 | `HOST_PASS` | `tests/test_opencode_264_host.py::test_2`（**OpenCode 2.6.4 + Mock 网关**） |
| 本机宿主 P3（Mock 上游） | OpenCode 2.6.4 连续 20 轮工具调用循环（历史双向累积零漂移） | `HOST_PASS` | `tests/test_opencode_264_host.py::test_3`（**OpenCode 2.6.4 + Mock 网关**） |
| 本机宿主 P3（Mock 上游） | OpenCode 2.6.4 双独立 Chief 进程并发 + 非目标模型 `gpt-4o-normal` 原生透传不受影响 | `HOST_PASS` | `tests/test_opencode_264_host.py::test_4`（**OpenCode 2.6.4 + Mock 网关**） |
| 本机宿主 P3（Mock 上游） | OpenCode 2.6.4 真实 `subagent` 父→子 Builder 会话通过同一进程内 Hook（`distinct_sessions >= 2`）落盘 | `HOST_PASS` | `tests/test_opencode_264_host.py::test_5`（**OpenCode 2.6.4 + Mock 网关**） |
| **内网实机 P2** | **内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14`**：模型自主 Read、2K/5K/15K/50K Write、**真实生成 >60 秒成功写入**、大型 Edit/Shell、真实中途断线 | `NOT_TESTED` | 本机无法访问内网 OpenCode 2.5.0 与企业 DeepSeek 网关；需在内网隔离工作区实测后回填 |
| **内网实机 P3** | **内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14`**：连续 20 轮真实工具调用、Chief→Builder→Verifier 完整链路、双 Chief + 多 Subagent 并发、真实 Context Compaction 后继续、原生权限交互确认 | `NOT_TESTED` | 同上；通过前禁止合并至 `.opencode/plugins/thinktank-runtime/` |

## 3. 合并门槛

仅当上述 `NOT_TESTED` 项在内网 OpenCode 2.5.0 + 真实 `dsv4.1-flash-1017-nx14` 上全部实测转为 `HOST_PASS` 且 `FAIL = 0` 后，才允许进入合并阶段（合入 `.opencode/plugins/thinktank-runtime/transport/`）。
