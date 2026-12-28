# 安装、测试与集成验收指南

> 本包未读取也不会修改用户内网 OpenCode 配置；以下命令需要在用户内网 Linux 终端运行。若公司禁用外部工具/插件，应遵守内网环境要求。

## 1. 首先做本地文件检查（无需模型）

```bash
python3 -B tools/run_all_tests.py
```

基础套件需要 Python 3.11+、Node 22，覆盖包结构、Goal V2、Runtime、Skill 评测回归、Wiki 脚本与 SHA 清单。可用 `--json` 查看逐套件退出码以及可选检查状态。

- Linux 构建管理器回归使用临时 Git 仓库、进程替身和本地文件锁，需要 Git、可执行的本机临时目录及 /proc（已取消强制内存准入，支持 v2 回执校验与可选 `--inputs-manifest`）。真实 Rust 并发实验另用 `--cargo-evidence /local/new-run`，见[工作站操作与回退](BUILD_MANAGER.md)、[2/4 路样例证据](evidence/cargo_r1.json)及[增量验收矩阵](evidence/delta_acceptance.json)。未提供该参数时不运行 Cargo。
- 已预装 Graphviz `dot` 时，用 `python3 -B tools/run_all_tests.py --with-graphviz` 额外检查架构模型与 HTML 生成。未选用时结果显示 `NOT_TESTED`。
- 架构浏览器检查另需 Playwright Python 与 Chromium，由操作者在批准的本地环境运行。基础 CI 不安装浏览器或 Graphviz。
- 真实模型、OpenCode 2.5.0 宿主和 OS 权限隔离须在目标环境单独验证。

项目含 14 个 Agent、37 个 Skill。Skill 评测先校验合成案例，再对已采集的观测记录评分。记录路径须由操作者授权。

```bash
python3 -B tools/skill_eval.py validate --cases tests/skill_eval/cases.json
python3 -B tools/skill_eval.py evaluate --cases tests/skill_eval/cases.json --observations tests/skill_eval/synthetic-observations.jsonl
```

项目专属验证沿用本页 Goal V2 `verify`。安全审查方法见 [Security Review](../.opencode/skills/security-review/SKILL.md)，部署权限和真实宿主在授权环境单独核对。

## 2. 不覆盖你的现有模型配置

在内网检查：

```bash
opencode --version
opencode run --help
```

包内 `.opencode/opencode.json` 只配置二级委派深度。已有项目应合并这个字段，并沿用项目的模型、Provider 和权限配置。具体可委派角色见 [运行与权限说明](RUNTIME_AND_SECURITY.md)。

## 3. 在独立测试项目安装（先不要全局安装）

假设已经解压并在 `AI_Think_Tank_v0.4` 目录：

```bash
TEST_PROJECT=/path/to/sandbox-project
mkdir -p "$TEST_PROJECT/.opencode/agents" "$TEST_PROJECT/.opencode/skills"
cp .opencode/agents/*.md "$TEST_PROJECT/.opencode/agents/"
cp -R .opencode/skills/* "$TEST_PROJECT/.opencode/skills/"
cd "$TEST_PROJECT"
opencode
```

在新会话的 Agent 选择器切换到 Chief。

**重要：**如果目标项目已有同名 Agent/Skill，先 `diff`/备份，不应无条件覆盖。第一次只做只读分析，检查实际权限，再开放 Builder。

上面的安装命令只复制 Agent 和 Skill。将包内 `.opencode/opencode.json` 的 `experimental.subagent_depth` 合并到目标 OpenCode 配置后，二级委派才生效。如需使用大文件操作规则，也将 [AGENTS.md](../AGENTS.md) 的对应小节合并到目标项目。

## 4. 真实专业调用测试

在 OpenCode 2.5.0 的交互式 Chief 会话发起只读任务。观察 Chief 的 `subagent` 与 `skill` 调用，以及后台子会话最终返回的证据。

并行试跑时，在临时项目给 Chief 两个可同时启动的只读任务。例如请 `system-architect` 审查模块依赖，请 `information-designer` 独立检查同版页面规格的任务路径。观察两条真实子会话的 ID、运行时间是否重叠、结论是否都进入主控汇总。记录版本和执行耗时，按现场工具能力判定并行或串行。

