# 信息设计案例：从复杂 Library 页面到任务中心工作台

> 设计案例。并未读取或修改真实 `src_qor` 页面，不代表已经通过用户测试。

## 原始需求（基于项目讨论的任务定义）

用户要快速知道某个 IP 的 LEF/Liberty 最新与次新有效文件、最近 5 次出现时间线、Formal NL 真实引用和最新 LEF × 最新 Liberty 的质量结果。文件很多、名称可能很长，供应商可能只交目录而不说明补丁包/全量包。

## Why / What / How

| 优先级 | Why | What | How |
|---|---|---|---|
| P0 | 找最新文件 | IP + View + Scope + path + source | 文件矩阵；默认直接显示最新/次新 |
| P0 | 比较两次出现 | 2 个 Occurrences + Diff | 最近两次出现一键比较，Diff 按变化类型筛选 |
| P0 | 判断正式使用是否同步 | FormalSnapshot + uses target | RAW 最新与 Formal 使用并列列 |
| P0 | 检查质量 | 最新 LEF、最新 Liberty、CheckRun + evidence | 每对文件状态、规则、来源、时间 |
| P1 | 回看历史 | 最近 5 次 Occurrences | 事件时间线/可展开历史 |

## 页面信息层级（不引入新的业务版本选择）

```text
项目 / IP 搜索
  └─ 文件定位 [默认首页]
       ├─ 文件矩阵: View | Latest Path | Previous Path | Source | Coverage
       ├─ 一键比较 Latest vs Previous
       ├─ 最新 LEF × 最新 Liberty 质量检查（有证据定位）
       └─ Formal NL 实际引用（独立来源）
  └─ 历史/高级检查 [需要时展开]
       ├─ 最近 5 次出现事件
       └─ 高级检查和历史快照
```

## 文件矩阵建议列

| View | Latest | Previous | 更新/来源 | 正式使用 | 状态 |
|---|---|---|---|---|---|
| LEF | R4/alpha.lef | R1/alpha.lef | manifest R4/R1 | R1/alpha.lef | 与 RAW 最新不同 |
| Liberty tt | R2/alpha_tt.lib | R1/alpha_tt.lib | manifest R2/R1 | 待查询 | 部分来源未知 |

上表值均为合成；在真实环境中，正式来源/有效性/顺序不明时必须显示 UNKNOWN，不能仿照示例补齐。

## 视觉/交互规则

- 默认只选一个 IP、定位最新与次新，不要求先选择两个完整交付版本。
- Source/Scope 与文件路径可点击定位，长路径可复制；“未观测”不等于“已删除”。
- Latest/Previous 只根据各 View 最近两次出现，不按整包 Release 名绑死。
- 用户切换 A/B 范围或选择不同 IP，应清除旧检查结果或标示证据绑定版本。
- `unknown_coverage`、`not_checked`、`fail`、`pass` 有独立文字，不依赖颜色。
- 文件详细差异过长时用折叠、分页或独立附件，不把几万字符内容塞 Excel 单元格。
- 不因为某个 IP 只有一个 LEF，就把它与所有历史 Liberty 交叉检查；仅最新 LEF × 最新 Liberty（按用户确认的 Corner）。

## 三个任务验收（待真实执行）

1. 用户不打开高级设置，直接指出 alpha 当前最新/次新 LEF 与来源。
2. 用户在 Formal NL 仍用 R1 的情况下，能准确说明为什么 RAW R4 和正式 R1 不矛盾。
3. 检查失败时用户能定位到准确文件对、规则及原始证据；检查未执行时不会误答 PASS。

## 架构设计与信息设计的分界

该方案定义“显示什么、怎样查、怎样比较”；数据是否真实、状态怎样算，由数据/数学/信息架构专家及现有业务实现提供。设计师不能靠视觉方案替代数据正确性。
