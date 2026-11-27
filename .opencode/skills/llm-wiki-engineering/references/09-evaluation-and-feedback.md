# 09 — 知识质量、失败场景与反馈闭环

## 1. 把质量分成六层
| 层 | 指标 | 测试方法 |
|---|---|---|
| Parsing | 表/图/页提取覆盖，单位准确率 | 解析后回查原始资料 |
| Retrieval | Recall@K、精确 IP/版本匹配、旧版误召回 | 固定问题/来源标注 |
| Evidence | 每条关键 Claim 的证据支持度/独立性 | 逐项对照源章节 |
| Reasoning | 冲突、历史、条件范围、未知判断正确 | 对抗案例与领域验收 |
| Publication | 索引同步、权限撤销、回滚与版本一致 | 故障注入测试 |
| Utility | 找资料耗时、错误重复率、人工复核比例 | 使用日志和真实工程师反馈 |

没有“知识页面数越多越好”的指标。必须保留无法评估的标志，不能因未测自动计 PASS。

## 2. 本包测试集分级
- `tests/failure-cases.json`：每条为待在真实 LLM/RAG 流程中重放的规格测试；包含 `id, category, question, evidence, expected_status, must_do, must_not`。它不是模型已经通过这些场景的证据。
- `scripts/evaluate.py`：仅对外部执行器输出的预测 JSONL，检验状态和必填证据 ID；**不自动调用模型也不验证答案语义**。
- `tests/test_scripts.py`：单元测试静态脚本的扫描、lint、搜索和发布安全边界。
- 用真实内网文档时，需领域专家建立 gold answer 和人工标注证据，不能用模型自己生成+自己打分的闭环冒充客观准确率。

## 3. 对抗类型
版本冲突、伪冲突、草稿优先级错误、Formal 未切换、同名 Macro、Corner 丢失、表格错单位、跨文档多跳、Top-K 误召回、权限外泄、知识循环论证、解析未知、历史不可重现、并发覆盖、索引发布失败、源撤权、代码未实现、错误负面断言、Prompt injection、用户反馈未经验证污染知识。

## 4. 失败后 Root Cause 分类
`SOURCE_GAP / PARSE_LOSS / IDENTITY_ERROR / WRONG_SCOPE / STALE_INDEX / EVIDENCE_CONFLICT / TEMPORAL_MISMATCH / UNSUPPORTED_CLAIM / ACL_LEAK / PROMPT_INJECTION / PUBLICATION_INCONSISTENCY / MODEL_REASONING`。
每次问题记录：用户任务、期望、观察结果、输入来源、根因、修复策略、回归测试 ID。相同失败不应一直只靠修改 Prompt 解决。

## 5. Feedback 闭环
工程师标注“错误/无来源/旧版/范围不适用” → 建立反馈 ticket 和候选冲突 → Data Knowledge/Domain Expert 核对 → Builder 改资源或流程 → Verifier 跑回归 → 经批准发布 → 关闭反馈。用户反馈只作为线索，不自动变成事实。

## 6. 缺口分析
用户多次问未覆盖问题时建立 `knowledge_gap`：主题、受影响用户、已搜索范围、缺失原因、计划来源和 owner。优先解决高频高风险缺口，而不是无差别爬取所有文档。

## 7. 真实验收建议
MVP：20 道真实问题 + 至少 12 类失败变体。底线：无未授权泄露、无已知真冲突被错误宣称确定、无旧版本冒充当前、无已确认事实无法回源；对不完整来源输出 UNKNOWN。具体正确率阈值根据领域基线和验收成本决定，不人为指定 100%。

## 8. 复利评估
可跟踪 4 周内复问任务耗时、证据定位时间、人工修正次数、旧版引用次数。若页数上涨但定位/准确度未改善，回收冗余知识结构；不因 sunk cost 继续维护无用页面。
