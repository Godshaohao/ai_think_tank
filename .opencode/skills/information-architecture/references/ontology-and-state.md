# 信息架构的概念、关系和状态建模

## 核心辨析

- **Type**（类）：如 FileOccurrence、IP、View、FormalNL、QualityCheck。
- **Instance**（对象实例）：如 `alpha / physical LEF / R4` 的一次出现。
- **Identity**（身份）：哪些属性共同确定“同一实例”或“同一逻辑对象”。
- **Attribute**（属性）：path、corner 等与实例相关的值，不一定有独立生命周期。
- **Relation**（关系）：`belongs_to`、`appears_in`、`uses`、`derived_from` 等，必须指定方向、基数、时间和证据。
- **Event**（事件）：`observed`、`linked`、`replaced`；应尽可能具有时间和来源。
- **State**（状态）：在特定 Scope、时刻和规则下可判断的谓词，如 `is_current_raw(scope,t)`；不少状态是派生查询，不是一个数据库枚举字段。
- **Evidence**（证据）：关系成立的依据；可以是日志行、文件、文档段落或测试输出。

## 关系表的最小格式

| 源类型 | 边 | 目标类型 | 基数 | 时间/证据 | 关键反例 |
|---|---|---|---|---|---|
| IP | owns | View | 1:N | 项目注册表 | 某 IP 无该 View |
| View | has_occurrence | FileOccurrence | 0:N | 观测快照 | R2 未出现 LEF |
| FormalNL | uses | FileOccurrence | 0:N across views | 指向路径的 snapshot | NL 仍使用 R1 |
| CheckRun | evaluates | FileOccurrence | N:M 视规则 | 运行证据 | LEF×Lib 成对检测 |
| Claim | supported_by | Evidence | 1:N | source locator | 报告未附来源 |

基数应来自真实业务要求。上述为讨论示意，不能直接当作生产 Schema。

## 时间建模

有两种不同的时间问法：

- 当时实际发生了什么？（有效时间 / event time）
- 我们什么时候得知它？（观察时间 / record time）

当用户需要历史追溯、晚到数据和纠正旧观点时，需明确两个维度。不要为了显示历史而在第一版引入复杂的双时态数据库；最小字段/事件表可能已经足够。

## 状态一致性检查

1. `latest RAW` 按哪类 Scope 和哪种顺序推导？
2. `formal uses` 在什么正式快照和时刻成立？
3. `valid` 是解析合法、业务允许，还是 checker PASS？
4. `check PASS` 针对哪次文件组合、哪个规则和哪个时间？
5. 该结论依赖哪条证据、能否从对象关系定位？

## 知识图谱的作用与边界

图谱在此可以先指**概念图和来源关系图**，并不要求 Neo4j/RDF。特别要区分：用于设计思考的图谱（节点/边可能是假设）与运行数据中的事实图谱（节点/边需要真实证据）。缺失关系不是“显示不完整”，可能是事实不可得。

来源参考：W3C PROV-O https://www.w3.org/TR/prov-o/
