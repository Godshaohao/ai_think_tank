---
description: "检索当前作用域的有界 Context Pack 与已批准决策"
agent: chief
---

调用 `python3 -B tools/tt coord context-pack build --project <project_id> --allow-degraded-budget`。
汇报 `pack_id`、`blocking_count`、`approved_decisions`、`pagination.has_more` 及 `wiki_refs`；遇 `budget_insufficient_for_required=true` 须提示分页并暂停高风险写入。参数：$ARGUMENTS
