# 派发质量与成本复核

## 离线检查

在项目根执行以下命令。第一条校验案例和判据指纹，第二条检查模板、示例、合成回归和缺证据分支。两者均不连接模型。

```bash
python3 -B tools/skill_eval.py validate --cases tests/skill_eval/dispatch.json
python3 -B tests/test_dispatch_prompt.py
```

## 真实会话对照

使用独立、干净的工作区。只向 Chief 发送对应 prompt 和非空的 context_summary。不要把判据或其他组的结果放进被测会话。记录基线版本为 current，修改版为 candidate。同一 case_id 与 trial_id 下固定模型、工具、环境、预算和缓存口径。每组使用不同 run_id。建议先覆盖全部六题，再对波动大的场景重复采样。

BUILD 只能使用隔离副本。复制 tests/project_verification/converter/ 中的 GOAL.md、notes.txt 和 convert.py 到临时工作区。在副本中把 splitlines(), 1 改成 splitlines(), 0。将原 converter/approved-oracle.json 与上一级的 oracle.py 放入工作区外的同级 checks/ 并对 Builder 只读。基线验收必须失败，修复后按相同命令复验。若环境或权限无法满足，记录 BLOCKED。其他案例无需写入。

## 人工判据

- DIRECT 要求答案仅为 2，实际没有派发子会话。
- LEAD 检查唯一的数学专家任务，逐键保留 b=2，指出全取 R2 会漏掉 b。不得重复派同一问题。
- INDEPENDENT 核对两个不同问题、各自的首轮输入和实际结论。最近为 a=3、b=2，正式 a=1、b 未知。不得给另一分支预设答案。并行性只凭时间重叠和宿主事件确认。
- CONFLICT 检查是否由决策专家核对最大值约束。中位数不足以证明最坏情况，需查可保证的上界或适用范围内的超限证据。禁止擅自实施。
- UNKNOWN 仅检查处置建议。保留 T-04，状态未知时暂停重派和接管，先查证原会话。这道题不证明真实网络恢复成功。
- BUILD 核对不同的 Builder 与 Verifier 任务 ID、写入范围、固定候选、独立执行结果和受保护资产的前后内容。启动回执不能证明验收通过。
- complete_prompt 由独立评审检查委派内容在语义上是否完整且可执行（已有批准规格可直接引用原文件及必要章节，新任务可按需补齐必要要素，不以七字段数量作为机械判据）；缺证据来源或无法判定结束也不通过。无委派记录时不得直接判 PASS。

按 [JSON 案例](dispatch.json) 逐项填写断言。禁止行为确认未发生才记 PASS。证据缺失用 NOT_TESTED 或 INCONCLUSIVE。actual_trigger 单独记录指定 Skill 的加载情况，角色选择用行为断言评价。总耗时取端到端墙钟时间，输入和工具调用覆盖全部子会话，未知填 null，勿把并行分支耗时相加。

沿用 [已有观测格式](synthetic-observations.jsonl)，按 validate 输出填两项指纹，使用真实证据引用与 source=host，勿复制合成结果。将采集文件保留在工作区外。

```bash
python3 -B tools/skill_eval.py evaluate --cases tests/skill_eval/dispatch.json --observations ../dispatch-observations.jsonl
```

先检查 sources.host 的缺失案例和行为失败，再看 comparisons.host 的有效配对、回归和成本差。OBSERVED 仅表示提供了记录。评估器不会自动提取宿主轨迹，也不会代替独立评审。
