# 同词多义、历史版本与消费方

## 合成 Library

在同一 IP、文件角色、Corner 和 View 查询。交付 D2 发布后 slow/Liberty 仍只有 D1，slow/LEF 则 RAW 选 D2、Formal 暂指 D1。由 Owner 批准的术语先进入既有定义，再由产品、架构、测试和界面共用同一引用。

| 稳定 ID | 特征与时间 | 反例 |
|---|---|---|
| CON-DELIVERY | Delivery 由交付号标识，表示已观察的一次供应商交付 | “最新交付”为 D2 时，D2 无 slow/Liberty |
| CON-FORMAL | Formal 指目标环境在有效时点的真实引用 | D2 的出现不会自动替换 D1 正式引用 |
| CON-EFFECTIVE | Effective 依已批准策略推导，保留选择依据与适用时点 | 同一时点 RAW 为 D2、Formal 为 D1，界面仍显示两者 |
| CON-FILEINDEX | FileIndex 的逻辑定位范围包含 IP、角色、Corner、View，引用具体出现记录 | 同一个 View 下可有多个文件角色，同名文件也可出现在不同 Corner |

直接用不带限定的“最新文件”会让接口和界面错误返回 D2。核对现有声明 `CLM-RAW-FORMAL` 与其来源，有空缺时补提案。若 Owner 后续批准由 Formal 优先切换到另一套 Effective 规则，Change Set 引用既有 Decision、版本和生效日，保留旧声明可查询，另检查规则、选择接口、黄金样例、UI 标签与 Wiki 关联。用户问“能否直接使用 RAW？”时只在任务中留作问题，当前定义继续生效。

## 合成文本转换

“行号”可能指原始 UTF-8 记录的位置、过滤后序号，或 UI 折行的显示位置。合成目标批准的输出行号是原始文本的 1 起始位置且计入空行。空行后出现“测试”时，其原始行号为 3。产品要求、转换字段、验收例和帮助文本都使用同一含义。未批准的“跳过空行”建议进入候选讨论；既有输出语义和历史保持可查。

## 可复核范围

已有公开 Library 和转换 Oracle 可执行 `python3 -B tests/test_project_verification.py -v`。同一实验中的业务术语和预期以 [合成验收资料](../../../../tests/project_verification/) 为依据。Wiki 候选隔离可运行 `python3 -B tests/test_domain_glossary.py -v`，使用现有 Wiki 发布控制和正式快照查询。两条命令运行合成样例，领域真值仍来自目标 Owner。
