# HTML 后续修改指南（ai_lib 实例）

**不推荐直接手改 HTML**。真正可维护的链是 `JSON → validate → Graphviz 生成 SVG → 注入 HTML 模板`。只有视觉样式和交互改模板。`examples/ai_lib_architecture.html` 可以单文件分享；用户拿到的 HTML **不等于**新的模型权威。

## A. 改文字（最常见）

```bash
python3 scripts/architecture.py set-element --id versions --field name --value "versions/ · 有效版本引擎"
python3 scripts/architecture.py build
```

它会更新 C3 组件图、C4 放大视图、右侧节点详情与导出的模型。Stable ID 仍为 `versions`。

也可以编辑 JSON：

```json
"versions": {
  "id": "versions",
  "name": "versions/ · 有效版本引擎",
  "typ": "Component",
  "parent": "runner",
  "status": "PROPOSED"
}
```

上面为**字段节选**，不应整段替换掉其余原有字段。

## A2. 让 Agent 使用 JSON Patch（更适合频繁迭代）

Agent 可以只提交以下文件，不重写整个 `architecture_model.json`：

```json
{
  "patch_version": "architecture.patch.v1",
  "operations": [
    {"op": "set_element", "id": "versions", "field": "summary", "value": "计算完整有效版本"},
    {"op": "set_content", "field": "scenario_question", "value": "谁负责更新并发布新 Revision？"}
  ]
}
```

执行 `python3 scripts/patch_model.py my_change.patch.json --dry-run` 先看修改范围，确认后去掉 `--dry-run` 执行并重新生成 HTML。Patch 默认备份模型，仅在**全部操作通过校验**后提交；修改某一条关系的描述或添加/删除关系，也有 `set_relation`、`add_relation`、`remove_relation`。不支持的复杂操作请先编辑源 JSON 再进行完整验证。

## B. 新增/修改一条箭头

找到 `relationships[]` 追加一个唯一 ID：

```json
{
  "id": "cluster_runner:versions->reporting:change-001",
  "scope": "cluster_runner",
  "from_id": "versions",
  "to_id": "reporting",
  "description": "直接提供版本摘要（设计讨论）",
  "style": "dashed"
}
```

这表示 C3 静态依赖，**不自动代表执行先后**。它会使 C3 图更新，但 C1/C2/Flow 不应无端改变。修改关系的 `from_id/to_id` 要同步审查 C4 结构；如在 C4 新增 `ver_publish → reporting`，则相应的 `versions → reporting` 必须存在于 C3。

## C. 添加新组件

1. `elements` 追加稳定 ID、`typ=Component`、`parent=runner`、职责、真实或拟定路径、可信状态。
2. `module_order` 插入该 ID；在 `relationships` 声明谁调用它以及它依赖谁。
3. 如果已有充分的内部结构信息，追加 `Code element`（`parent` 指向这个组件）以及 `cluster_code_<id>`、`C4_<id>` 的内外关系，再把 `c4_<id>` 加入 `views`。
4. 更新与组件相关的文件契约/目录（如果确实新增数据权威）。
5. 运行校验和浏览器检查。没有代码证据的元素必须标 `PROPOSED`。

注意：现有案例的 8 个模块并非实现已核实；不要将拟定的新类写成 VERIFIED。

## D. 修改流程图

- `elements` 新建 `Flow step/activity/question/success/stop` 元素；
- 在 `relationships` 按 `scope=flow_raw` 或其他指定流程添加有向边；
- 对 `question` 至少存在两个不同、非空的出口标签，如“是/否”；
- 某一分支终止时，要明确连接到 `stop` 或后续动作。

例如将检查失败单独留下 Review：在 `flow_raw` 增加判断与失败出口，但不要自动将“检查 PASS”推断为“已采纳”。

## E. 修改 work 目录和 JSON 说明

1. `directory_tree` 更新业务路径与负责对象引用（`ref` 必须存在）。
2. 修改契约时，更新 `contract_details[契约ID]` 的 `filename/producer/consumers/purpose/fields/invariant`。
3. 确实新增契约时，也要新增 `Data contract` 类型的 `elements`，并将 ID 写入 `contracts`。
4. 数据血缘箭头在 `relationships(scope=data_lineage)` 声明；不能只改表格不改图。

`work/` 根路径可配置；目录是规划结构时务必保留 PROPOSED 声明。HTML/Excel 不应变成第二套数据权威。

## F. 改颜色、图形与布局

- 图形类别配色、形状、边线：`scripts/architecture.py` 的 `dot_kind()` 与 `build_svg()`。
- 横/纵布局：模型 `view_settings.c3.rankdir=TB/LR`，不改 SVG 坐标。
- 页面字体、顶部导航、表格、专注模式：`templates/studio_shell.html`。
- 页面展示文案：优先 `page_content`，模板中的案例专有说明需要更新时仍修改模板。

改了模板后重建 HTML 并运行 `tests/browser_check.py`。

## G. 最快验证与回退

```bash
cp examples/ai_lib_architecture.json examples/ai_lib_architecture.backup.json
python3 scripts/architecture.py validate
python3 scripts/architecture.py build
python3 tests/test_architecture.py
# 有 playwright 时：
python3 tests/browser_check.py examples/ai_lib_architecture.html
```

建议将模型与模板提交 Git。实际验证/回滚均以 Git diff/commit 为准，不能仅保留最终 HTML。

## H. 编辑行为边界

现版本提供**源模型编辑后重建**，不是 HTML 浏览器内的模型编辑器，也不是自动扫描代码后的实时同步。将来若需要非技术人员在浏览器里编辑节点与连线，应增设 schema-aware Editor、撤销/重做、变更审查和模型导入导出机制；不能仅靠改变 SVG `<text>` 标签后称为架构编辑。
