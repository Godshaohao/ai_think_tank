# 合成案例：Library 信息架构蓝图

> 示例只展示语义建模，文件顺序是否权威、RAW 数据能否盘点和 Formal 真实指向均需要项目证据确认。

## 用户任务

Q1: 找到 alpha IP 的最新/次新有效 LEF，知道真实路径。
Q2: 对照正式 NL 实际使用的 LEF。
Q3: 查询最新 LEF 与最新 Liberty 的质量检查结果，并定位证据。

## 最小对象模型

| 对象 | 身份 | 必要关联/属性 |
|---|---|---|
| IP | ip_id | View（0..N） |
| View | ip_id + view_role + 可选 corner | Occurrence 列表 |
| FileOccurrence | 逻辑 View + 交付身份/观测身份 | path、provenance、有效性来源 |
| FormalSnapshot | formal configuration + inspection time | uses → FileOccurrence/路径 |
| CheckRun | check_id + run_id | evaluates → 文件对；has → result/evidence |
| Evidence | 来源 ID + locator | supports → 某条结论 |

## 关系图（关系方向是设计约定）

```mermaid
flowchart LR
  IP[IP alpha] -->|owns| L[LEF View]
  IP -->|owns| B[Liberty View tt]
  L -->|has_occurrence| R1[R1 alpha.lef]
  L -->|has_occurrence| R4[R4 alpha.lef]
  B -->|has_occurrence| LB[R2 alpha_tt.lib]
  F[FormalSnapshot T] -->|uses| R1
  C[CheckRun K] -->|evaluates| R4
  C -->|evaluates| LB
  E[Evidence ref] -->|supports| C
```

此图表示关系类型，并未证明图中的所有业务事实都已被实际读取。

## 查询路径

- Q1: IP → View(scope=LEF) → Occurrences → 由经验证的顺序/有效性算法选择最新与次新 → 对每个返回 source_locator。
- Q2: FormalSnapshot(T) → uses → FileOccurrence / link target → 检查是否与 Q1 的 latest 不同。
- Q3: 最新有效 LEF + 选定 Liberty(scope=corner) → 对应 CheckRun → result/evidence。不要把旧 CheckRun 的 PASS 挪给新文件组合。

## 两个最小反例

1. R2/R3 没有新的 LEF：不能从“最新两个交付”反推最新/次新 LEF。信息结构必须保留每个 View 的历史出现。
2. Formal NL 使用 R1，而 RAW 最新为 R4：不能只有 `state=latest/formal` 单选字段；这两个结论各有上下文与证据。

## 信息架构→页面交接

给信息设计师的契约包括：一行对应哪个 Scope、哪些列能被真正查询、哪个状态是 UNKNOWN、哪条关系有证据链接。是否使用矩阵/时间线/图谱由信息设计师依据用户任务决定。

## 多文件/多 Corner 例外

上面为了讲清关系，以单个 LEF、单个 Liberty tt 的合成范围示例。真实 IP 可能存在多个 Liberty 文件、多个 corner 或多个 Verilog 文件。此时 `View` 到 `LogicalFileRole`/`EffectiveFileSet` 可能为一对多；查询“某 Corner 最近两次出现”与“当前整套有效文件集合”必须分别建模，不能从单文件示例外推。
