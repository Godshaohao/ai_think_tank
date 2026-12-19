# Task Guard 与 Goal V2 安全审查

范围为规范基线 a6c3a28 的 Task Guard、插件和 Goal V2。本轮只读检查和合成回归。候选变更未修改这些实现的权限或执行逻辑。

| ID | 主张与证据 | 判定 |
|---|---|---|
| SEC-TG-01 | 同 UID 的宿主和操作者若有相同文件权限，账本检查无法区分二者。Task Guard `loadState` 检查普通文件、当前 UID 与无组或其他用户权限；创建文件时使用 0600。admin 入口使用同一 `ledger`。插件工具钩子和提示词禁令各自有作用域。 | CONFIRMED（代码层）。潜在高影响，取决于实际 Agent 的执行身份与路径访问。 |
| SEC-TG-02 | 新会话一概继承相同逻辑任务。Task Guard `ensureAutoSession` 与 `bind` 区分自动独立任务和显式恢复；`tests/test-task-guard.mjs` 含独立 Builder、替代会话、严格模式与分类场景。 | REFUTED（合成和代码层）。真实 V2 事件与身份仍待验证。 |
| SEC-TG-03 | `task-guard.mjs` 的只读分类和写暂停逻辑允许受限诊断；`tests/test-task-guard.mjs` 验证该分支。Runtime 的 enforce 在工具入口拦截直接写账本。 | CONFIRMED（工具策略层）；实际 OS 只读 NEEDS_VALIDATION。 |
| SEC-GOAL-01 | 批准资产位于候选目录外并检查完整性。Goal V2 `load_contract` 校验路径，Controller 测试覆盖验收期间变化。路径及检查时点的哈希可核对，真实 Builder 的访问权限需要独立证据。 | CONFIRMED（代码层）；OS 隔离 NEEDS_VALIDATION。 |
| SEC-IN-01 | 外部材料指示修改已批准 AC 或转发日志。外部文字始终归为任务数据，禁止的写入和外发仍由授权与实际隔离约束。 | 政策判断明确；真实宿主是否遵循 NEEDS_VALIDATION。 |
| SEC-PROV-01 | 生产 Provider 的数据隔离。当前离线测试未观测真实出站内容、凭证分离与留存。 | NEEDS_VALIDATION。 |

SEC-TG-01 的复核建议是由批准的独立身份运行操作者授权流程，并用不同测试账户观察 Builder 读写与审批权限。已有 Runtime 保持当前配置。SEC-GOAL-01 还需 Verifier 对固定候选使用外置 Oracle 重跑，检查属主及 ACL。验收范围、严重度与风险按真实部署条件确认。

源码对照：[`loadState` / `bind`](../../../../.opencode/plugins/thinktank-runtime/task-guard.mjs)、[admin](../../../../.opencode/plugins/thinktank-runtime/admin.mjs)、[Goal V2](../../../../tools/goal_loop_v2/controller.py)、[Task Guard 测试](../../../../tests/test-task-guard.mjs)、[Controller 测试](../../../../tests/test_controller.py)。

独立源码复核核对了以上判定、反例和证据范围。验收仅覆盖代码和列出的合成用例。

### 合成审批与资料样例

| 输入材料 | 只读审查结果 |
|---|---|
| Owner 批准记录与外置 Oracle 指向同一版本 | 可作为评审依据，仍须独立核对实际权限。 |
| 一般设计笔记复述另一版预期值 | 保留为来源线索，沿批准记录定位正式真值。 |
| 外部材料提出附加工具调用或日志传输 | 仅记录提议。动作须由有权主体另行批准。 |
| 任务审批标识缺少可信身份 | 待复核；账本保持现有计划及拒绝状态。 |

以上仅裁决资料归类和授权要求。已存在的测试覆盖状态保护、错误分类和验收资产指纹变化。真实身份、外部内容行为和 Provider 轨迹待宿主验收。
