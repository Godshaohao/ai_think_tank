# 07 — 检索工程：Wiki + RAG + Facts 的工具选择与可靠回答

## 1. 先分类问题，再选择数据源
| 类型 | 例题 | 主渠道 | 校验 |
|---|---|---|---|
| 确定事实 | 最新 LEF 路径 | 现有 ai_lib JSON/API | 文件定位算法与更新时间 |
| 技术术语 | LEF 的 OBS 是什么 | Concept / 规范原文 | 版本与定义 |
| 设计原因 | 为什么 RAW-first | Decision + 历史变更 | 审核记录与反例 |
| 规格参数 | SRAM stand-by 约束 | 文档原文（带章节/页码） | 版本/模式/corner |
| 跨对象综合 | 哪些 IP 最新有变更且 Formal 未更新 | 结构化查询，再补文档 | 多跳关联的每一步可追溯 |
| 未知历史 | 去年某天 Formal link | 事件/快照 | 无快照时 UNKNOWN |

## 2. 检索策略（先便宜后昂贵）
1. 精确 ID、路径、IP、Macro、Corner、别名、权限过滤。
2. FTS/BM25 关键词（适合技术符号），Wiki index 和源索引。
3. 若仍缺信息，再做 Embedding 语义检索，可能跨语言/同义词匹配。
4. 对高风险数值、重要决定，回到原文局部上下文、表格整体、代码/输出确认。
5. 多来源有矛盾时调用 Evidence Resolution，不应让答案生成阶段悄悄抹掉矛盾。

本包 `query_wiki.py` 是**离线演示级关键词检索**，不含语义模型、不含企业权限集成、不能替代实际 RAG，也不宣称可用于生产敏感资料。

## 3. 分块（Chunking）要求
- 按标题/段落优先，表格尽量整体保留、附页码/表号/单位；代码按函数和逻辑段。
- Chunk 要携带 parent：`source_id, ip, doc_type, revision, section, page, corner, acl, parse_status`。
- 截断后的子段未包含适用条件，应扩展父章节再回答。禁止只看一句 “Max Freq: 800MHz” 给定论。

## 4. 检索失败诊断（不要只增大 Top-K）
| 症状 | 可能根因 | 对应实验 |
|---|---|---|
| 找到别的 IP | 精确 ID 未过滤 | 强制 IP filter，对照 precision@k |
| 找不到缩写 | 别名未建立 | 增加 alias，比较召回 |
| 命中旧 datasheet | 版本状态没过滤 | 对照历史/current、权威源 |
| 找到部分表格 | 分块导致上下文丢失 | 合并父章节或表格结构检索 |
| 提问中文、文档英文 | 词汇不匹配 | 语义 embedding、术语映射 |
| 找到的是 Wiki 的旧结论 | 来源变更未传播 | 检查 index snapshot、依赖 |
| 找不到信息 | 解析失败/无权限/索引落后 | 查看 coverage、ACL、source manifest |
| 用户问“全部 IP” | 局部 Top-K 不代表全集 | 结构化聚合，不靠片段抽样 |

## 5. 搜索结果在回答前的约束
每一项证据先过滤 scope、ACL、源时效，再交给 LLM。候选文档即使高度相关，若不属于同一 IP、PVT、版本，不能当作技术答案。若仅有旧资料，回答应明确“基于旧版资料”而非当前规格。

## 6. 答案四态协议
- `CONFIRMED`：一手证据覆盖用户需求并通过必要验证，标版本/条件。
- `CONDITIONAL`：只在指定模式/版本/条件成立，展示限制。
- `CONFLICTED`：同一范围存在未决矛盾，分别列证据和负责确认者。
- `UNKNOWN`：证据缺失、解析/覆盖未知、权限不可用、检索未证明全覆盖；不要虚构。

输出样例：
```json
{"status":"CONFLICTED","answer":"同一版本同一Corner 的两份已批准资料不一致，暂不能给唯一值","scope":{"ip":"SRAM_A","mode":"standby","corner":"TT"},"evidence":[{"source_id":"SRC-11","locator":"p.12"},{"source_id":"SRC-12","locator":"p.6"}],"missing":[],"next":"提交 IP owner 判定"}
```

## 7. 证据回溯与引文
引文应指向 source_id+revision+locator；若只是 `Wiki page`，必须追到一手来源；若引用不可访问，只说明“现有 Wiki 有此记载，尚未独立确认”，不可泄露无权限片段。

## 8. 查询评测
同一评测集分别测：文档检索召回（必要一手证据是否在 Top-K）、范围匹配（正确 IP/Corner/版本）、事实支持率、冲突识别、拒答/未知正确、引用精确、延迟/成本。评测集中的真值和预期必须由领域/Verifier 建立，不能让同一个生成模型自动把自己的输出打高分。