恢复试跑时，可在临时项目手动停止其中一个子会话，检查 Chief 是否保留另一项结果、核对最后检查点、恢复原会话或启动替代会话。写入试跑使用临时文档，确认旧写入已停止再续写，并检查重复和遗漏。模型排队或限流时，核对 Chief 是否暂停新派发，容量恢复后是否缩小批次。若启用了二级委派，检查主导专家能否汇总其直接子会话的结果。

试跑记录应包含：失败任务的旧 ID、同会话恢复或新 ID、独立任务完成的证据、Chief 的最后汇总。若工具超时后子 Agent 仍能回报，要求它明确说明已落盘位置及剩余工作。若运行时迟迟没有失败事件，按运行环境支持的方式检查或停止该子会话，确认状态后再复派。

### 长文档超时排查

记下 `opencode --version`、超时时刻、最后一条工具事件和报错原文。对照输出文件的最后一个完整小节，判断是否已经写入。报错摘录可省去内网地址、密钥和正文。

可用一份临时长文档试跑。给 Builder 目标路径、小节标题、来源行段和验收点，检查它是否按需取材并逐段落盘。第一节核对后结束原写入子会话，在现有任务记录保存证据和下一步，并登记新 Builder 会话。新会话只凭同一 Goal、任务记录和相关文件片段续写。通过条件是已完成章节保持原样，后续章节遵守原有术语和验收要求且无遗漏或重复，并能定位新的检查点。

| 现象 | 优先检查 |
|---|---|
| 模型响应或工具参数尚未生成完，写入工具未开始 | 减少单次生成内容和读入的材料。若仍出现请求超时，对照本地版本与内网网关日志检查模型请求或流式响应限制。 |
| 编辑或 Shell 工具已开始，随后失败或无响应 | 先核对文件和差异，再将失败段拆小。若同一目录的小读写也卡住，检查文件系统挂载、权限和实际 Shell。 |
| 工具完成，但结果显示截断 | 按需读取日志文件或变更行段，确认目标内容是否完整。 |

