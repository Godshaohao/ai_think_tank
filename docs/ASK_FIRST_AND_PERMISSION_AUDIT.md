# AI Think Tank v1.6 — Ask-First、审批话术与宿主工具权限全仓审计表（AU-01 / AU-05）

- 审计基线：`5969af8` → v1.6 Batch C
- 审计覆盖：全部 **14 个 Agent**（`.opencode/agents/*.md`）、全部 **37 个 Skill** 主定义与被加载参考文件（`.opencode/skills/**`）、`AGENTS.md` 及 Runtime/Policy/Goal V2 入口。
- 分类标准（对应 v1.6 §6.4）：
  - **A 类（已改写）**：常规技术/实现问题上的无条件 `ask-first` 或“先问用户再分析”。
  - **B 类（已改写）**：将 `Decision Expert` 写死为“仅建议者、重要架构一律由用户审批”的旧表述；统一修订为“在可信操作者预授权策略（`POLICY_AUTHORIZED`）范围内作正式技术裁决，范围外与保留事项仍走人工批准，绝不伪造 `VERIFIED_HUMAN`”。
  - **C 类（精准保留）**：涉及用户核心业务目标、强制 P0 AC/Oracle、权限扩展、不可逆生产操作、受保护发布、正式 Wiki 发布与可信恢复接管的真实保留审批边界。
  - **D 类（宿主权限层单独审视）**：OpenCode Agent frontmatter `permissions:` 中的 `shell:* ask` / `edit:* ask`（由宿主原生权限门禁与 Runtime 冲突守卫共同控制，**不通过全局 `allow` 替代**）。
  - **E 类（说明/UI 规则/反例保留）**：描述前端组件交互规范（如“破坏性按钮需要确认弹窗”）、历史决策记录或只读观察约束的文字，不属 Agent `ask-first`。

---

## 一、已修改清单（A / B 类，共 8 个核心文件）

| 文件 | 原位置 | 类别 | 原问题 | 处理结果 |
|---|---|---|---|---|
| `AGENTS.md` | L17 | B | 将 Decision Expert 固定表述为“建议者，非最终批准人”且泛化“重大契约变化须用户回执” | 统一为三轴正交策略（`autonomy`/`risk_appetite`/`architecture.priority`）+ 授权内 `POLICY_AUTHORIZED` 正式技术裁决，保留用户保留事项与最终纠正权 |
| `.opencode/agents/chief.md` | L116–117, L146 | B | L2/L3 均偏向“建议后请人工裁决”，与新自治原则冲突 | L2 明确授权内由 Decision Expert 正式裁决无需再问用户；L3 区分隔离可逆试验与用户保留事项；§6.1 对齐 `POLICY_AUTHORIZED` 与保留红线 |
| `.opencode/agents/decision-expert.md` | L23 | B | 写死“是建议者，并非项目最终决策者” | 升级为预授权策略范围内的**正式技术裁决者**（`POLICY_AUTHORIZED`），明确禁止扩大授权、伪造 `VERIFIED_HUMAN` 或派发 Builder |
| `.opencode/skills/decision-analysis/SKILL.md` | L25 | B | 写死“作为建议者，不得自行生效”且泛化重大取舍一律交用户 | 接入硬约束 → ATAM/CBAM 质量场景 → 三轴策略裁决流程；授权内正式生效，仅越权/保留项升级一次 |
| `.opencode/skills/deep-analysis/SKILL.md` | L51 | A | “能问用户已有判断条件就别让多个专家争论十轮” | 改为先查证现有事实、生效决定、Wiki 与最小可逆试验，由专家/Decision Expert 授权内收敛，仅无法推导的关键业务意图升级一次 |
| `.opencode/skills/goal-contract/SKILL.md` | L118 | A/B | 仅豁免“小的实现细节改变无需反复审批”，容易把常规技术与架构演进误推给用户 | 明确已批准 Goal 与预授权策略内的技术选型、拆分与局部架构演进自主推进，仅变更业务结果/Oracle/P0 AC/授权边界须用户确认 |
| `.opencode/skills/system-architecture/SKILL.md` | L28, L121 | A/B | 仅将 `DECISION` 标为“用户确认”，且把架构选型默认升级给用户 | 明确技术/架构候选交 Decision Expert 裁决；`DECISION` 区分 `VERIFIED_HUMAN` 与 `POLICY_AUTHORIZED` |
| `.opencode/skills/web-design-guidelines/SKILL.md` | L51 | A | `If no files specified, ask the user which files to review.` | 改为优先自动检查工作区最近修改或主 UI 文件，仅多应用无法推断时才升级 |

---

## 二、经审查保留清单（C / D / E 类）

| 文件 / 范围 | 类别 | 保留理由 |
|---|---|---|
| `AGENTS.md` L8, `.opencode/agents/product-expert.md` L3/L17/L68, `product-requirements/SKILL.md` L16/L146, `goal-contract/SKILL.md` L112–113 | C | 首次确定外部项目业务目标、写入范围与正式 P0 AC/Oracle 属于用户保留权，不可由模型自批 |
| `.opencode/agents/builder.md` L21/L32, `.opencode/agents/chief.md` L32/L142/L161, `knowledge-architect.md` L28/L89 | C | 禁止无实施授权改外部代码、禁止 Chief 自批接管失败 Builder、禁止自标 Wiki published——均属核心防伪与权限边界 |
| `.opencode/agents/verifier.md`, `scientific-verification/SKILL.md` | C | 禁止放宽已锁定验收 Oracle 与自证通过（配合 `ID-09` Verifier 独立性） |
| 14 Agent frontmatter `permissions:`（v1.6.1 Batch G 更新：Chief 含 22 条只读文件/Git/Coord 检查白名单；Builder 与 Verifier 含 14 条只读文件/Git 白名单；所有写/变更有副作用命令与 `edit:*` 仍保持 `ask`；Decision Expert 与 Challenger 保持 `edit: deny, shell: deny`，Decision Expert 通过受控无 Shell 的 MCP `coord_policy_decision_submit` 提交授权决定） | D | 宿主原生工具门禁层，显著减少常规只读查证与状态查询的重复弹窗，同时不以全局 `shell:* allow` 或 `edit:* allow` 替代写安全边界；受控隔离 worktree 下的无人值守编辑由操作者在 OpenCode 宿主侧按 worktree 作用域单独配置 |
| `ui-ux-pro-max/references/quick-reference.md`, `web-design-guidelines/references/command.md`, `playwright/references/cli.md` | E | 描述 Web/移动端 UI 组件本身的交互准则（例如用户点击删除按钮时的前端确认框），并非要求 AI 询问用户 |

---

## 三、回归防线

`tests/test_v16_batch_c_policy_and_decisions.py::test_au01_prompt_and_permission_audit_lint` 对全部 14 Agent、37 Skill 与 `AGENTS.md` 运行静态防回归断言，禁止重新引入旧版“Decision Expert 仅建议者”或 `If no files specified, ask the user` 等 A/B 类泛化话术，同时核验 `tools/validate_package.py` 的 14/37 边界与权限白名单保持完整。
