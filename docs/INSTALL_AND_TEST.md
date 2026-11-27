# 安装、测试与集成验收指南

> 本包未读取也不会修改用户内网 OpenCode 配置；以下命令需要在用户内网 Linux 终端运行。若公司禁用外部工具/插件，应遵守内网环境要求。

## 1. 首先做本地文件检查（无需模型）

```bash
python3 tools/validate_package.py
python3 tools/test_goal_loop.py
```

预期：结构检查输出 `PASS: 11 agents, 12 skills`，Loop 模拟测试输出 `ALL OFFLINE GOAL LOOP MOCK TESTS PASSED`。两者**不代表模型真实能力、业务脚本正确或权限安全**。

## 2. 不覆盖你的现有模型配置

在内网检查：

```bash
opencode --version
opencode agent list
opencode run --help
```

对比 `docs/RUNTIME_AND_SECURITY.md`。此工程没有提供 `opencode.json`，因此不会替你覆盖原来的内网模型 key/provider。

## 3. 在独立测试项目安装（先不要全局安装）

假设已经解压并在 `AI_Think_Tank_v0.4` 目录：

```bash
TEST_PROJECT=/path/to/sandbox-project
mkdir -p "$TEST_PROJECT/.opencode/agents" "$TEST_PROJECT/.opencode/skills"
cp .opencode/agents/*.md "$TEST_PROJECT/.opencode/agents/"
cp -R .opencode/skills/* "$TEST_PROJECT/.opencode/skills/"
cd "$TEST_PROJECT"
opencode agent list
```

**重要：**如果目标项目已有同名 Agent/Skill，先 `diff`/备份，不应无条件覆盖。第一次只做只读分析，检查实际权限，再开放 Builder。

## 4. 真实专业调用测试

```bash
opencode run --agent chief "请阅读项目 README。先讨论问题，不修改文件。请产品与需求专家判断用户任务，再让系统架构师找出一个明确的变化场景，给出不同的独立判断和证据。"
```

需要在 OpenCode 里观察 Chief 是否实际调用 `task` 子 Agent 和 `skill` 工具，而不是自己模拟不同角色说话。是否可观察这些操作受 OpenCode 版本和 TUI/CLI 实现影响。

## 5. 可执行 Goal Loop 原型（必须先建立外部验收）

- Goal、黄金样例与 `verify` 脚本应在 Builder 可写项目目录**之外**，最好由 OS 权限限制写入。
- 仿照下面的 JSON 配置，把占位符替换为实际路径：

```json
{
  "status": "APPROVED",
  "goal_file": "/external/acceptance/GOAL.md",
  "verify": ["bash", "/external/acceptance/verify.sh"],
  "verify_assets": ["/external/acceptance/verify.sh"],
  "max_rounds": 5,
  "timeout_seconds": 900
}
```

保存为 `contract.json`（放在项目目录之外），然后先干运行：

```bash
python3 tools/goal_loop.py \
  --workspace /path/to/sandbox-project \
  --contract /external/acceptance/contract.json \
  --dry-run
```

确认验收正确且 Builder 权限已隔离后，再去掉 `--dry-run`。Runner 使用已存在的 `opencode run --agent builder`，模型由用户现有配置提供。循环产生的 `.thinktank_runs/` 会放在目标项目，请将其加入 `.gitignore`。默认 5 轮，用户可修改上限。

**安全说明：**脚本 SHA-256 检测不能替代文件系统权限隔离；它也不能判断全部业务需求是否正确，验收脚本必须独立设计。自动生成的日志可能含敏感输出，应留在内网。

## 6. 多窗口与知识扩展

先证明 `Chief → 子 Agent → Builder → Verifier` 在你的版本里真实工作，再单独配置 tmux 多窗口。是否自动在 pane 中显示某个子 Agent 取决于插件与调用方式，不要把 tmux 窗口当成任务数据库。

当两个真实项目出现同类知识复用需求时，再考虑把稳定技能安装到 `~/.config/opencode/`，并由版本控制跟踪其更新。

## 7. 判定部署成功

至少满足：两个子 Agent 能实际被 Chief 调用；两个技能在真实任务被加载；读写权限符合预期；一次失败修复复测闭环有真实日志；当目标/模型不正确时能切回讨论并要求用户确认。当前安装包尚未完成这些内网验收。
