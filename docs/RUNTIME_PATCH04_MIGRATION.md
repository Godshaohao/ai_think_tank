# 仓库合入清单（人工审查，不自动改写）

> Wave 0 起，本文中的独立插件部署步骤仅供历史查阅。旧插件归档在 `tools/legacy_plugins/`，当前入口见 [Runtime V2](RUNTIME_V2_INTEGRATION.md)。
1. 替换旧 Patch04 源码及测试、部署入口，禁止同时加载旧版。检查全局和项目插件目录。
2. 搜索 AGENTS.md、chief/builder/verifier、context-management、harness-engineering、engineering-delivery、runtime_guard.py、运行文档及测试中的 32000/48000/64000、32K/48K/64K。只修改上下文阈值相关语义，不误改工具字节预算。
3. 将固定停止规则改为按角色软预算，未知 usage 仅记录；安全边界 checkpoint/compact；180K 风险复核。旧 runtime_guard.py decide 仍返回旧动作，迁移前禁止作为自动控制依据；后续统一读取单一策略，更新 Python 测试和调用方。不要宣称此包已修改这些文件。
4. 更新 SHA256SUMS 和 VALIDATION_REPORT，执行 package、goal loop、Python guard、Node 插件测试；真实宿主验收单列 NOT_TESTED。保留原生 compaction 配置直到核实版本 schema。
