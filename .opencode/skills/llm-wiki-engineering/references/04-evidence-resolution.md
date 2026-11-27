# 04 — Evidence Resolution：可靠证据判断与冲突裁决

## 1. 两个禁止混淆的分数
`retrieval_similarity` 只能说明搜索文本相关性，不能说明真实性；`confidence` 必须由来源可靠性、适用性和证据充足程度解释，不能生造一个单一神奇百分比。

## 2. 必须执行的六步判断
1. **Scope Match**：命题是否谈同一 IP/Macro/corner/mode/版本/时间？范围不合则不是直接对立。
2. **Source Check**：原始源是什么？批准规范、供应商资料、现行代码、实际 NL、Wiki 二手总结、测试？可访问吗？独立吗？
3. **Temporal Check**：适用时间、观察时间、版本顺序、正式链接的事件时间？缺失时不能回答 as-of 历史问题。
4. **Consistency**：`agree/compatible/different-scope/conflicted/unverifiable`；针对单条结论核对句子及上下文。
5. **Sufficiency**：本问题是否需要多份证据、parser 真值或测试？关键字段缺失时应补检索或回答 UNKNOWN。
6. **Decision**：`CONFIRMED / CONDITIONAL / CONFLICTED / UNKNOWN`，给出引用、限制与下一步。

## 3. 按问题类型选权威来源（不是全局排序）
| 问题 | 优先依据 | 不应使用什么直接代替 |
|---|---|---|
| Formal NL 实际 link | NL 路径解析记录及时间快照 | 最新 RAW 路径或 Wiki |
| RAW 最新/次新 | 确定性文件定位输出 | 文档修订日/LLM 推断 |
| IP 官方允许的参数 | 适用版本正式 Datasheet/批准 Spec | 未审草稿、其他 IP 参数 |
| Pin 实际存在 | 指定版本 LEF/Verilog parser + 原文 | 教程或向量近似结果 |
| 当前检查通过 | 指定版本与 Corner 的 Check Engine 结果 | 规则文档或旧报告 |
| 为何选择设计 | 批准的 Decision Record | 任意聊天摘要 |
| 已实现功能 | 指定提交代码 + 运行测试 | PRD 预期或设计评审 |

## 4. 冲突处理决策树
- `scope differs` → 说明各自适用条件（CONDITIONAL），不消除信息。
- `same scope, same claim` → 合并证据，检查独立来源，不重复事实。
- `same scope, contradictory claims` → 检查来源权威与批准关系；能依据正式变更决策替代则 SUPERSEDE，否则 CONFLICTED。
- `one is missing / parsing partial` → UNKNOWN 或带明确限制的 CONDITIONAL。
- `spec vs implementation` → 并列报告而不是二选一；如需验证具体状态，交给运行脚本或领域专家。

## 5. 证据矩阵示例（虚构）
| Claim | Source | IP | Mode | Corner | Rev | Value | 结论 |
|---|---|---|---|---|---|---|---|
| C1 | Datasheet R3 | SRAM_A | standby | TT | R3 | 0.75V | 条件化 |
| C2 | Guide R3 | SRAM_A | active | FF | R3 | 0.935V | 与 C1 不直接冲突 |
| C3 | Draft R4 | SRAM_A | standby | TT | R4 | 0.80V | 待审核，不可自动顶替正式 R3 |

## 6. 不要轻易断言不存在
检索没有返回目标知识时，至少审查：源清单是否完整、解析是否完成、权限是否限制、IP 别名是否匹配、Top-K 是否截断、索引是否最新。只要其中一个未知，不应说“该功能不存在/不支持”。

## 7. 输出证据包
`claim/result/scope/evidence[{source_id,revision,locator,relation}]/conflicts/excluded_sources/coverage/unknowns/owner/action`。对高风险数字结论要可返回原始页面/代码行，最好人工复核关键信号和单位。

## 8. 专业裁决边界
AI 可以识别候选冲突，不能自行成为批准者。对涉及接口、功耗、频率、时序、签核结论的实质冲突，应提交 IP owner / PD / Library 领域专家，保留 Pending/CONFLICTED 直到确认。
