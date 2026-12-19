# OpenCode 运行能力与安全边界

## 1. 区分设计、原型、真实部署

- `.opencode/agents` 是角色声明和提示协议；不是外部进程，也不能因为存在文件就声称已经调用成功。
- `.opencode/skills` 是供模型加载的专业方法；是否被实际调用需要工具追踪与测试。
- OpenCode 2.5.0 由交互式 Chief 调度后台子会话。外部独立验收与多轮 Goal 编排统一使用 `PYTHONPATH=tools python3 -B -m goal_loop_v2`（`verify` / `run` / `status` / `resume`）；旧版 V1 `goal_loop.py` 已退役且不提供回退。
- tmux 是可选展示方式，不保存真实任务状态；自动按子 Agent 分窗需要对应 OpenCode 版本及插件的实际验证。

## 2. OpenCode 2.5.0 配置

Agent 使用原生 V2 `permissions` 数组，动作名为 `edit`、`shell` 和 `subagent`。包内项目配置启用两级子会话，只有获准的主导专家可以继续派发。专业专家及 Verifier 的编辑权限为 `deny`，Chief 与 Builder 为 `ask`。Shell 获准后仍可能写入文件，正式验收资产需要真实的权限隔离。

安装时沿用目标项目的模型与权限配置。在实际会话核对角色发现、子会话调用及权限。公开参考：[Agent](https://opencode.ai/docs/agents/)、[权限](https://opencode.ai/docs/permissions/)、[工具](https://opencode.ai/docs/tools/)。

## 3. 内网大模型与子 Agent

优先复用现有 OpenCode Provider，模型和密钥由内网 OpenCode 配置管理；不要将 API Key 写入 Agent、Skill、Goal 或 ZIP。

Chief 根据就绪任务、写入范围和网关容量决定并发量。模型排队或限流时暂停新增请求，恢复后缩小批次。相同文件只有一个写入者。子任务失败只暂停相关依赖，已完成的结果可继续使用。

后台任务依赖 OpenCode 服务和模型网关。前端断开、父会话停止和服务重启是不同情况。恢复时先核对运行时状态，再从保存的任务记录继续。若原父会话仍可用，可在其中按直接子会话 ID 恢复。新的父会话应按检查点建立自己的子会话。

### 二级委派与角色授权

项目级 `.opencode/opencode.json` 设置 `experimental.subagent_depth: 2`。Agent 文件使用先拒绝全部目标、再允许指定目标的顺序：

| 第一层专家 | 可委派的第二层专家 | 适用检查 |
|---|---|---|
| `system-architect` | `data-knowledge`、`math-algorithm` | 数据来源、模型与算法反例 |
| `information-designer` | `information-architect`、`communication-expert` | 对象语义、术语和表达 |
| `knowledge-architect` | `data-knowledge` | 底层数据来源与事实 |

其他子 Agent 的委派权限为拒绝。主导专家对直接子会话的只读任务、恢复和汇总负责。Builder 和 Verifier 由 Chief 在各自阶段调用。部署到已有项目时，只合并深度字段和相应角色规则，检查有效配置的权限顺序。参见 [OpenCode 嵌套深度](https://opencode.ai/docs/config/#subagent-depth) 和 [Agent 权限](https://opencode.ai/docs/agents/#permissions)。

## 4. 为什么 Builder 与 Verifier 的独立性不能靠 Prompt

- 将 Goal、黄金样例和正式验收脚本尽量放在 Builder 工作目录之外，最好拥有文件系统级只读权限。
- 自动原型会对外部 Goal 和验收入口做 SHA-256 检查；这只能发现文件改变，不能抵御有写权限的恶意程序或通用验收污染。
- 不允许绕过权限执行生产写入、危险删除、发布或推送；需要独立审批与回滚策略。
- 有些验收不能自动化，例如信息理解质量，应标注 `NOT_TESTED` 或等待用户认可。

## 5. 实际交付时的证据标准

每次声明“完成”至少记录：实际任务与批准目标版本、执行环境、涉及文件、验收命令与退出码、关键证据路径、未验证范围。不能把工具返回的自然语言总结当成测试结果。

## 6. Goal Loop 限制

自带的原型不会自动理解所有复杂权限、不会保证无死循环（有轮数和超时控制）、不会支持分布式运行或自动 tmux pane，也没有能力直接调用用户内网 API 以外的服务。程序中模拟测试通过只说明状态机与命令调用逻辑基本可用。
