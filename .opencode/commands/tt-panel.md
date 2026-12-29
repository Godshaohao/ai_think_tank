---
description: "打开 ThinkTank 只读控制面板或 CLI 降级视图"
agent: chief
---

若宿主已加载嵌入式 TUI 面板则打开 `thinktank.control-panel`；否则运行只读降级视图 `python3 -B tools/tt panel --project <project_id>` 并明确注明 `fallback_mode=cli_panel`。参数：$ARGUMENTS
