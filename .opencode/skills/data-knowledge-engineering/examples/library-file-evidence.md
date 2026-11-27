# 合成案例：IP alpha 的文件更新与 Formal NL 来源

> 全文为合成数据，不是 ai_lib 仓库的真实扫描结果。本例检验数据身份、更新、引用和缺失语义。

## 输入观察

| 交付 | LEF | Liberty | 说明 |
|---|---|---|---|
| R1 | `R1/alpha.lef` | `R1/alpha_tt.lib` | 完整观测 |
| R2 | 未观测到 | `R2/alpha_tt.lib` | 可能是增量目录；覆盖未知 |
| R3 | 未观测到 | 未观测到 | 只出现 README |
| R4 | `R4/alpha.lef` | 未观测到 | 可能是增量目录；覆盖未知 |

正式 NL 在一次单独的 inspection 中，链接目标是 `R1/alpha.lef`。

## 需要回答的问题

1. **在确认 R1→R4 为权威交付顺序、LEF 有效的前提下**，最新/次新 LEF 分别是 `R4/alpha.lef` 与 `R1/alpha.lef`。仅表示最近两次**出现**，不代表内容差异。
2. Formal 使用的是 `R1/alpha.lef`，所以不同于 RAW 最新。若没有 R4 是否已入库的信息，不要推断 NL 异常。
3. R2 没有 LEF 的观测**不等于**撤回了 R1。覆盖未知时应输出 `NOT_OBSERVED/UNKNOWN_COVERAGE`，不要 `DELETED`。
4. 如果交付顺序 R1/R4 不可信，就不能报告唯一最新；可以列候选并指出缺少顺序真值。

## 源头契约

- 最近两次出现的计算：`scope=(alpha,lef)` + 经确认的 delivery order + occurrence，交给数学专家审核。
- 正式来源：`snapshot(formal NL)` + 实际目标路径 + inspection 证据，独立记录。
- 联动检查：需要“最新有效 LEF”和“最新有效 Liberty”**各一份**，不可因为某 LEF 唯一而遍历所有 Liberty；Corner 范围应用户/规则确认。

## 最小错误反例

错误实现：按最新两个 Release R3/R4 查 LEF，会得到 `R4` 与空值；期望是 R4 与 R1。该错误来自把交付范围与 View 出现范围混为一谈。

## 需要的验证

运行 `examples/test_data_cases.py` 仅证明合成样例的参考实现满足所选公理；正式业务正确性还需真实来源顺序、链接和有效性检查。
