---
name: architecture-navigator
metadata:
  version: "2.0.0"
description: 以单一可编辑架构模型，持续生成、校验与修订 C4 Context/Container/Component/Code、多分支流程图、领域图、数据血缘图、业务数据目录及离线 HTML；可追踪到职责、数据契约、源码与证据。适用于架构梳理、项目设计评审和增量更新。
---

# Architecture Navigator v2 — 可维护的 C4 / 多视图架构 Skill

## 0. 执行原则

**唯一来源 = `architecture_model.json`；HTML/SVG 是可重复生成的发布物。**

1. **先建模，再绘图**：不允许逐张图分别发明节点、改标题、画新箭头。
2. **C4 的结构骨架不可丢**：C1 系统边界 → C2 可运行应用/存储 → C3 应用内组件 → 有价值时的 C4 代码结构。C3 图不等于业务运行步骤。C4 不等于函数流程。
3. **流程、领域、数据与架构分层但关联**：Dynamic Flow / Data Lineage / Domain 图有自己视图；共享稳定的元素 ID 和来源事实，不能取代 C4。
4. **同一层级的完整性优先于华丽布局**：C3 必须能看到该 Container 的核心组件全貌，C4 必须能看到其被展开组件的主要代码元素及关键外部依赖。
5. **业务规则不从图中推断**：模型字段来自用户确认资料、实际代码或有明确状态的设计提案。`PROPOSED` 不能自动升格为 `VERIFIED`。
6. **每次改动先验证，再发布**：模型校验 → 生成所有关联视图 → 自动化测试 → 变更对照 → 输出 HTML 与模型。不得仅在 HTML 里替换文字蒙混过关。
7. **在确实需要时深挖**：不用强制每个包都画 C4；代码未知时可以只画 C3，并标记 C4 尚待源码核对。

## 1. 输入与可信度判定

依次读取：当前需求和设计边界 → 用户已确认约束 → 已有 JSON/架构模型 → 代码与测试（如可访问）→ CLI/配置/目录 → 先前 HTML。禁止以旧 HTML 的可视化结果作为唯一事实来源。

单节点可包含 `status`：
- `PROPOSED`：规划结构/接口/代码单元（例如给定拟定项目目录）；
- `VERIFIED`：代码、契约或人工核验记录已有可定位证据，必须填 `evidence_ref`；
- `CONFIRMED_BUSINESS_RULE`：确认过的业务规则，并不表示相应代码已实现；
- `UNKNOWN`：待核对，不能凭推测补上。

**差异分类**：业务事实、规划职责、已实现代码、演示数据，必须分开表述。特别是内部尚未存在的 `RevisionBuilder` 等示例代码元素只能写 `PROPOSED`。

## 2. 四级 C4 建模契约

| View | focus | 主图必须有 | 主图不能有 |
|---|---|---|---|
| C1 Context | 一个软件系统 | 人、外部系统、主系统、交互方向和用途 | 内部 Python package、业务实体 |
| C2 Container | 展开一个软件系统 | 应用运行单元、数据存储、主要外部依赖、系统边界 | 把 `sources/` 等模块冒充独立部署容器 |
| C3 Component | 展开一个运行 Container | 主要模块的全貌、模块间静态调用和数据依赖、外部背景 | 以 V05 的执行时间线替代组件图 |
| C4 Code | 展开一个 Component | 代码元素/模块/接口与静态关系、**相邻 C3 外部依赖** | 没看源码就写“已实现”、仅用算法步骤构成代码图 |

**跨层等价检验**：若 C4 中 `RevisionPublisher → storage/` 则 C3 应存在 `versions → storage`；如果没有，优先检查关系方向与含义，不直接凭画面改动事实。工具校验这类父级依赖。

**正确的节点类型**：`Software System / Container / Component / Code element / Data Store / Person / External System`。`DeliveryRecord / BusinessIP / EffectiveVersion` 属于数据或领域模型，不得误当 C3 模块。

## 3. 四类辅助视图

### 3.1 Dynamic / Business Flow

画真实的有向流程图：开始、动作、菱形决策、具名分支、结果/中止/人工待定。**判断节点至少两个有语义的不同分支**。动作另提供主责组件和数据契约引用。流程图不是 C4 的 C4 层级。

### 3.2 Domain / DDD-lite

明确对象与关系的类型（属于、关联、版本、引用、来源、人工采纳）。BusinessIP 不要求所有 SourceLibrary 都存在；正式 NL 作为共享来源，不能重复制造权威快照。

