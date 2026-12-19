---
name: security-review
description: 审查 Agent 工具权限、宿主与操作系统信任边界、Goal 验收真值、任务账本、外部内容和 Provider 数据流。由系统架构师主导，Verifier 独立复核；适用于权限或部署变更及运行异常审查。
---

# Agent 安全审查

Chief 在引入工具、插件、权限、外部数据或部署路径，或发现跨任务状态异常时按需启动。系统架构师对固定候选建立模型并开展只读审查。Builder 在已授权范围修复，Verifier 独立查看原始配置、运行证据与操作系统的权限结果。审查结果交 Chief 和有权负责人决定。

1. 记录范围、版本、批准事项、资产与主体。沿用户、Chief、Builder、Verifier、工具宿主、外部输入、受保护真值、账本操作者和 Provider 标注读写与数据流。
2. 逐项核对 [信任边界](references/agent-trust-boundaries.md)。区分提示词、宿主策略和 OS 隔离。只有可定位证据支持的主张可判为已确认。
3. 依 [威胁模型模板](templates/THREAT_MODEL.md) 保存边界，对异常填写 [发现记录](templates/SECURITY_FINDING.md)。固定版本与证据范围，按影响及成立条件给出等级。授权范围、独立验收真值和发布权限由原负责人维护。
4. Verifier 复核同一候选，核对反证及现有确定性测试，填写 CONFIRMED、NEEDS_VALIDATION 或 REFUTED。合成测试可证明特定程序分支，真实隔离需要不同受信身份、实际宿主和 OS 权限证据。
5. 交接缺口、修复建议、后续复核条件和未测范围。真实服务、权限变更、业务数据处理和 Provider 调用遵循另外取得的授权。

[Task Guard 与 Goal V2 审查示例](examples/task-guard-review.md) 给出源码定位、观察结果及残余风险。共享 UID 下的 0600 与脚本指纹都应结合实际执行身份审查。
