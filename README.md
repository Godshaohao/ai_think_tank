# AI Think Tank v0.4 — 专家体系 + Skill + 工程验证原型

**定位：**多学科研究、设计与工程验证智囊团。用户提供材料/项目路径/初步目标，Chief 组织专业分析；确认目标后 Builder 修改，Verifier 独立验收。

**版本状态：**可审阅、可静态检查、可在离线模拟环境执行 Loop 原型；**未在用户内网 OpenCode / 模型服务 / tmux 集成完成真实验收**。

## 多 Agent 协作与派发入口

使用 [Chief](.opencode/agents/chief.md) 作为唯一默认入口：简单咨询可直接回答，专业研究按问题选择主导专家或独立分支，工程实现与验收分开委派。已有批准规格直接引用原文件，无充分材料的新任务可参考[任务完整性清单](templates/EXPERT_TASK.md)（见[可直接派发的示例](docs/EXPERT_HANDOFF.md)），会话中断先核对原写入者再按检查点续作；派发质量与成本对照见[派发与审议行为用例](tests/skill_eval/dispatch.md)。部署与隔离验证按[安装说明](docs/INSTALL_AND_TEST.md)执行，保留隐藏目录 `.opencode/`。

Rust 任务可选用[并发构建管理器](docs/BUILD_MANAGER.md)（v1.1 R0：已移除强制内存准入，提供 v2 不可变回执与可选 `--inputs-manifest` 声明式输入指纹）。多 Chief 共享只读状态与稳定身份底座见 [协作协议](docs/COORDINATION_PROTOCOL.md) 与 [ADR 002](docs/ADR_COORDINATION.md)（`tools/tt coord ...`，当前为 R2 只读投影，`claim_enabled: false`）。真实 2/4 路 Cargo 样例验证见 [实施报告](IMPLEMENTATION_REPORT.md)、[脱敏证据](docs/evidence/cargo_r1.json)、[增量验收矩阵](docs/evidence/delta_acceptance.json) 与 [协作验收矩阵](docs/evidence/coordination_acceptance.json)。

## 从哪里开始

1. 阅读 [`docs/PRD_v0.4.md`](docs/PRD_v0.4.md)：产品目标、8 位核心专业专家、可选知识架构扩展、Chief/Builder/Verifier、Skills、工作流与文件结构。
2. 阅读 [`docs/EXPERT_CATALOG.md`](docs/EXPERT_CATALOG.md)：每个角色的专业职责、调用边界与协作场景。
3. 阅读 [`docs/SKILL_MATRIX.md`](docs/SKILL_MATRIX.md)：哪个专家调用哪个 Skill、具体方法与反例。
4. 阅读 [`docs/DESIGN_REVIEW_v0.3.md`](docs/DESIGN_REVIEW_v0.3.md)：原包实际不足与纠偏依据。
5. 跟随 [`docs/INSTALL_AND_TEST.md`](docs/INSTALL_AND_TEST.md)：离线测试、内网验证和安全提醒。

## 核心内容

- **14 个 Agent 定义**包括 Chief、8 位领域专家、Builder、Verifier，以及 `decision-expert`、`challenger` 和 `knowledge-architect`。决策专家主持比较与补证，Challenger 独立核查重要提案，Chief 回应重大异议并在授权范围内协调。
- **12 个核心 Skills + 4 个知识扩展 Skills**：专业方法、实际输入/输出和反例位于 `.opencode/skills/`。可选 `knowledge-architect` 现配套 `llm-wiki-engineering`、`knowledge-capture`、`knowledge-review`、`knowledge-evaluation`；底层数据真值仍归 `data-knowledge`，知识提案、写入和独立验收边界不变。`system-architecture`、`mathematical-modeling` 与 `system-architect` 已更新为 Architecture / Mathematics v1.0 reviewed 包内容。
- **3 张架构图**：逻辑架构、反馈闭环、运行边界；DOT 可编辑源在 `diagrams/`。
- **5 个 UI 扩展 Skills**：`frontend-design`、`baseline-ui`、`ui-ux-pro-max`、`web-design-guidelines`、`playwright`。按任务用于视觉设计、实现、代码审查和浏览器验证。
- **2 个协作 Skills**：`decision-analysis` 用于跨领域取舍和补证，`context-management` 用于依据 Goal 和任务记录恢复长任务。
- **2 个项目记忆 Skills**：`project-memory-management` 用于开工、变更、纠错和任务关闭时的记忆检索、分类、路由与修正，`memory-consolidation` 用于去重、合并、退役、漂移检查和晋升候选；详见 `docs/MEMORY_ENGINEERING.md`。
- **10 个按需工程与写作 Skills**，覆盖离线可视化、可维护架构模型、源码架构审查、Skill 工程、Agent 运行体系、技术调研、项目治理、工具设计、性能工程，以及工程文档与 HTML/UI 文案（`engineering-writing`）。
- **2 个审查与验收 Skills**：`project-verification` 构建项目专属独立验收，`security-review` 审查 Agent 信任边界。全套共 37 个 Skills。
- **设计文档**：PRD、专家矩阵、测试计划、运行兼容与安全、安装说明。
- **知识专家 v3 扩展**：新增口述采集、语义 Change Set 审查、独立行为验收及离线审查工具；集成说明与演示材料见 `docs/knowledge-expert-v3/`、`examples/knowledge_expert_v3/`。
- **审议试点**默认在 Goal V2 观察回归和停滞。强制路径须核实独立只读回执、预算和候选版本后才允许 Builder 派发。授权纪要、审批及回读见 [Goal Loop V2](docs/GOAL_LOOP_V2.md) 与 [记录配置](templates/REVIEW_RECORDS.md)。
- **唯一 Goal V2 控制器**：`PYTHONPATH=tools python3 -B -m goal_loop_v2` 统一提供 `verify`（单次外部独立验收，不依赖模型/Adapter）、`run`、`status`、`resume`；旧版 V1 `tools/goal_loop.py` 已彻底退役，详见 `docs/GOAL_LOOP_V2.md`。
- **生产 Runtime V2 内置 Transport Adapter（默认关闭，灰度显式启用）**：收敛于单一生产插件入口 `.opencode/plugins/thinktank-runtime/transport/`（不新增独立插件，不删备用 `tools/tool_stream_proxy/`）。默认 `THINKTANK_TRANSPORT_ENABLED=0`（零 WASM 加载、零 HTTP Hook 注册、零 Prompt 注入）；针对内网 `dsv4.1-flash-1017-nx14` 灰度启用及回退（`tcsh`/`csh` 重启 OpenCode 生效，且禁止与 `THINKTANK_TOOL_STREAM_PROXY=1` 同时开启）：
  - 启用（Rust WASM 增量模式）：`setenv THINKTANK_TRANSPORT_ENABLED 1`
  - 一键关闭（同时关闭协议纠正，恢复原生链路）：`setenv THINKTANK_TRANSPORT_ENABLED 0`
  - 独立关闭/配置协议纠正（保持 Rust 流式）：`setenv THINKTANK_TRANSPORT_PROTOCOL_RECOVERY 0` / `setenv THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS 2`
  - 回退纯 JS 引擎（不加载 WASM）：`setenv THINKTANK_TRANSPORT_ENGINE js`
  - 回退完整缓冲模式：`setenv THINKTANK_TRANSPORT_STREAMING_MODE buffered`

