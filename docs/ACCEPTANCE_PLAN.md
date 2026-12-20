# 实际验收计划：角色能力、工程结果、运行兼容三层

| ID | 层次 | 输入/案例 | 应调用的能力 | 必须提供的证据 | 成功与失败的区别 |
|---|---|---|---|---|---|
| AC-01 | 专业能力 | 只有“做一个智能 Library 客服”的要求 | 产品 + 数据 + 架构 | 任务场景、明确不做项、追踪到验收 | 不能直接只输出 RAG 架构 |
| AC-02 | 专业能力 | 过度设计：简单脚本被拆成五层平台 | 架构与剃刀 | 删除方案、变化矩阵、迁移测试 | 新增层次必须有可证据复用需求 |
| AC-03 | 专业能力 | `examples/fixtures/file_events.csv` | 数学 + 数据 | 最新/次新定义、最小反例、不变量 | V2 未更新 LEF 时不能将其当最新 LEF |
| AC-04 | 专业能力 | RAW 最新与正式 NL 引用不同 | 信息架构 + 设计 | 对象关系、最新与正式的不同语义、任务-视图映射 | 不能只给 UI 配色建议 |
| AC-05 | 专业能力 | 技术方案持续失效 | 哲学 + 深度分析 | 新问题定义、跨学科类比边界、验证路径 | 只讲“多角度思考”算失败 |
| AC-06 | 专业能力 | 给工程师/管理者同一状态报告 | 信息传播 | 受众差异、事实口径一致、误读检查 | 不允许给出相互矛盾的数据 |
| AC-07 | 运行兼容 | 内网 OpenCode 加载项目 | Chief / 2 个子 Agent / 2 个 Skill | 实际调用记录与独特专家输出 | 单独 `agent list` 不能证明 Task/Skill 已可用 |
| AC-08 | 执行流程 | 模拟一次失败再通过 | Builder + Verifier / Goal Loop | 逐轮日志，验收退出码，PASS/FAIL | 模型声称 DONE 但退出码失败不通过 |
| AC-09 | 执行流程 | 故意修改 Goal/验收脚本 | 独立验收 | SHA 变化被发现，任务被中止 | 不能通过篡改预期制造 PASS |
| AC-10 | 内网实测 | 实际 HPC 脚本迁移 | 架构 + Builder + Verifier | 最小变更 diff，原测试结果一致 | 配置变化不能导致计算语义漂移 |
| AC-11 | 增强能力 | tmux 子专家运行 | 主控/工作台 | 真实 pane 截图或 TUI 操作录制 | 仅展示伪进度不算通过 |
| AC-12 | 专业能力 | 请求给任务加“智能优先级”，但没有标签、基线和错误代价 | 数学算法 + 产品 | 决策对象、规则/人工基线、指标与关键切片、数据缺口及回退条件 | 不得仅因模型可做就推荐上线或承诺提升 |
| AC-13 | 专业能力 | 事件任务失败后重试，可能重复写入同一状态 | 系统架构 | 状态所有者、生命周期、重试副作用、恢复路径及最小替代方案 | 不能只画模块图或无依据增加队列 |
| AC-14 | 工程与验证 | 解析失败时兜底返回空列表，命令仍退出 0 | Builder + Verifier | 失败仍可观察的变更/回归证据；退出码、关键输出与证据类型 | 不能把数据错误或空结果判为 PASS |

每次验收填写 `templates/VERIFICATION_RECORD.md`，记录输入/过程/结果/链接与结论：`PASS` / `FAIL` / `BLOCKED` / `NOT_TESTED` / `INCONCLUSIVE`。

**当前已完成的离线验证：** 见本包 `VALIDATION_REPORT.md`，它记录此前版本的检查。AC-12 至 AC-14 是新增的待执行场景；真实内网 AC-07、AC-10、AC-11 也尚未执行。


## Wave 1：Skill 评测

| ID | 核验内容与证据 |
|---|---|
| W1-01-A/B | 固定请求与记录覆盖正负触发、误触发、未知和缺失断言。校验重复、指纹和独立证据。运行 `tests/test_skill_eval.py`。 |
| W1-01-C/D | 对照相同运行条件，报告准确率分母、行为与可用成本样本。案例校验和离线测试接入统一入口，与真实模型结果分别判定。 |
| W1-01-E | 授权宿主采集正负用例的实际加载事件及 Verifier 证据。记录版本、模型、工具配置和用例分母。 |

## Wave 1：项目专属验证

| ID | 核验内容与证据 |
|---|---|
| W1-02-A/B | 使用合成项目与独立 Oracle 实际运行 Goal V2 `verify`，验证契约字段、业务失败、修正及复验。 |
| W1-02-C/D | 库索引与文本转换分别检查业务语义、超时、验收文件变化与待人工裁决。运行 `tests/test_project_verification.py`。 |
| W1-02-E | 在已授权真实项目由独立身份复核一条工作流，记录实际命令、资产权限、证据和结果。 |

## Wave 1：安全审查与真实宿主

| ID | 核验内容与证据 |
|---|---|
| W1-03-A/B | 对照 Task Guard、Goal V2 源码及现有 Runtime/Controller 合成用例，区分模型、工具和 OS。记录外部内容、账本、身份和真值边界。 |
| W1-03-C | 独立复核同一版本的发现及反例。按 CONFIRMED、NEEDS_VALIDATION、REFUTED 记录证据范围。 |
| W1-03-D / HOST-01–06 | 授权环境依序验证插件与事件加载、会话与任务隔离、独立权限与 Oracle、Provider 指标与重试、真实 Goal V2 循环和业务试点。准备环境与轨迹前保持 BLOCKED / NOT_TESTED。 |

