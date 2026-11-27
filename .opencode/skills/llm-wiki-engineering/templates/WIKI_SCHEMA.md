# Project LLM Wiki Schema — 项目初始约定

> 此文件在项目 `.thinktank/wiki/SCHEMA.md` 初始化后生效。若项目已有 SCHEMA，先兼容迁移，不自行覆盖。

## Layout
```text
.thinktank/wiki/
  SCHEMA.md             # 本项目的身份、范围、权限和页面约定
  index.md              # 主导航
  sources.json          # 一手资料登记；数据层
  claims.json           # 可核查主张；数据层
  pages/*.md            # Project/Concept/Decision/Method；浏览层
  changes/*.json        # 候选变更（可选）
  feedback/*.json       # 纠错与知识缺口（可选）
```

## Rules
- `page.id` 全项目唯一，`claim.id` 全项目唯一，`source_id` 全项目唯一；不可因为文件重命名复用另一对象 ID。
- 每条 confirmed/current Claim 至少有可访问一手来源与 locator；当来源失效、授权撤销或适用条件发生变化，应变更 lifecycle/访问控制。
- 页面仅引用 claims 并概述，不能凭 Wiki 作为独立原始证据。
- `scope` 与时间字段明确；不接受所有 corner 的隐式推断。
- 项目 wiki 使用 Git 记录差异；源文件保留在原内网目录，不自动上传通用智囊团仓库。
- 只有经明确授权时才修改 wiki；发布前 lint、领域审核、Verifier 回归和统一索引发布。

## Source Schema (minimal)
`{"sources":[{"source_id":"SRC-X","path":"../../raw/x.md","revision":"R1","source_kind":"spec","parse_status":"complete","acl":"internal","observed_at":"2026-11-09T10:00:00+08:00"}]}`

## Claim Schema (minimal)
`{"claims":[{"id":"CLM-X","page_id":"PAGE-X","kind":"fact","statement":"...","epistemic_status":"confirmed","lifecycle":"current","scope":{"project":"x","ip":"x"},"observed_at":"2026-11-09T10:00:00+08:00","evidence":[{"source_id":"SRC-X","locator":"p.1","relation":"supports"}]}]}`

## Change policy
以 source 变更触发，生成 Change Set，不全量重建。Source 删除/撤权需要重新评估声明和索引；不将来源日期自动当作规范权威。重大冲突保持 pending，不默默覆盖。

## Query contract
回答按 CONFIRMED/CONDITIONAL/CONFLICTED/UNKNOWN，附一手来源和范围；历史查询必须具备事件或 as_of 证据，不能用当前快照推断过去。
