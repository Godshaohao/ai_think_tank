# Patch 03 — Generation guard (446c262)

独立候选插件，不覆盖 Phase 2，不修改权限。Node/Bun 标准库。先运行 `node tests/test-generation-guard.mjs`。确认内网版本支持 legacy `tool.execute.before`、`input.tool`、`output.args` 和抛错阻止执行的语义后，将 `tools/generation-guard.mjs` 复制为隔离项目 `.opencode/plugins/generation-guard.ts`。tcsh: `setenv THINKTANK_GENERATION_MODE observe`（bash: `export THINKTANK_GENERATION_MODE=observe`）；重启。观察终端诊断（宿主可能重定向 stderr），确认后才改 `enforce`。测试使用无敏感内容，要求模型分别调用短写入、超过 4096 字节写入、`edit`、`apply_patch`、shell heredoc；核对磁盘确认超限操作未执行，短操作成功。若宿主吞掉异常或参数结构不符，不启用。回退 `unsetenv THINKTANK_GENERATION_MODE`（bash: `unset THINKTANK_GENERATION_MODE`），删除复制的插件并重启。

预算是整个 JSON 参数的 UTF-8 字节数，适用于所有会话，不仅 Builder；可能误拦合法长命令，4096 是试验值。不会限制工具调用次数、模型生成 token 或工具调用之前的网络传输；无法防止脚本读取已有文件并生成大型产物（这是允许的确定性处理）。不自动拆分代码，不修改原有文件，不保证阻止模型重试。禁止通过换语言或编码绕过预算。大产物采用短脚本+模板+数据，按逻辑单元验收。真实环境未测试。此包不是完整仓库 git diff；手动安装独立候选插件。
