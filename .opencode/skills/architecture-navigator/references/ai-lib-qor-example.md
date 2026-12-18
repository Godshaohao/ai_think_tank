# ai_lib_qor 示例模型

历史示例中的拟定源码结构：`src/ai_lib_qor/{cli.py,config.py,sources/,parsers/,versions/,checks/,storage/,reporting/}`。仅作为 C3 的 **8 个规划组件**；C2 运行单元仍是 Python CLI / Runner。根目录 `config/ schemas/ tests/ docs/ work/` 分别按功能理解，不假设已实际存在。

推荐运行数据目录：

```text
work/  # 可配置
  vendors/<vendor_id>/libraries/<source_library_id>/
    deliveries/<delivery_id>/delivery.json
    deliveries/<delivery_id>/checks/run_*.json          # 可选
    ips/<business_ip_id>/effective/index.json
    ips/<business_ip_id>/effective/versions/rev_*.json
    ips/<business_ip_id>/effective/acceptance.jsonl     # 可选
    ips/<business_ip_id>/checks/<rev_id>/run_*.json
    effective/                                           # 无 BusinessIP 时
  formal_nl/<formal_nl_id>/snapshots/<snapshot_id>.json
  file_facts/<facts_id>.json                             # 或复用已有 Parser
```

七类数据契约：`DeliveryRecord`、`FormalSnapshot`、`EffectiveVersion`、`CheckRun`、`FileFacts`、`EffectiveIndex`、可选 `AcceptanceEvent`。业务约束：

- RAW 一次交付和有效版本不是同一版本；Formal NL 标签与不可变 Snapshot 不是同一身份。
- `EffectiveVersion.members` 是完整文件成员，`changes` 是相对父 Rev 的采用变化，不能等同于 Macro 内容变化。
- `latest_calculated_revision`、`current_accepted_revision`、Formal NL 实际链接必须保持独立。
- `FULL / INCREMENTAL / PATCH / UNKNOWN` 不得在未知覆盖范围时隐式删除文件；无法确认 `file_key` 的 RAW 文件保留但不自动选用。
- 检查 Run 不得自动把 Rev 标记为采纳；规则改变只新增检查 Run，不得回写旧 Rev。
- `CheckRun` 既能对 RAW Delivery 做检查，也能对 Effective Revision 做检查；文件差异和质量结论分别记录。
- 跨 SourceLibrary 的 IP 只维护一个权威有效版本位置；Formal NL 快照公共保存，不拷贝到各业务 IP。
