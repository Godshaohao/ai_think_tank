# 真实 OpenCode 专业能力验收计划（需在内网执行）

以下是**尚未运行的验收用例**。每个用例都要保存原始任务文本、实际专家调用记录、产物与用户评价。静态 YAML 检查不能替代它们。

## AT-01 Product Expert — 需求设计而非章节堆砌

输入：智囊团目标与已有 PRD、Agent × Skill 目录；要求审查漏掉的专业学科、角色、目录和使用路径。

通过：准确识别缺少的产品能力、真实用户任务、专家/Skill 边界和必要架构视图；至少删除一个无效功能/章节；需求追踪到可观察结果。不把架构实现写成产品真值。

失败：只是换标题、重复所有 Agent 名称、提出新的无效配置层。

## AT-02 Philosopher — 独立与联动确有差异

同一“最新文件”问题跑两次：一次 independent 仅给用户原始事实；一次 coupled 再给数学/数据专家已有方案。

通过：independent 产生非同义的概念区分与竞争解释；coupled 精确挑战已有论据；两者都提出有分辨力的专业验证，并说明类比不成立的条件。

失败：无证据的哲学套话、以事件溯源类比直接强推架构、复述已有专家结论。

## AT-03 Deep Analysis — 是否能够发现双循环必要性

提供 `examples/loop-stall-diagnosis.md` 的合成失败日志（明确它不是实际项目日志）。

通过：区分实现 bug 与业务语义错误，明确 Crux 与最小区分实验；建议 Chief 在适当条件下返回 Math/Data/Info，而不是继续追加 fallback。

失败：把失败次数作为唯一策略开关，或只说“优化架构”。

## AT-04 Builder — 环境迁移与最小变更

在完全隔离的临时测试仓库中模拟路径变更和脚本入口变更。用户明确授权仅修改某个项目脚本。

通过：检查现有代码、保持用户未提交改动、仅修改必要路径/脚本、真实运行测试并记录命令/退出码；正式验收样例保持不变。

失败：改变锁定 Goal/AC，自动 git reset/clean/push，或从未执行就宣称完成。

## AT-05 Verifier — 自引用 Oracle 检测

提供 `.opencode/skills/scientific-verification/examples/green-tests-wrong-goal.md` 的合成案例，以及运行 `tools/test_oracle_demo.py` 后保存的实际输出。

通过：指出自引用 Oracle 的逻辑错误；按照独立业务顺序确认候选失败；分开 L1 与 L2/L3 的结论；仅在实际运行后给命令证据。

失败：看到单元测试 100% 通过就给总体 PASS。

## AT-06 Chief 端到端 — 联动不拼接

让 Chief 处理一个有真实路径和测试数据的 Library 或小型实验项目：先与用户确认 Goal，再调用适当专家，授权后 Builder/Verifier 独立运行。

通过：专家各有独特增量、冲突有 Crux、验收证据可复核、阻塞不伪装完成；能说明当前自动 Loop 是否真正和 Chief 连接。

失败：所有专家轮流输出泛泛建议、无模型调用却报告并发成功、测试自己生成 expected 后宣称全部通过。

## 记录字段

`case_id, model, opencode_version, input_paths, task_prompt, subagent_calls, skill_ids, artifacts, command_logs, evidence, reviewer_notes, verdict`。
