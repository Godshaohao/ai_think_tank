# 项目专属验证计划

- 项目、候选版本和目标功能
- 需求依据、批准的 Goal/AC 与适用范围
- 运行入口、环境、输入、依赖与前置检查
- 允许副作用、证据位置与清理范围
- Oracle 责任人、真值版本及保护措施

| AC ID | 来源及功能入口 | Oracle 与审批 | 关键输入及反例 | 独立命令或人工观察 | 退出条件与证据位置 |
|---|---|---|---|---|---|
| | | | | | |

自动项和人工项使用仓库现有 `templates/GOAL_LOOP_V2_CONTRACT.example.json` 的字段。批准前保留 `DRAFT`。将正式 GOAL、contract、全部独立脚本与样例放在候选 workspace 外，列出 `verify_assets` 并核对 Builder 实际写权限。

首跑使用 V2 `verify`。沿用仓库 `templates/VERIFICATION_RECORD.md` 记录逐条证据、时长、退出结果与适用范围。人工项、无资源或证据不足须单列。