公开 OpenCode 的 [工具](https://opencode.ai/docs/tools/) 和 [模型提供方](https://opencode.ai/docs/providers/) 分别配置相应超时。内网版本及网关的字段和上限以实测为准。长文档的默认工作流见 [工程交付 Skill](../.opencode/skills/engineering-delivery/SKILL.md)。

## 5. 唯一 Goal V2 入口与外部验收

- Goal Loop V1（旧 `tools/goal_loop.py` 与 `--legacy-v1-loop`）已退役，统一使用 `python3 -m goal_loop_v2`（`verify` / `run` / `status` / `resume`）。
- Goal、黄金样例与验收脚本应在 Builder 可写项目目录**之外**，最好由 OS 权限限制写入。
- 仿照 [GOAL_LOOP_V2_CONTRACT.example.json](../templates/GOAL_LOOP_V2_CONTRACT.example.json) 编写 `contract.json`（放在项目目录之外），先执行不依赖模型和 Adapter 的单次独立外部验收：

```bash
PYTHONPATH=tools python3 -B -m goal_loop_v2 verify \
  --workspace /path/to/sandbox-project \
  --contract /external/acceptance/contract.json --json
```

退出码 `0` 表示外部检查通过（`PASS`），`1` 表示必需 AC 失败（`FAIL`），`2` 表示阻塞或待人工审核（`BLOCKED` / `USER_REVIEW`）。结果与验收日志保存在 `.thinktank/goal-runtime/`。可通过 `status` 随时只读查看进展；完成内网 OpenCode 2.5.0 宿主契约验证后，再通过 `run` / `resume` 配合受信任 Adapter（`tools/goal_loop_v2/opencode_adapter.py`）执行多轮 V2 循环，详情见 [GOAL_LOOP_V2.md](GOAL_LOOP_V2.md)。

**安全说明：**脚本 SHA-256 检测不能替代文件系统权限隔离；它也不能判断全部业务需求是否正确，验收脚本必须独立设计。自动生成的日志可能含敏感输出，应留在内网。

## 6. 多窗口与知识扩展

先证明 `Chief → 子 Agent → Builder → Verifier` 在你的版本里真实工作，再单独配置 tmux 多窗口。是否自动在 pane 中显示某个子 Agent 取决于插件与调用方式，不要把 tmux 窗口当成任务数据库。

知识专家扩展包含 `llm-wiki-engineering`、`knowledge-capture`、`knowledge-review`、`knowledge-evaluation`。审查脚本位于 `.opencode/skills/knowledge-review/scripts/review.py`，只做结构/引用/基线检查和审查单渲染，不批准语义或发布。安装后仍需在实际 OpenCode 版本验证发现、路由和权限。

UI 扩展随项目级 Skill 一起复制。`ui-ux-pro-max` 查询使用本地 Python 数据集，`web-design-guidelines` 使用附带快照。`playwright` 包含操作规程与包装脚本，实际验证需要内网预装 `playwright-cli` 和浏览器。

Firefox 自动验收需配套安装已批准的 Node.js（当前 CLI 要求 20 或以上）、`@playwright/cli` 和匹配版本的 Playwright Firefox。CLI 安装后执行 `playwright-cli install-browser firefox --dry-run` 核对所需版本及位置。使用内网浏览器镜像时可设置 `PLAYWRIGHT_FIREFOX_DOWNLOAD_HOST`，再执行 `playwright-cli install-browser firefox`。系统库由管理员按目标发行版配置。普通 Firefox 仍可用于手工验收。参见 [Playwright CLI](https://github.com/microsoft/playwright-cli) 与 [浏览器配置](https://playwright.dev/docs/browsers)。

当两个真实项目出现同类知识复用需求时，再考虑把稳定技能安装到 `~/.config/opencode/`，并由版本控制跟踪其更新。

### 架构导航与 Graphviz

`architecture-navigator` 随项目级 Skills 安装。结构校验使用 Python 3.9+。重建 SVG 和离线 HTML 时，将获准的 Graphviz `dot` 加到启动 OpenCode 的 `PATH`，用 `dot -V` 确认版本。可使用单独交付的 Linux x86_64 Graphviz 离线包。已生成的 HTML 在浏览器端直接打开。

```bash
python3 .opencode/skills/architecture-navigator/scripts/architecture.py validate --model /path/to/architecture_model.json
python3 .opencode/skills/architecture-navigator/scripts/architecture.py build --model /path/to/architecture_model.json --output /path/to/architecture.html
```

### Python 源码索引

对授权项目执行只读扫描，将索引放到授权的项目外目录。查询时会重新核对源码指纹；源码变化须重建至新的输出文件。

```bash
python3 -B tools/codebase_index.py build --root /authorized/project --output /authorized/output/code_index.json
python3 -B tools/codebase_index.py query --index /authorized/output/code_index.json --symbol verify_once
```

使用本地可信索引。Python AST 能定位定义和显式引用，JS、Tcl、Rust 等记录为未解析类型。核对状态与源码行段后，按原 Architecture Navigator 的模型和验收契约引用。

## 7. 判定部署成功

至少满足：两个子 Agent 能实际被 Chief 调用；两个技能在真实任务被加载；读写权限符合预期；一次失败修复复测闭环有真实日志；当目标/模型不正确时能切回讨论并要求用户确认。当前安装包尚未完成这些内网验收。


## Chief 审议试点安装

沿用根目录的单一 Runtime V2 入口。角色和 Skill 从 `.opencode` 权威源一同分发，先运行 SHA-256 清单和包检查。包含新的只读 Challenger，完整清单为 14 个 Agent、37 个 Skill。保留默认 `review_mode: observe`。通过 [审议验收矩阵](ACCEPTANCE_PLAN.md#chief-审议试点) 及 [受信宿主接口](GOAL_LOOP_V2.md#五独立审议关口) 在授权隔离环境核实实际参与、权限、回执、记录和恢复后，再审批强制模式。归档的历史分发文件用于复现对应版本。
