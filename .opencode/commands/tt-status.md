---
description: "查看 ThinkTank 协调与运行时只读状态"
agent: chief
---

调用确定性只读命令 `python3 -B tools/tt status --json`（如指定项目则加 `--project`）与 `python3 -B tools/tt coord project status`。
严格展示真实 `status`、`effective_mode`、`verification_level` 与 `reason_code`；不得将 `CONFIGURED` 或 `OFFLINE` 渲染为 `ACTIVE` 或 `LIVE_PASS`。参数：$ARGUMENTS