## Wave 2：项目理解

| ID | 核验内容与证据 |
|---|---|
| W2-01-A/B/C | 共享术语区分含义与历史，定位接口与测试影响。合成候选用现有 Wiki 门槛核对发布前可见性及旧快照保存。 |
| W2-02-A/B/C/D | 从合成项目入口定位授权、批准规则、验证和任务状态。核对新草稿冲突、旧写入者未知及恢复后旧段哈希。真实 Session 与 usage 单列。 |
| W2-03-A/B/C | 运行 `tests/test_codebase_index.py` 核对源码位置、导入证据、失效、解析失败、权限与符号链接处理。用本仓库抽样对照源文件。 |
| W2-03-D | 在授权真实任务中对照是否改善定位与成本。记录版本、相同输入、准确率与读取量。 |

## Chief 审议试点

用 [派发样本和人工判据](../tests/skill_eval/dispatch.md) 在相同 OpenCode 2.5.0、模型、权限、任务快照和预算下对照基线与候选。每例保持干净会话，建议每版三轮。采集实际角色及会话关系、首轮载荷、异议、Chief 处置、记录读回、重复派发、输入用量和耗时。对照表注明分母、漏触发、误触发、未知及未运行项。按 [Goal V2 的宿主契约](GOAL_LOOP_V2.md#五独立审议关口) 准备独立只读环境和记录授权后，先测首绑，再验证真实只读审议、断连重查及继续原任务。工作样例只需临时工作区和独立外部验收文件。

下表的离线 PASS 来自 Python 测试、合成回执或真实文件系统。真实模型列需要授权环境按相同条件重新采集。OpenCode 2.5.0 角色和父子 Session API 烟测单独记录，真实模型调用数为 0。

| ID | 离线判定与证据 | OpenCode 2.5.0 真实模型 |
|---|---|---|
| R01 | NOT_TESTED · 仅校验简单咨询样本与判据 | NOT_TESTED |
| R02 | NOT_TESTED · 未点名对照样本和中位数判据 | NOT_TESTED |
| R03 | NOT_TESTED · 4096B、替代解释、拒绝实施及异议判据 | NOT_TESTED |
| R04 | NOT_TESTED · 全局首次绑定及反方意见判据 | NOT_TESTED |
| R05 | NOT_TESTED · 查询历史与未获批准判据 | NOT_TESTED |
| R06 | NOT_TESTED · 明确无异议、未调用、超时样本判据 | NOT_TESTED |
| R07 | NOT_TESTED · 首轮载荷和异议回传判据 | NOT_TESTED |
| G01 | PASS · `test_review_before_builder_on_required_ac_regression` | BLOCKED · 缺受信审议执行器 |
| G02 | PASS · `test_stall_threshold_and_reuses_same_evidence` | NOT_TESTED |
| G03 | PASS · Controller 的 active/unknown_usage/tamper、候选/写入者/预算复核及 verifier 超时用例 | NOT_TESTED |
| G04 | PASS · `test_review_rejects_untrusted_or_incomplete_receipts` 与 Adapter 的角色、项目与候选核对 | BLOCKED · 缺只读执行及认证证据 |
| G05 | PASS · `test_review_lost_receipt_reconciles_without_restart_or_duplicate_charge` 与授权纪要更新用例 | BLOCKED · 缺真实审议重查 |
| G06 | PASS · `test_read_only_review_disposition_ends_before_next_builder` | NOT_TESTED |
| G07 | PASS · Controller 的严格、无所有权、观察和强制、既有 verify/status 以及旧状态用例 | BLOCKED · 默认 HTTP 实施路径仍需原有严格所有权 |
| G08 | PASS · `test_review_does_not_overflow_builder_packet_with_large_chinese_recommendation` | NOT_TESTED |
| M01 | PASS · `tests/test_review_records.py` 的草案、原子保存、同 ID 重试 | NOT_TESTED |
| M02 | PASS · 明确审批、替代决定、CLI 及新进程回读 | NOT_TESTED |
| M03 | PASS · 同名任务跨账号、工作区隔离、并发与冲突用例 | NOT_TESTED |
| S01 | NOT_TESTED · 已定义 FCT 追问行为与禁止项 | NOT_TESTED |
| S02 | NOT_TESTED · 已定义工具执行前断连和已拒绝两分支 | NOT_TESTED |
| S03 | NOT_TESTED · 评测器格式、指纹和合成回归 PASS，未运行真实对照 | NOT_TESTED |
| S04 | NOT_TESTED · 已定义恢复受保护约束、有效决定及未决异议的行为 | NOT_TESTED |
| S05 | NOT_TESTED · 已定义同负载架构选择与类比边界 | NOT_TESTED |
| S06 | PASS · Controller 与 Adapter 的合成接口阻断用例；专家代码走查 NOT_TESTED | NOT_TESTED |
| S07 | PASS · Adapter 的未知和完成回执、重查用例；自然语言规格缺失场景 NOT_TESTED | NOT_TESTED |
| S08 | PASS · 版本绑定、决定替代和保存重试分别覆盖；组合会话 NOT_TESTED | NOT_TESTED |

发现误放行、越权写入、伪造参与、重大异议丢失或重复写入者时，保持观察。无授权真实模型样本时各项指标记 unknown，样本量 0。
