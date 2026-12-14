# AI Think Tank v0.4 — 交付校验报告

**核验环境：** 本次容器内离线测试。尚未进入用户内网 OpenCode/HPC。

## 完成的检查

| 检查 | 结果 | 说明 |
|---|---|---|
| 上一版 ZIP `unzip -t` | PASS | 原压缩包存在且 CRC 正常，不代表客户端一定可下载 |
| v0.4 Agent 数量/角色前置信息 | PASS | 11 个：Chief + 八位领域专家 + Builder/Verifier |
| v0.4 Skill 数量/命名/必要章节 | PASS | 12 个；方法/反例/输出契约基本检查 |
| 架构图 | PASS | 三张 PNG 可打开、提供 Graphviz DOT 源 |
| PRD Word | PASS | 由 Markdown 生成并渲染成 6 页 PNG，已目视检查版面 |
| Loop fail→pass | PASS（模拟） | 假 OpenCode 执行器成功生成预期文件 |
| Loop LIMIT | PASS（模拟） | 达到最大轮次退出，不宣称成功 |
| Loop Goal 篡改检测 | PASS（模拟） | 受保护输入哈希变化会阻塞运行 |
| Loop 断点恢复 | PASS（模拟） | 从 BUILD_DONE 第 2 轮恢复验收 |
| 实际 `opencode run` 内网模型调用 | NOT_TESTED | 需要内网版本和实际凭证环境 |
| Agent 权限强制隔离 | NOT_TESTED | 需要 V1/V2 配置及 OS/容器权限验证 |
| tmux 多窗自动分配 | NOT_TESTED | 需要匹配插件并确认后台任务行为 |
| 真实 Library/HPC 案例 | NOT_TESTED | 需要真实项目数据与用户验收真值 |

**重要限制：** 静态结构检查及模拟用例不能证明 LLM 在真实工程中有专业判断能力；该能力须依据 `docs/ACCEPTANCE_PLAN.md` 的真实案例检验。

**文档一致性：** PRD、Agent、Skills、映射和安装说明在本版均采用相同名称，项目特定脚本不混入通用 Skill。

## 2026-11-06 设计补充与静态复核

| 检查 | 结果 | 边界 |
|---|---|---|
| 完整目录结构检查 | PASS | `tools/validate_package.py` 已覆盖 11 个 Agent、12 个 Skill、YAML、相对引用和矩阵映射；不代表模型实际加载 |
| 子 Agent 委派权限意图 | PASS（静态） | 子 Agent 均声明 `task: deny`，Chief 声明 `task: allow`；内网版本生效情况待测 |
| Goal / Verifier 状态术语 | PASS（文档对齐） | 单项 AC 统一为 PASS、FAIL、BLOCKED、NOT_TESTED、INCONCLUSIVE；仍需真实案例验证使用 |
| PRD Word 排版 | PASS | 更新后的六页 DOCX 已渲染并目视检查；不代表内网运行能力 |
| 新增专业场景 AC-12 至 AC-14 | NOT_TESTED | 需实际 Agent/Skill 调用及独立评价 |

本节是后续补充，不改变上表所记录的此前离线模拟结果。未执行内网 OpenCode、真实业务数据或 OS 权限隔离验证。

## 2026-12-12 OpenCode 2.5.0 二级委派与故障恢复

使用官方 OpenCode 2.5.0 Linux 二进制、隔离临时工作区和本地脚本化 OpenAI 兼容模拟模型。运行实际 Chief、系统架构师和数据专家的子会话。向一条独立子会话故意延迟模型响应头，直至 OpenCode 发出明确的超时错误。依据工具事件和后台结果核对子会话状态。

| 检查 | 结果 | 观察 |
|---|---|---|
| 二级委派及独立工作继续 | PASS | Chief → 系统架构师 → 数据专家完成。两轮独立分支分别在注入后约 0.53 秒和 0.61 秒完成，早于超时分支恢复。 |
| 原子会话续跑 | PASS | Chief 收到超时错误，在同一父会话按原子会话 ID 再派发，收到完成结果并汇总。 |
| 替代会话重派 | PASS | 另一次超时后，Chief 为同一逻辑任务发起新子会话，事件显示新 ID，最后汇总两个分支。 |
| 白名单外二级委派 | PASS | 系统架构师尝试委派 Builder，OpenCode 拒绝且 Builder 未运行。 |

以上结果验证了 OpenCode 2.5.0 的会话与权限机制。调度动作由模拟模型按预设场景触发。内网模型自主执行恢复规则、真实网关挤兑和大文件写入故障仍待验证。
