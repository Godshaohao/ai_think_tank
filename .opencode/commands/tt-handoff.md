---
description: "生成可核验交接检查点与 Context Pack 引用"
agent: chief
---

核对当前任务 `owner_epoch`、已完成证据、未决异议与最新批准决策版本，调用 `context-pack build` 生成有界快照并输出 `pack_id` 与校验命令；交接前不清除累计预算或覆盖权威记录。参数：$ARGUMENTS
