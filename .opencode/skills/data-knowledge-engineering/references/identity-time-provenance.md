# 身份、时间、来源：实用数据契约

## 1. 必须先明确的区别

- `logical_key`：回答“同一个对象”的规则，由业务给定，不是路径散列。
- `occurrence_id`：某个输入来源中的一次具体出现；重复盘点同一事件可能有多个 observation，但不应重复计算业务更新。
- `source_locator`：可以复核的原始证据位置；仅有模型解释不足以作为来源。
- `snapshot_id`：这次盘点的批次 ID，允许部分覆盖，不等于正式发布版本。
- `source_time`、`observed_at`、`delivery_order`：分别对应来源时间、观察时间、经证实的交付顺序，绝不能无依据互换。
- `formal_ref`：正式 NL 实际引用，不是 RAW 最新的别名。

## 2. 建议最小 JSON 形状（设计样例，非强制 Schema）

```json
{
  "scope": {"ip": "alpha", "view": "lef"},
  "occurrences": [
    {
      "id": "occ:R1:alpha:lef",
      "delivery": "R1",
      "delivery_order": 1,
      "path": "R1/alpha.lef",
      "source_locator": "manifest:R1:line12",
      "observed_in": ["scan_001"]
    },
    {
      "id": "occ:R4:alpha:lef",
      "delivery": "R4",
      "delivery_order": 4,
      "path": "R4/alpha.lef",
      "source_locator": "manifest:R4:line8",
      "observed_in": ["scan_004"]
    }
  ],
  "formal_reference": {
    "snapshot_id": "formal_scan_010",
    "target": "R1/alpha.lef",
    "source_locator": "symlink-inspect:formal_scan_010"
  }
}
```

这里 `delivery_order` 仅在业务顺序已经确证时填入。如果只有文件名与 mtime，应保留它们为证据字段，**不要自动推导** `delivery_order`。

## 3. 状态计算边界

- 若 `delivery_order` 唯一且权威，且相关 Occurrence 被判有效，可以计算最新和次新。
- 若顺序存在冲突/并列且缺少优先级，则必须返回多个候选或 `UNKNOWN`。
- 当前 NL reference 只是一次快照时，不可外推过去所有时间的引用；也不可证明 RAW 对应文件是否可正常 link。
- 同路径内容可变化：路径本身不是不可变的内容身份。如果后续真正需要检测，按可靠证据区分；不强制所有任务计算 hash。

## 4. Provenance 的最小含义

建议记录 `source evidence -> extraction activity -> derived fact -> displayed claim` 链。W3C PROV-O 用 Entity/Activity/Agent 和 `wasDerivedFrom`、`used`、`wasGeneratedBy` 等关系描述来源链，值得参考，但一个 JSON 数组也可以保存等价信息，不强制 RDF。

来源：https://www.w3.org/TR/prov-o/

## 5. 数据质量检查

1. ID 唯一性：同 scope/出现身份是否重复冲突；
2. 证据可访问性：`source_locator` 能否定位到输入；
3. 权威顺序：若没有可靠顺序，不输出唯一最新；
4. 引用一致性：Formal target 是否可解析，若不能给 `BROKEN/UNKNOWN` 而不是修补来源；
5. 重跑幂等：同一扫描不新增业务出现；
6. 缺失处理：不完整快照不自动标记文件删除。
