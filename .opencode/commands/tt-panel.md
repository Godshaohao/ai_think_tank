---
description: "打开 ThinkTank Monitor 只读控制面板或对话内团队快照"
agent: chief
---

以严格只读方式展示当前授权项目的团队状态快照（绝不写库、不自动 ACK、不触发评审、不编造未观察到的会话或数量）：

1. 若宿主已验证加载嵌入式 TUI 面板则打开 `thinktank.control-panel`（`refreshMode=EMBEDDED_TUI`）。
2. 否则调用只读命令 `python3 -B tools/tt panel --project <project_id> --format markdown`（按需传 `--view overview_agents|task_dag|memory|review|blackboard|ownership|events`）输出权威投影，并在需持续刷新时提示另开终端运行 `python3 -B tools/tt panel --project <project_id> --watch`（`CLI_WATCH`，零 LLM 轮询）。

用户输入参数：$ARGUMENTS
