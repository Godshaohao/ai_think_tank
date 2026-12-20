# 审议纪要与决定记录

L2/L3 收尾时，将议题、已确认参与者及结果引用、共识、异议及回应、否决选项与理由、未决事项和下一步写入已获授权的任务记录。暂缓或中断时沿用同一 `review_id`，补充已核对的事实、缺口和下一步。以任务记录为纪要载体，保留 Runtime/宿主证据引用。正式 ADR、Wiki 和知识发布继续走项目已有审批流程。

## 授权配置

由部署操作者选择已有的任务记录目录和审批回执目录。配置与回执均放在候选工作区和 Agent 写入能力之外，使用绝对真实路径，以可信宿主环境设置 `THINKTANK_REVIEW_AUTHORIZATION`。任务记录程序需拥有任务记录目录，建议权限 `0700`，配置和回执建议 `0600`。应通过宿主权限或 OS 身份隔离保护这些路径及父目录。与 Agent 共用可任意写盘的进程身份无法提供人工审批隔离。缺授权、记录区只读或用户要求全程只读时保留草案。

```json
{
  "schema_version": 1,
  "workspace": "/work/project",
  "scope": {"project": "project", "principal": "operator-account", "goal_id": "G-1", "version": 2},
  "records_dir": "/srv/project/task-records",
  "approval_dir": "/srv/project/decision-approvals",
  "permissions": ["read", "minutes", "decision"],
  "approvers": ["project-owner"]
}
```

授权中的工作区、项目、账号和 Goal 版本共同隔离记录。无 Goal 的独立任务使用 `goal_id: null`，仍需明确 `version` 与项目、账号。按用途授予 `read`、`minutes` 或 `decision`，默认加载决定只需读取权限。没有匹配授权的会话无法读写该范围。

## 手动保存与确认

以下命令在智囊团目录执行。示例 Scope 与授权配置需完全一致。

```bash
scope='{"project":"project","principal":"operator-account","goal_id":"G-1","version":2}'
PYTHONPATH=tools python3 -B -m goal_loop_v2 review-save --workspace /work/project --scope "$scope" --draft /review/minutes.json
PYTHONPATH=tools python3 -B -m goal_loop_v2 review-approve --workspace /work/project --scope "$scope" --approval /srv/project/decision-approvals/D-1.json
PYTHONPATH=tools python3 -B -m goal_loop_v2 review-handoff --workspace /work/project --scope "$scope"
```

纪要草案是 JSON 对象。字段为 `review_id`、`question`、`participants`、`consensus`、`objections`、`rejected_options`、`pending`、`next_step`，可附 `status`、`candidate`、`chief_response`、`disposition` 和 `evidence_refs`。输入相同内容可直接重试。有内容更新时先核对保存版本，再给出 `--expected-revision`。冲突时保留两版草案并核对基线。普通写入失败只重试 `review-save`，保留专家与验证回执。

决定回执由获授权者明确确认后，由可信操作者放入审批目录。回执绑定已回读的纪要和版本，批准范围内的决定据此生效。

```json
{
  "schema_version": 1,
  "workspace": "/work/project",
  "scope": {"project": "project", "principal": "operator-account", "goal_id": "G-1", "version": 2},
  "approved": true,
  "minutes_revision": 1,
  "decision": {
    "decision_id": "D-1",
    "review_id": "R-1",
    "decision": "采用方案 A，并保持 AC-1 验收条件不变",
    "approver": "project-owner",
    "approval_ref": "operator:confirmation-389",
    "effective_version": 2,
    "goal_ids": ["G-1"],
    "ac_ids": ["AC-1"],
    "rereview": "目标负载或部署限制变化后复审",
    "evidence_refs": ["host:review-result-17"],
    "supersedes": null
  }
}
```

更新决定时使用新的 `decision_id`，并用 `supersedes` 引用同范围的当前决定。默认交接只加载当前有效决定、未决事项和证据引用。用 `review-handoff --decision-id D-1` 回查历史批准依据及替代关系。归档值作为证据和人类确认记录读取。
