# AI Think Tank v0.4 — 专家体系 + Skill + 工程验证原型

**定位：**多学科研究、设计与工程验证智囊团。用户提供材料/项目路径/初步目标，Chief 组织专业分析；确认目标后 Builder 修改，Verifier 独立验收。

**版本状态：**可审阅、可静态检查、可在离线模拟环境执行 Loop 原型；**未在用户内网 OpenCode / 模型服务 / tmux 集成完成真实验收**。

## 从哪里开始

1. 阅读 [`docs/PRD_v0.4.md`](docs/PRD_v0.4.md)：产品目标、8 位核心专业专家、可选知识架构扩展、Chief/Builder/Verifier、Skills、工作流与文件结构。
2. 阅读 [`docs/EXPERT_CATALOG.md`](docs/EXPERT_CATALOG.md)：每个角色的专业职责、调用边界与协作场景。
3. 阅读 [`docs/SKILL_MATRIX.md`](docs/SKILL_MATRIX.md)：哪个专家调用哪个 Skill、具体方法与反例。
4. 阅读 [`docs/DESIGN_REVIEW_v0.3.md`](docs/DESIGN_REVIEW_v0.3.md)：原包实际不足与纠偏依据。
5. 跟随 [`docs/INSTALL_AND_TEST.md`](docs/INSTALL_AND_TEST.md)：离线测试、内网验证和安全提醒。

## 核心内容

- **11 个核心角色 + 1 个可选知识架构专家**：1 Chief + 8 位领域专家 + Builder + Verifier 为核心角色；`knowledge-architect` 只在项目 Wiki 生命周期任务中由 Chief 按需调用。
- **12 个核心 Skills + 1 个可选扩展**：专业方法、实际输入/输出和反例位于 `.opencode/skills/`。`llm-wiki-engineering` 配套可选 `knowledge-architect`；底层数据真值仍归 `data-knowledge`，写入和验收边界不变。`system-architecture`、`mathematical-modeling` 与 `system-architect` 已更新为 Architecture / Mathematics v1.0 reviewed 包内容。
- **3 张架构图**：逻辑架构、反馈闭环、运行边界；DOT 可编辑源在 `diagrams/`。
- **设计文档**：PRD、专家矩阵、测试计划、运行兼容与安全、安装说明。
- **小型 Loop 原型**：`tools/goal_loop.py`（stdlib Python；内网部署前需审查权限）；`tools/test_goal_loop.py` 在离线假模型上验证循环状态；不保证真实模型自动收敛。

## 一键离线验证

```bash
python3 tools/validate_package.py
python3 tools/test_goal_loop.py
```

这里的“完整”指**交付可审阅的角色与方法源码、文档、架构源图、可运行的最小 Loop 与模拟测试**，不表示已经完成内网 OpenCode 配置适配、多窗插件、生产验收或者真实工程项目落地。

## 重要边界

- 不写公司内网地址、API Key、真实业务样本；不强制安装额外 SDK。
- Agent 规格和 Skill 文件本身并非权限控制，首次试点请用隔离工程与只读访问。
- 内网 OpenCode 可能属于 V1 或 V2；按当前版本调整权限字段，不要直接覆盖已有 `opencode.json`。
- Goal/正式验收脚本必须独立保存；Builder 不得修改它们制造假通过。
- tmux 可视化属于后续增强，不能由本包单独保证。
