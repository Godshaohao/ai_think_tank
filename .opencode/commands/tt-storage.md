---
description: "查看存储容量、WAL/归档状态与只读维护计划"
agent: chief
---

默认执行只读检查 `python3 -B tools/tt storage status --project <project_id> --json` 与 `compact --plan`。
严禁直接删除或压缩活跃 `coord.sqlite` / `events.jsonl`；任何 `--apply` 归档/压缩/恢复操作必须先展示 `--dry-run`/`--plan` 并获人工明确批准。参数：$ARGUMENTS
