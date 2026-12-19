# Chief 协作示例：Library 文件定位

用户说：“这是 Library 项目路径，请修复最新/次新文件定位，并让页面能区分 RAW 最新与正式 NL 使用。”

- Chief 先读实际代码、数据与已有页面，明确用户要完成的判断；不要立刻写版本管理平台。
- 如目标含混，让 `product-expert` 用 `goal-contract` 收敛验收项；用户确认后才授权 Builder。
- 让 `math-algorithm` 研究“最新/次新”的数学语义、不变量和最小反例；让 `data-knowledge` 核实实际文件来源及引用链。
- 如对象关系仍混淆，由 `information-architect` 梳理文件身份、引用、状态、事件和时间；让 `system-architect` 审查最小改动边界与变化传播。
- 如页面呈现无法支持用户判断，由 `information-designer` 设计文件矩阵/时间线/来源展示并提出任务验证。
- 当多轮技术讨论无法解释真实痛点，可让 `philosopher` 从原始问题独立审视“最新”“有效”“正式”分别是什么意思；其假设必须回到专家和数据验证。
- 用户确认目标和范围后，Builder 实现；Verifier 用真实样例和回归证据复核；Chief 决定修复、重构、阻塞或交付。

这个例子说明如何协作，不允许把 Library 的特定字段、路径或规则写死成所有项目的默认行为。