### 3.3 Data / Lineage

明确谁写、谁读、每个字段的来源和不可变身份；区分：权威固定记录、可重建索引/报表、人工采纳事件。不要用 HTML/Excel 当业务数据源。

### 3.4 Architecture Decisions & Evidence

每个重要组件至少能链接到：职责、输入、输出、关键约束、源码路径/拟定路径、验证状态。复杂设计抉择使用简明 ADR，不另发明重复的模块层级。

## 4. 模型与文件契约（执行必须遵守）

模型 JSON 是可编辑来源。`examples/ai_lib_architecture.json` 是演示基线。主要字段：

- `elements`: `{stable_id: {id,name,typ,parent?,summary,path?,inputs?,outputs?,status?,evidence_ref?}}`
- `relationships`: `[{id,scope,from_id,to_id,description,style?}]`
- `views`: `c1,c2,c3,c4_<component>,flow_*,lineage,domain`
- `module_order`: C3 内部组件稳定 ID 顺序
- `contract_details`: 契约的文件模式、生产者、消费者、关键字段、不变量
- `directory_tree`: `[{path,ref,description}]`；`ref` 指向现存元素 ID
- `code_view_notes`: 各 C4 模块的解释备注
- `view_settings`: 各视图 `rankdir: TB/LR`，控制布局
- `page_content`: 文案、场景问题、导航提示等（变动后也需重新生成）
- `primary_system_id` / `primary_container_id`: 当前 C4 聚焦主体

**ID 是接口，不是显示名。** 修改名称应只改 `name`，不改 `id`。真正要迁移 ID，必须同步迁移所有父关系、边端点、树与视图引用，并输出映射/迁移说明。

### JSON 不得破坏的关键结构

1. `Container.parent → Software System`；`Component.parent → Container`；`Code element.parent → Component`。
2. 每条边端点必须存在；每个关系 ID 唯一。
3. C4 对外依赖必须能映射回 C3；跨层反向箭头要人工解释。
4. `question` 节点有至少两条不同标签的分支。
5. `VERIFIED` 必有 `evidence_ref`。没有读到实际仓库就不能声称类已存在。
6. `work/` 是业务事实路径，`src/` 是程序结构；二者不能在 C4 主图里混为一层。

## 5. 项目实际模型与示例

演示模型用于离线验证。项目任务优先查找已有架构模型、真实源码和目标版本。将计划节点与有证据的实现明确标注，输出写入获准位置。ai_lib_qor 的历史演示说明见 `references/ai-lib-qor-example.md`。

## 6. 生成和验收的具体执行顺序

在 Skill 工程根目录运行：

```bash
python3 scripts/architecture.py validate --model examples/ai_lib_architecture.json
python3 scripts/architecture.py build --model examples/ai_lib_architecture.json --output examples/ai_lib_architecture.html
python3 tests/test_architecture.py
```

运行依赖：Python 3.9+。结构校验可直接运行，生成 SVG / HTML 时需要 PATH 上可用的 Graphviz `dot`。渲染器使用 Python 标准库。可配置项目允许的系统 Graphviz，或单独部署 Graphviz 离线运行包。HTML 内嵌 SVG、模型与交互脚本，浏览器运行不需要后端/网络。Playwright 仅为可选浏览器测试依赖：

```bash
python3 tests/browser_check.py examples/ai_lib_architecture.html
```

结果必须报告：校验通过/失败、元素数、关系数、视图数、渲染文件 hash、重复生成 hash 是否一致、编辑前后哪些视图受到影响、是否经过浏览器验证。

### 必测场景

- 连续两次生成相同模型 → HTML SHA256 完全相同（**同版本渲染器与 Graphviz 环境下**）。
- 将 `versions.name` 修改 → C3 与 C4_versions 更新，C1 SVG 不变。
- 新增一条 C3 边 → C3 SVG 更新，其他视图不意外改变。
- 端点不存在、父子循环、C4 没有对应 C3 依赖、判断分支缺标签 → 生成失败而不是静默接受。
- `PROPOSED` 擅自升级为 `VERIFIED` 却无证据 → 校验失败。
- 注入 `<script>` 等文字 → 必须在 SVG/HTML 中安全转义，不应执行或破坏生成。
- HTML 离线可查看 C1/C2/C3、8 个 C4 视图、3 个 Flow、Lineage、Domain、数据树与契约。

