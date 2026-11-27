# OpenCode 运行能力与安全边界

## 1. 区分设计、原型、真实部署

- `.opencode/agents` 是角色声明和提示协议；不是外部进程，也不能因为存在文件就声称已经调用成功。
- `.opencode/skills` 是供模型加载的专业方法；是否被实际调用需要工具追踪与测试。
- `tools/goal_loop.py` 是可执行的**本地轻量循环器原型**，只负责调用 `opencode run` / 验收命令 / 保存证据；它不是 OpenCode 内核、任务队列或可保证收敛的服务。
- tmux 是可选展示方式，不保存真实任务状态；自动按子 Agent 分窗需要对应 OpenCode 版本及插件的实际验证。

## 2. OpenCode V1 与 V2 的配置差异

**内网版本未知时，不在包内覆盖你的 `opencode.json`。** 官方公开文档存在两个配置体系：

| 项目 | V1 文档常见形式 | V2 文档常见形式 |
|---|---|---|
| Agent | `.opencode/agents/<name>.md`，`mode: primary/subagent` | 需以 V2 当前配置文档为准 |
| Skill | `.opencode/skills/<name>/SKILL.md` | 同名目录一般可用，但加载/元数据规则变化 |
| 工具权限 | `permission.edit/bash/task` | `permissions` 列表，动作名可能改为 `edit/shell/subagent` |
| 默认 Agent | `default_agent` 等 V1 配置 | 以当前版本支持字段为准 |

公开参考：
- https://docs.opencode.ai/docs/agents/
- https://docs.opencode.ai/docs/skills/
- https://opencode.ai/v2/docs/permissions
- https://opencode.ai/v2/docs/skills

本包的 Agent YAML 使用 `description`、`mode` 和 `permission`：Chief 配置 `task: allow`，子 Agent 配置 `task: deny`；专业专家和 Verifier 配置 `edit: deny`，Builder 配置 `edit: ask`。这些是 V1 风格的工具权限意图，**不是已验证的 OS 隔离**；`bash: ask` 获准后仍可能产生写操作。安装前须按内网版本核对字段和继承规则，再以真实 Task、Skill、编辑及 Shell 调用检查其效果。

## 3. 内网大模型与子 Agent

优先复用现有 OpenCode Provider，模型和密钥由内网 OpenCode 配置管理；不要将 API Key 写入 Agent、Skill、Goal 或 ZIP。

主控调用子 Agent 在支持的 OpenCode 版本中可使用 Task 工具；Skill 用 Skill 工具按需加载。只做代码仓库分析时先限制写权限。并行分析与并行修改是两件事；初期默认仅 Builder 写入。

## 4. 为什么 Builder 与 Verifier 的独立性不能靠 Prompt

- 将 Goal、黄金样例和正式验收脚本尽量放在 Builder 工作目录之外，最好拥有文件系统级只读权限。
- 自动原型会对外部 Goal 和验收入口做 SHA-256 检查；这只能发现文件改变，不能抵御有写权限的恶意程序或通用验收污染。
- 不允许绕过权限执行生产写入、危险删除、发布或推送；需要独立审批与回滚策略。
- 有些验收不能自动化，例如信息理解质量，应标注 `NOT_TESTED` 或等待用户认可。

## 5. 实际交付时的证据标准

每次声明“完成”至少记录：实际任务与批准目标版本、执行环境、涉及文件、验收命令与退出码、关键证据路径、未验证范围。不能把工具返回的自然语言总结当成测试结果。

## 6. Goal Loop 限制

自带的原型不会自动理解所有复杂权限、不会保证无死循环（有轮数和超时控制）、不会支持分布式运行或自动 tmux pane，也没有能力直接调用用户内网 API 以外的服务。程序中模拟测试通过只说明状态机与命令调用逻辑基本可用。
