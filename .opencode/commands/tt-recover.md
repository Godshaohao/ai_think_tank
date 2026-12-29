---
description: "预览并受控核准中断任务的检查点恢复"
agent: chief
---

先检查旧写入者停止状态、任务 `owner_epoch`、累计预算与检查点完整性，展示 `recoveryMode`（默认 `manual` / `WAIT_APPROVAL`）。
未经旧写者停止核验与可信批准，严禁自动新建写入会话或重复提交非幂等写操作。参数：$ARGUMENTS
