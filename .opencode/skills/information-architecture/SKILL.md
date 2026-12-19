---
name: information-architecture
description: "需要梳理复杂系统的业务对象、身份、属性、关系方向/基数、事件/状态/变化、领域术语消歧、概念图谱及任务导航时加载；侧重信息意义与结构，不代替数据实现或视觉 UI。"
---

# Information Architecture — 对象、关系、状态与变化

## 一、要解决什么

将用户的真实判断任务转化为一个**可查询、可解释、能随变化演进的语义结构**。重点不是创建大规模 Ontology，而是让系统对“谁是什么、什么与什么相关、何时变化、从何得知”没有歧义。

信息架构在这里同时包含**概念/本体层**（意义）与**信息查找层**（用户如何定位）。但它不等于数据库 schema，不等于 API 字段，也不等于 UI 布局。

## 二、输入与任务驱动法

先列出 3 个最重要的用户问题（可按用户任务增减）。例如：

- 某 IP 的最新和次新 LEF 分别是什么？可追溯来源吗？
- 正式 NL 实际使用哪个版本的文件？与 RAW 最新有何不同？
- 最新 LEF × 最新 Liberty 是否已执行某项联动检查？证据在哪里？

每个问题都要能映射到**对象 → 关系路径 → 证据**。若没有可信路径，不得补出一条图谱边来使图“完整”。

## 三、六步语义建模

### 1. 划定对象与身份

区分：**类型**（FileOccurrence）、**实例**（`R4/alpha.lef`）、**属性**（path）、**关系**（uses）、**事件**（observed/ref_updated）、**派生状态**（latest RAW）、**证据**（manifest 行）。同一个显示名称不保证同一个身份。**同一 View 下可以有多个逻辑文件角色及候选集合**，不可默认 View→单一最新文件。

每个对象回答：用户为什么需要它？身份键是什么？它何时产生/失效？谁维护它的真值？没有实际需求的对象不建模。

### 2. 定义有语义的边

关系表至少包括：`source_type`、`relation`、`target_type`、方向、基数（0..1/1..N/N..M）、时间范围、来源和可否缺失。不要把 `appears_in`、`uses`、`replaces` 都称 `related_to`。

示例：`FormalNL --uses_at(snapshot T)--> FileOccurrence`；不代表这条边在所有时间都为真。

### 3. 状态≠事件≠关系

- 状态：在指定上下文/时间下评价出的谓词或值（valid/checked）。
- 事件：发生变化的事实（delivery observed、NL relink、file removed）。
- 关系：对象之间可以被追溯的连接（belongs、uses、derived_from）。

“最新、次新、正式、有效、检查通过”常属于**不同维度的派生判断**；不要做成一个互斥枚举。需要明确 `latest` 的 Scope、顺序依据、有效性定义。

### 4. 变化模型与时间查询

至少回答：发生什么事件后哪些边/状态应变化？哪条证据仍保留？如何查询某个历史时刻？当数据晚到、规则变更时是否能重算？

知识图谱可采用“对象节点 + 有语义边 + 证据/时间”组织，但第一版可以是 Markdown/JSON/SQLite 的简单表示，不强制上图数据库。

### 5. 映射用户任务与导航层级

用户可能从 IP 概览定位到 View 文件，再到最近两次出现、来源、正式使用和质量结论。用表明确：

`用户任务 -> 目标对象 -> 必需关系 -> 可选过滤 -> 详情证据`。

导航分类、页面结构可以依据任务重组；不要把页面标签反向当作真实实体类型。

### 6. 反例复核与最小化

用至少一条正常路径和一条失败路径检查模型：同名跨 IP、同一 View 下多文件/多 Corner、角覆盖未知、Formal 滞后、时间无法全序、关系无来源。删除没有被任何用户问题使用、也不承担证据约束的节点与边。

## 共享领域词汇与决定

同一用词出现多种含义时，先用真实任务和反例确定范围、实体身份与时间语义。标出会改变用户结果或接口的差异。联合 `product-requirements` 核对用户目标和 AC，`data-knowledge-engineering` 对照身份与来源，`mathematical-modeling` 复核排序与反例。请项目 Owner 或已授权的领域负责人批准定义或语义变更。

每个核心术语保留稳定 ID、名称和同义词、精确定义及反例、范围与有效时间、身份键和关系、来源、批准状态与决定引用。检查下游业务规则、接口、测试、界面和知识引用。同词不同义时显式限定范围。仅提问、讨论或设想保留为待确认事项。

已有 Wiki 时，通过 `llm-wiki-engineering` 查找同一 Concept/Decision 的声明 ID 和已发布快照。共享表采用导航引用。定义变化走既有 Change Set，保留旧有效时间及稳定引用，由独立 `knowledge-evaluation` 复核后按批准流程发布。无 Wiki 时沿用现有权威定义位置；确有需要时，仅拟轻量导航或定义候选，取得 Owner 批准后再形成正式知识。

详见 `references/domain-glossary.md`、`templates/DOMAIN_GLOSSARY.md` 与 `examples/domain-glossary-walkthrough.md`。

## 四、与其他专家的接口

| 协作对象 | 你提供 | 对方负责 |
|---|---|---|
| Data Knowledge | 对象/关系语义、身份规则、查询路径 | 字段可用性、实际来源、更新实现 |
| Math Algorithm | 有效性/顺序/关系前提 | 形式化选择、算法与正确性证明 |
| System Architect | 概念边界、状态所有者建议 | 模块与运行边界、接口/演进 |
| Information Designer | 用户任务、对象结构、关系和状态真义 | 表格/图/交互和视觉编码 |
| Communication Expert | 术语与状态定义 | 面向不同受众准确表达 |

## 五、交付物与验收

**必须按任务规模选择：**

- 对象字典（名称/定义/ID/属性/生命周期/证据）；
- 关系表（方向/基数/时间/来源/可空）；
- 语义图（若有助于沟通，Mermaid/表格均可）；
- 事件→状态影响表；
- 用户任务→查询路径→证据位置；
- 至少一个证明错误结构会误答的反例。

检查：1）每个关键问题有查询路径；2）核心关系有来源；3）latest/formal/valid 不会相互覆盖；4）孤立节点是否有必要；5）数据层和 UI 层知道如何消费该模型。

## 六、配套文件

- `references/ontology-and-state.md`：实体、属性、关系、事件、状态及时间建模规则。
- `examples/library-semantic-map.md`：IP/View/File/Formal/Check 图谱与双时间语义。
- `examples/agent-system-map.md`：跨领域案例：智囊团的 Agent/Skill/Task/Tool/Artifact。
- `templates/INFORMATION_BLUEPRINT.md`：按任务输出蓝图。
