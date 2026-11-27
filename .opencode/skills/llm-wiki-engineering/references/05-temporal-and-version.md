# 05 — 版本、时间、有效性与历史重放

## 1. 一个“最新”往往不够
同时存在：`source_date`（文档发布日期）、`delivery_date`（供应商交付时间）、`effective_from/to`（规范/文件适用期）、`formal_link_time`（NL 切换）、`observed_at`（扫描时间）、`decision_at`（团队决策）、`commit_at`（代码版本）、`reviewed_at`（最后复核）。
- `latest delivered` 不推出 `formally linked`。
- `latest document` 不推出 `approved specification`。
- `accepted decision` 不推出 `implemented`。
- `observed now` 不足以严格还原过去某个时点。

## 2. 双时间视角（简化版）
记录 `valid_time`（事实被认为在业务世界何时成立）和 `recorded_time`（知识系统何时获知）即可避免大多数时序错误。
例如：11 月 8 日才发现 NL 11 月 5 日已经切换。询问“11 月 6 日系统当时认为是什么”与“根据现在证据 11 月 6 日实际上是什么”是不同问题；需要明确选择视角。

## 3. 回答历史问题的最低条件
用户问 `as_of=2026-11-06`：首先找到对应的源快照/事件日志，验证正式链接记录包含事件时点；如没有快照或审计记录，只能报告 **无法从当前状态可靠重现**。不能把当前 NL 链接回填过去。

## 4. 与 ai_lib RAW-first 对齐
- `latest` / `previous` 针对同一逻辑文件身份的最近两次有效出现，跨交付跳跃合法。
- Formal NL 是对某个实际文件出现的引用，RAW 文件最新不意味着 Formal 已跟进。
- 正式文件可以是目前 RAW 的次新，甚至更老；应报告实际来源与滞后程度，不能硬压成二元状态。
- `newest LEF × newest Liberty` 质量检查是给定文件选择政策，不等于检查所有历史 Liberty。
- 不以文件 hash 决定语义版本、交付有效性、次新；文档来源扫描中的 digest 只用于发现字节变化。

## 5. 事件结构与状态迁移
每个重要变化记录：`event_id, event_type, object_id, from_state, to_state, effective_at, observed_at, source_id, author, approved_by`。
对于未验证的变更仅作为 proposed event，不改变当前事实；批准新设计会使旧 decision 的生命周期 superseded，但对应实现状态仍需运行检查。

## 6. 多版本材料并存的检索策略
- 用户指定版本：严格过滤和引用该版本；如果找不到不能改用最新版本假装回答。
- 用户问当前：优先当前批准/正式使用语境，但展示版本范围；仅拥有历史资料时明确历史。
- 用户问版本差异：返回两个各自的来源与适用范围，区分文件内容差异和设计决策差异。

## 7. 错误示例与修正
“11 月 6 日正式库使用 R103，因为 R103 在 11 月 3 日交付” —— 错误，缺失 NL 11 月 6 日实际 link 证据。
“当前规格一定采用 11 月 8 日的草稿，因为它最新” —— 错误，批准状态和有效期未知。
