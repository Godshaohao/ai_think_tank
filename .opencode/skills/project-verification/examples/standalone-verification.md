# 两种项目共用一次独立验收入口

合成验证资产放在仓库 [tests/project_verification](../../../../tests/project_verification/)；通用 Skill 只保留验证方法。两个例子均由 Verifier 测试入口创建临时 candidate 和独立 approved 两个目录。

| 合成目标 | 入口及 AC | 独立 Oracle | 最小反例 |
|---|---|---|---|
| Library 选择指定 Corner / View | `index.py`；AC-01 区分 RAW、FORMAL、EFFECTIVE，缺 View 回查旧交付 | 固定 `deliveries.json` 与人工明确的 `approved-oracle.json` | 输出三个键且退出为零，EFFECTIVE 却错误使用了尚未成为正式引用的最新 RAW |
| UTF-8 文本转换 | `convert.py`；AC-01 保留行号、空行和文字 | 固定 `notes.txt` 与手写期待记录 | 自动转换满足契约，启用额外必需人工复核后状态仍为 USER_REVIEW |

在仓库根执行 `python3 -B tests/test_project_verification.py -v`。测试为两个项目分别复制候选与外部验收资产，用仓库现有 Goal V2 schema 生成合成批准 contract，并调用真实 V2 `verify`。Library 的验收先返回 FAIL，恢复候选实现后返回 PASS，自动对比前后的验收指纹。结果读取 `last_verify.json` 并核对 AC 日志。还覆盖缺字段、候选内 Oracle、超时与临时验收输入变化。全部产物随测试临时目录清理。

同 UID 的临时目录演示只验证契约路径、指纹和裁决行为。真实部署需用经授权的独立账户或只读挂载保护 GOAL、contract 和 Oracle；失败遇到真实业务语义冲突时应交回领域专家，保持批准版本。
