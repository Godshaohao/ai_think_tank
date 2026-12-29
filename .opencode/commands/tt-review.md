---
description: "查看待处理评审、未决重大异议与审批状态"
agent: chief
---

运行只读查询 `python3 -B tools/tt coord review list --project <project_id>` 与 `python3 -B tools/tt coord review issues --project <project_id> --open`。
保留所有 `OPEN` 与 `DEFERRED` 重大异议，不得隐藏或自行豁免。参数：$ARGUMENTS
