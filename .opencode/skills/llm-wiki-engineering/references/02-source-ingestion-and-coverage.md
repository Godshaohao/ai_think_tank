# 02 — 多格式资料处理与知识覆盖率

## 1. 先盘点文件，而不是先转 Markdown
输入可以是 PDF、DOCX、PPTX、Markdown、TXT、HTML、CSV、XLSX、Git 代码、LEF/Liberty/Verilog、数据库 JSON。
输出第一阶段是 Sources Inventory：每份文件的 source_id、路径、版本、所属 IP/类型、大小、发现时间、拥有者、ACL、解析策略、处理状态。千万不要暗示扫描目录意味着已理解内容。

## 2. 按资料类型选择解析器
| 输入 | 方法 | 重要失真 | 如何核验 |
|---|---|---|---|
| 可选中文字的 PDF | 按页文字/表格/标题抽取，产出可引用定位 | 页眉和脚注混乱、跨页表 | 回原 PDF 核对关键段落 |
| 扫描 PDF / 图像 | 文档视觉解析/OCR（需内网批准工具） | 错单位、数字、公式、图中信号名 | 标记 uncertain + 人工抽样 |
| DOCX / Markdown / HTML | 保留章节层级、列表、代码块 | 内嵌图片、表格跨度 | 核对 heading / table count |
| PPTX | 每页标题、文字、备注与图示 | 图形/关系被遗漏 | 原页截图定位 |
| XLSX / CSV | 保留表名、行列、单位、合并格、公式结果区别 | 表头错位、corner 混淆 | 对照源表指定单元格 |
| LEF/Liberty | 使用已有专门 Parser，返回工程 Facts | 属性/表结构/多 corner | 解析器单元测试和原文回指 |
| Git/代码 | 指定 commit、路径、行范围 | 未合并分支误认为上线 | 明确 branch/commit/测试 |
| NL symlink | 实际解析 link 与目标 | 误以为最新 RAW 已被正式使用 | 从正式 NL 入口读取 |

Markdown 是便于复用的一种中间表示，不是必须的唯一格式。复杂表格可保留结构化 JSON/CSV 加源截图；原始文件必须保留，不能只留 LLM 改写的摘要。

## 3. 四层覆盖（分母必须一致）
1. **Source Coverage**：发现源文件数 / 期望源文件数；若无法知道供应商完整集合，`scope_unknown`，不能硬算 100%。
2. **Parse Coverage**：成功解析的章节、页码、表格/图片数量与失败项；`partial` 不等于 `complete`。
3. **Index Coverage**：通过权限过滤后，多少已解析片段进入可搜索索引；删除与权限撤回是否同步。
4. **Validation Coverage**：重要已发布 Claim 中有多少完成了来源和领域验证；不等于页面被创建的百分比。

每个覆盖指标附 `denominator_known`，当交付包是否完整未知时必须显示 Unknown，而不是成功率误导。

## 4. 解析结果最小结构
```json
{"source_id":"SRC-DATA-001","path":"raw/datasheet.pdf","revision":"R3","parse_status":"partial","coverage":{"pages_total":200,"pages_parsed":196,"tables_total":12,"tables_verified":10},"unparsed":["p.87 complex timing table","p.106 figure"],"acl":"internal-ip-team","observed_at":"2026-11-09T10:00:00+08:00"}
```
注意：示例中的文档是虚构资料。

## 5. 来源变更判定
`scan_sources.py` 默认用大小+mtime_ns 检测来源变化；可选 `--sha256` 做更可靠的字节变化检查。digest 仅识别**同一来源文件字节是否变化**；不会计算 Library 的最新/次新，不替代对 LEF/Liberty 的语义比较，也不暗示相同内容等于相同交付版本。
输出 `added / modified / removed / unchanged`，只将受影响 source_id 标为待重新解析，之后通过 claim source refs 追踪影响。

## 6. 源删除/权限撤销
- 删除不是“什么都没发生”：将依赖它的 claims 标记待复核，已发布索引需要同步剔除不可见内容。
- 权限撤销要传播到全文片段、向量条目、缓存、Wiki 派生知识；无权限的用户不应看到衍生摘要。
- 权限声明不是权限控制的替代；实际查询必须做用户身份与 ACL 校验。示例脚本不实现企业 ACL。

## 7. 不完整来源的回答规则
当关键表格未被可靠解析：若问题恰好依赖此表格，结果必须是 CONDITIONAL/UNKNOWN，并告知来源位置/待核验表格，不能以其他章节推断。

## 8. 增量入库事务
扫描 → 对比 source manifest → 解析变化部分 → 生成候选声明 → 验证 → 更新候选索引 → 原子发布。中途失败不破坏已发布 Wiki。用户没有授权时只生成报告或候选资料。