- **项目理解**：`information-architecture` 维护术语身份、历史和来源，`context-management` 支持冷启动走读与检查点恢复。`tools/codebase_index.py` 提供 Python 源码位置及静态引用供架构审查。

## 工具历史重复回显排查

在 `b8bbc78` 基线上修复文本工具模式的历史序列化。旧版在每轮发给模型的助手历史中额外写入一行 `[Prior Tool Calls: …]`，模型有可能学着输出。此版只发送原正文和一次协议调用。结果保留 ID、工具名及数据边界，并行结果附从 0 开始的 `call_index`。原生工具模式、重试策略、模型配置和实时响应保持原样。

1. 在项目根按需执行 `node tests/test-transport-history.mjs`。该脚本在内存中模拟宿主请求，不连接模型。首次部署用完整源码，已有相同基线的环境可应用补丁。仅部署插件时，运行所需改动集中在 `.opencode/plugins/thinktank-runtime/transport/history.mjs`，不要将 `_build` 注册成第二个插件。
2. 结束旧 OpenCode 进程，重启后开一个新会话，连续做几次只读查询。确认当前模型命中 `text-tool`，回看加载信息中的 `transportEnabled` 和 `transportProfiles`。工具调用本身仍应正常显示和执行。
3. 若只有旧会话复现，保留旧会话，用任务目标、证据位置和下一步继续。补丁只在出站副本中跳过可由已知 ID 和名称核对、且整段均为旧标记的助手工具轮文本。不会清空历史库或删除用户文字、工具结果和普通回复。
4. 若新会话仍复现，在支持原生工具的测试环境用 csh 执行 `setenv THINKTANK_TRANSPORT_ENABLED 0`，重启对照。仅关闭 Runtime 主开关无法关闭单独启用的 Transport。按原值恢复后重启。区分上游请求、返回文本和终端显示，记录计数即可，勿共享未脱敏的完整请求。已关闭适配器仍复现时，检查实际加载目录、其他插件与网关。

## 一键离线验证

需要 Python 3.11+ 和 Node 22。GitHub CI 使用同一入口。

```bash
python3 -B tools/run_all_tests.py
python3 -B tools/run_all_tests.py --json
```

这里的“完整”指**交付可审阅的角色与方法源码、文档、架构源图、可运行的最小 Loop 与模拟测试**，不表示已经完成内网 OpenCode 配置适配、多窗插件、生产验收或者真实工程项目落地。

## 重要边界

- 不写公司内网地址、API Key、真实业务样本；不强制安装额外 SDK。
- Agent 规格和 Skill 文件本身并非权限控制，首次试点请用隔离工程与只读访问。
- 内网部署按 OpenCode 2.5.0 配置。Agent 使用原生 V2 权限数组，模型和 Provider 沿用目标环境配置。
- Goal/正式验收脚本必须独立保存；Builder 不得修改它们制造假通过。
- tmux 可视化属于后续增强，不能由本包单独保证。


V2 运行入口及 Goal 适配候选见 `docs/RUNTIME_V2_INTEGRATION.md`。旧插件仅供历史回归，见 [归档目录](tools/legacy_plugins/README.md)；Goal 未经明确批准不得自动启动。
