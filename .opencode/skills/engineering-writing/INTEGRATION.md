# 安装与 ai_think_tank 集成

将整个 engineering-writing 目录复制到仓库 `.opencode/skills/engineering-writing/`。从仓库根目录启动 OpenCode，并检查 Skill 是否可发现。不要覆盖已有同名目录而不检查差异。

建议在 AGENTS.md 增加：编写或审查技术文档、报告、管理汇报、HTML/UI 文案时，按需加载 engineering-writing；普通任务由当前 Agent 直接使用，不强制委派；最终成果不附无必要的过程报告。

在 communication-expert.md 增加：具体写作和文案修改使用 engineering-writing；保留 information-communication 的受众和论证职责。将 information-communication 的固定交付表调整为按需内部材料，默认直接提供成果。information-designer、Builder、Verifier 可按需加载新 Skill，不改变现有权限。

更新 docs/SKILL_MATRIX.md、EXPERT_CATALOG.md、PRD_v0.4.md 和 README.md 的能力说明及数量（若基线仍为 23，则为 24）。检查 project_bundle 和 tools/validate_package.py 是否有固定清单，按仓库实际规则更新 SHA256SUMS.txt 与 VALIDATION_REPORT.md。运行 `python3 tools/validate_package.py` 与 `python3 tools/test_goal_loop.py`，再在目标 OpenCode 环境验证发现、调用和行为测试。

本包不自动修改仓库、不包含未经核实的仓库补丁。集成建议基于此前读取的 v0.4 文件；当前工作树可能已变化。参考链接用于溯源，不是运行依赖。
