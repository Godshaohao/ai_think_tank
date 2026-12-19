# Patch 03 V2 — Generation guard (9799102)

> Wave 0 起，本文中的独立插件部署步骤仅供历史查阅。旧插件归档在 `tools/legacy_plugins/`，当前入口见 [Runtime V2](RUNTIME_V2_INTEGRATION.md)。
替换旧模块，不并行加载 V1。默认禁用；先 observe，验证真实 legacy tool.execute.before 参数及异常语义后才考虑 enforce。阈值单位 KiB (1024 bytes)，分别为观察/建议拆分/候选硬上限：Write/Edit 8/16/32，Apply Patch 16/32/64，Shell/Bash 4/8/16。THINKTANK_GENERATION_POLICY 可传 JSON，如 {"write":[8,16,32]}。硬上限针对完整 JSON UTF-8 参数，等于上限允许；contentBytes/oldBytes 仅为已知字段的观测值，未知为 null。日志仅元数据，不记录正文。observe 不拒绝，enforce 仅超硬上限拒绝。建议拆分不是自动拆分。不得换语言或编码规避限制。
41,046 字符的历史 grep 返回属于 Patch02 输出预算，不是写入限制。此 hook 在模型生成参数后运行，不能防止生成期间 ECONNRESET，也不能测量生成耗时。生成前由 Chief/Builder 按逻辑单元拆分，模板与数据分离；不限制确定性脚本产生的大文件。阈值是实验值，不是实测 Provider 极限。
安装：先移除旧复制插件，确认宿主 loader 后将 tools/generation-guard.mjs 复制到隔离项目 .opencode/plugins/generation-guard.ts。tcsh: setenv THINKTANK_GENERATION_MODE observe；重启，核对 loaded 和真实工具事件。测试短写入、5KiB、16KiB、32KiB以上、中文、Edit 双文本、shell。核对磁盘和失败恢复。回退 unsetenv THINKTANK_GENERATION_MODE，删除复制插件并重启。真实宿主未测试。
