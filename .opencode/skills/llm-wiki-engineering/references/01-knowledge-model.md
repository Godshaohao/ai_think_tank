# 01 — 知识模型：对象、声明、来源、关系、状态、变化

## 1. 从语义上分离七个对象
1. **Source**：一手原始证据，例 PDF 的第 12 页、Git 提交行、正式 NL 链接解析输出。Source 有权限和版本。
2. **Entity**：稳定身份，例 IP、Macro、文件、Corner、算法、模块、团队术语。
3. **Claim**：可判断真假的具体主张，例如“正式 NL 在 T 时刻使用 R101 LEF”。
4. **Scope**：主张的适用范围：项目/IP/文件角色/corner/模式/时间/环境。
5. **Relationship**：有语义的边，`depends_on/supports/contradicts/supersedes/applies_to/verified_by`，不能因为同名自动创建。
6. **Wiki Page**：便于人阅读的 Project/Concept/Decision/Method 页面；可引用多个 Claim，但不是一手证据。
7. **Change Event**：来源、主张、页面、实现状态和责任的变化，不等于一个“最新版本”标签。

## 2. 不要混用四个维度
| 字段 | 值 | 含义 | 反例 |
|---|---|---|---|
| `kind` | fact/concept/decision/method/hypothesis | 知识性质 | 将假设记录成已证实 fact |
| `epistemic_status` | confirmed/inferred/hypothesis/unknown | 支持程度 | LLM 自称 confirmed |
| `lifecycle` | current/review_needed/superseded | 可用状态 | 删除老方案不留历史 |
| `implementation_status` | proposed/accepted/implemented/verified | 工作阶段（必要时） | 把 approved 变成 deployed |

“已确认”和“当前”是两个正交概念：一条已确认的历史事实可以 `confirmed + superseded`（后者表示当前规范已被替代，不代表历史事实虚假）。

## 3. 最小记录（JSON 是机器接口，MD 是人读页面）
```json
{
  "id": "CLM-001",
  "page_id": "PAGE-LIB-CHECK",
  "kind": "decision",
  "statement": "最新 LEF 与最新 Liberty 按适用组合执行接口检查",
  "epistemic_status": "confirmed",
  "lifecycle": "current",
  "implementation_status": "accepted",
  "scope": {"project": "ai_lib", "view": "lef-liberty", "applicable_to": "current-effective"},
  "observed_at": "2026-11-09T09:00:00+08:00",
  "evidence": [{"source_id": "SRC-DECISION-001", "locator": "decision.md#conclusion", "relation": "supports"}],
  "depends_on": [],
  "supersedes": ["CLM-OLD-CHECK"]
}
```
`confirmed` 的意思是此设计决策经过真实记录确认，不表示代码已完成。数据必须进一步区分是否已实现及验证。

## 4. Identity / Alias / Scope
- 实体 ID 由已有系统的 canonical ID 复用；不能单凭文件名识别 IP 或 Macro，别名独立记录 `aliases`，含来源。
- 对同名不同实体（同 Macro 名但不同 IP、不同 vendor/technology），保留不同 ID。
- 文件身份 ≠ 文件版本 ≠ 文件路径：`file_role` 标识逻辑用途；delivery/revision/path 标识当前出现。文件最新/次新由既有解析器确定，Wiki 不重算。
- Corner、mode、PVT 是工程范围的一部分，丢失时不得输出无条件比较结果。

## 5. Claim 的证据关系
| 关系 | 作用 | 示例 |
|---|---|---|
| supports | 原文支持主张 | Datasheet p.12 有电压范围 |
| contradicts | 原文直接反驳主张 | Approved Spec v2 同范围写不同最大值 |
| supersedes | 新决定替代旧决定 | A 方案被 B 取代 |
| depends_on | 推理或方法前提 | 判断电压需先确认版本 |
| verified_by | 测试/检查真正验证 | Check Engine 输出对应签名 |

多份 Wiki 引用同一 PDF 不是独立证据；要用 `source_id` 去重并判断来源传播链。若维持来源物化索引，可用 source_id+locator+revision 区分具体证明位置。

## 6. 哪些关系不该建立
- 仅因两个页面都提到 SRAM 不自动建“依赖”。
- 仅因两条结论相似不自动设定 equivalence。
- 有向循环关系不是全部错误（概念互相参照可合法），但“证明依赖”循环且没有外部原始证据会造成自我证明，应被标记。

## 7. 页面模板
Page 至少：`id, type, title, confidence, lifecycle, last_reviewed`，正文：问题与结论、适用范围、关联 Claim/来源位置、相关对象、变化事件、失效前提、待验证项。必须有项目路径上的唯一 ID，页面拆分以导航价值为依据。

## 8. 数据一致性
`source_registry` 维护一手来源；`claims` 维护可核查主张；`pages` 只展示精选知识；`index.md` 导航；`changeset` 描述候选修改；`release manifest` 定义可查询快照。名称、时间、作用域如有冲突不能静默覆盖。
