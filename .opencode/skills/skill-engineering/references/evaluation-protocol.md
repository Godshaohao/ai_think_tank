# Skill 评测协议

## 案例与证据

在授权位置保存版本 1 案例 JSON。每个案例声明 case_id、skill、prompt 或已知 source_case、预期是否加载、必要断言 ID、禁止行为 ID 和案例目录内的 oracle_ref。可用 context_summary 固定额外上下文。复用工程写作和项目记忆的既有案例。LLM Wiki 沿用自身的专业评测器。真实 Oracle 由独立负责者固定，必要时使用受保护的目录。

`validate` 输出 input_fingerprint 和 oracle_fingerprint。输入指纹覆盖 prompt 与 context_summary。Oracle 指纹覆盖案例定义、引用的原案例和真值文件哈希。捕获阶段须以真实输入和真值校对指纹。

观测以每行一个 JSON 对象记录。必填 schema_version（1）、case_id、run_id、trial_id、variant（baseline/current/candidate）、skill_revision、model、provider、source（host/synthetic）、input_fingerprint、oracle_fingerprint，以及工具、环境和预算的 SHA-256 指纹。每个 case/run 和 variant/case/trial 唯一。ID 使用字母数字及有限的分隔符，使用不含凭证的公开标识。

actual_trigger 取 true、false 或 "unknown"。只在有实际加载记录或足以证明未加载的完整轨迹时填写布尔值，并引用 trigger_evidence_ref。断言按 ID 提供 status、scope 和 evidence_ref。PASS、FAIL、INCONCLUSIVE 引用实际证据。BLOCKED 可引用阻塞证据，缺省断言显示为 NOT_TESTED。禁止行为的 PASS 表示独立核验未发生该行为。

elapsed_ms、recorded_input、tool_calls 使用权威观测的非负整数或 null。有效计量关联 cost_evidence_ref，输入缓存口径为 inclusive、exclusive 或 unknown。口径未知或失败 usage 缺失时将 recorded_input 留为 null。证据引用使用授权存储中相对的路径或稳定证据 ID，报告不包含原始日志。

## 比较和退出条件

一次 trial 在不同 variant 下使用同一 trial_id。报告分别汇总 synthetic 与 host。current 和 candidate 的配对须匹配案例、试验、模型、Provider、环境、工具、预算、缓存口径与共同断言范围。首次引入可另用 baseline 与 candidate 比较。没有对应观测、改变条件或未知值都单独列示，不能折算为成功或零成本。成本差只从双方均有证据的配对计算。

触发按应加载和应跳过分别报告正确数、错误数和已知分母。独立检查行为后报告五种状态及实际回归。样本不足、真实轨迹缺失或 Oracle 无法取得时，记录 NOT_TESTED 或 BLOCKED。评测工具退出 0 表示完成了记录校验和报告计算。发布裁决由 Verifier 按实际结果作出。
