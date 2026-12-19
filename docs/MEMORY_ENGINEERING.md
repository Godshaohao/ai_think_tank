# 项目记忆集成 v1.0
项目记忆是路由层，不是第二套 Wiki。沿用已有任务目录与 Decision 页面；仅在需要时建立 `.thinktank/memory/events/` 和 `inbox.jsonl`。MEMORY.md 可选，作为导航，不保存第二份规则。事件是历史事实，声明是当前知识，任务是工作进度。三者通过稳定 ID 与证据引用关联。

## 事件示例（虚构）
```json
{"event_id":"E-001","task_id":"T-001","occurred_at":"2026-12-18T10:00:00+08:00","summary":"集中索引方案完成候选实现","scope":"demo/index","evidence":["commit:example"],"outcome":"implemented","decision_id":"D-001"}
```
实际提交必须使用真实可定位证据。候选记录不得被正式检索当成规则。并发写入需要宿主锁；本包不实现锁、自动 Hook 或发布器。

## 集成与验证
运行根目录 `python3 -B tools/run_all_tests.py`（包含结构校验、Goal Loop V2 测试、Runtime 测试与 `SHA256SUMS.txt` 校验）。检查安装脚本和 project_bundle 是否使用固定清单；如有则同步更新。按 tests/memory-cases.json 在真实 OpenCode 环境执行语义回归，记录实际输出和证据。静态检查不得冒充行为测试。