## 7. 后续修改策略

**不直接改发布后的 HTML**（否则下次生成会覆盖）。按修改类别选唯一入口：

| 需要修改 | 在哪里改 | 验证重点 |
|---|---|---|
| 名称、描述、源码路径 | `elements[id].name/summary/path` 或 `set-element` 命令 | ID 不变、上下层同步 |
| 箭头/接口/调用关系 | `relationships[]`（保持唯一关系 ID） | 方向、契约、C3/C4 对应 |
| 新增/删除模块 | `elements` + `module_order` + 相关 `relationships` + 需要时的 `c4_*` | 父节点/外部依赖 |
| 增加流程分支 | `elements` 新增决策/步骤 + `relationships(scope=flow_x)` | 判断至少两支、结束分支 |
| 添加文件/JSON 契约 | `contract_details` / `contracts` / `directory_tree` / `elements` | 谁产生/谁消费、目录是否真正存在 |
| 页面标题/摘要 | `page_content` | 发布 HTML 文案同步 |
| 改框图布局方向 | `view_settings[view].rankdir` | 可读性、布局稳定 |
| 改 CSS/交互组件 | `templates/studio_shell.html`，或在通用渲染器开发新组件 | 需运行浏览器回归 |

安全修改方式：

```bash
python3 scripts/architecture.py set-element --model examples/ai_lib_architecture.json \
  --id versions --field summary --value "有效版本计算、继承和发布的统一入口"
python3 scripts/architecture.py validate --model examples/ai_lib_architecture.json
python3 scripts/architecture.py build --model examples/ai_lib_architecture.json --output examples/ai_lib_architecture.html
```

新增边/元素或调整流程请按 `references/editing.md` 进行 JSON 修改后校验，不要手工修改生成 SVG 的坐标。**一次源模型修改可影响多张图，但元素 ID、责任和存储契约的事实来源只有一份**。

### AI/Codex 增量修改建议：优先提交小 Patch

对于长期迭代，不建议让 Agent 重新输出整份 60KB+ JSON。可先提交一个 `architecture.patch.v1`，通过 `scripts/patch_model.py` 执行：

```bash
python3 scripts/patch_model.py examples/sample_change.patch.json --dry-run
python3 scripts/patch_model.py examples/sample_change.patch.json
python3 scripts/architecture.py build
```

Patch 支持 `set_element / set_relation / add_relation / remove_relation / set_content / set_contract`；它先在内存中应用全部操作并验证，失败则拒绝写盘，成功则保留 `.bak.json` 备份并原子替换模型。修改 C3/C4 结构时仍必须人工审查新的关系是否真实成立。Patch 字段及说明见 `references/editing.md`。

## 8. 交付与不足说明

交付：① Skill 文件与 `references`；② 可编辑模型 JSON；③ 渲染器与 HTML 模板；④ 独立 HTML；⑤ 自动化测试与实测结果。默认静态 HTML 可离线阅读，但**不提供浏览器内任意拖拽修改后持久保存图结构**；要编辑模型，应修改 JSON 并重建。

当前模板的导航与页面说明针对 ai_lib 作了适配。迁移到新的产品时应更换 `page_content`、业务视图与领域契约，并审查模板中可能残存的案例专用说明；不要将 ai_lib 特有的流程/字段视为普遍标准。C4 官方规则及 Structurizr 模型优先参考 `references/sources.md`。

**输出不稳定的判定**：同环境相同输入两次生成结果不同；编辑某个对象后其 C3/C4 图不一致；引用丢失却能发布；不同视图的实体被悄悄重命名/改状态。以上任一出现，阻止交付。

## 使用源码索引补充证据

对 Python 项目，可从 `tools/codebase_index.py` 的 `build` 和 `query` 获取声明与显式导入位置。使用项目中的工具路径及项目外的获准证据目录。按 `codebase-architecture-review` 的查询流程复查源行、哈希、扫描覆盖和未解析项；查询返回 `STALE` 时重建索引。

只把已核对的源码位置作为 `architecture_model.json` 元素与关系的 `evidence_ref`，并记录版本或内容指纹。静态导入可以支持一个注明语义的源代码依赖假设。将动态装配、运行路径、业务数据流等放在相应证据层；另行获取运行观察后再调整状态。索引是可重建的查证资料，现有架构模型仍用 `scripts/architecture.py validate` 验证，之后按既有流程生成 HTML。
