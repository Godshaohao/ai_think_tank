---
name: project-verification
description: "项目首次纳管、增加业务能力或建立专属验收时使用。识别真实运行入口与可信 Oracle，形成可复用的项目验证计划、受保护资产及 Goal V2 单次验收契约。"
---

# 项目专属验证

系统架构师确认运行入口、依赖与隔离边界。领域专家和项目 Owner 确认业务真值。Builder 在授权范围内准备项目资产。Verifier 固定候选，从独立入口执行并逐条裁决。用 `goal-contract` 确立批准目标与 AC，用 `scientific-verification` 选择证据与裁决方法。此 Skill 负责把它们接入可重复执行的项目验收。

1. **只读发现。** 从项目实际入口、配置、已有试验或测试定位关键能力与业务反例。标明运行依赖、资源、权限、副作用、写入位置和清理方式。可信的现有验证直接复用。
2. **确定真值。** 为每条必需 AC 明确适用范围、样例、反例、预期结果和来源。从 Owner 或有关领域专家取得批准，保留依据版本。缺资源记 `BLOCKED`，证据不足以判定记 `INCONCLUSIVE`。
3. **形成计划。** 逐条填写需求、AC、独立 Oracle、前置条件、命令、退出语义、证据和清理。自动项复用现有 V2 contract 的 `command`，需要用户观察的项用 `human`。
4. **分开放置。** 项目代码和开发测试保留在项目内。批准的 GOAL、contract、独立 Oracle、黄金样例和依赖文件放在候选工作区之外，经独立身份或受控挂载保护。列出全部 `verify_assets`，由 V2 在执行前后检查指纹。Builder 无权更改正式真值。
5. **独立首跑。** Verifier 核对候选版本、验收资产、环境与授权后运行以下入口。核对关键实际输出和副作用，并记录每条 AC 的证据路径、结果和限制。业务真值有争议时交 Chief 和领域专家核对，保持当前批准版及证据。

```bash
env PYTHONPATH=tools python3 -B -m goal_loop_v2 verify --workspace /absolute/project --contract /absolute/protected/contract.json --json
```

V2 `verify` 支持单次独立验收。必需命令失败返回 `FAIL`，资源或输入变更等阻断返回 `BLOCKED`，自动项通过且必须人工复核时保留 `USER_REVIEW` 和 `PENDING`。根据实际范围补充 `NOT_TESTED` 或 `INCONCLUSIVE`，保留 V2 的原始结果。

签发结论前回读验收记录，核对实际检查结果的候选版本、范围与独立来源。未验证的候选保留待验证状态，沿用历史证据引用作对照。

详细发现步骤见 `references/verification-discovery.md`，计划用 `templates/VERIFICATION_PLAN.md`，合成案例见 `examples/standalone-verification.md`。
