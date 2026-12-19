# Phase 2 — opt-in tool guard

> Wave 0 起，本文中的独立插件部署步骤仅供历史查阅。旧插件归档在 `tools/legacy_plugins/`，当前入口见 [Runtime V2](RUNTIME_V2_INTEGRATION.md)。

基线 c2ae99b。仅 Linux；Python 3 与 Node/Bun 标准库，无联网依赖。保留角色、权限与配置。插件候选使用 legacy tool.execute.after；公开文档存在 V1/V2 差异，内网 2.5.0 未验证。不得宣称已接入。

## 部署与回退

先在独立工作树运行 Python 和 Node 测试。业务项目复制 tools/runtime_guard.py 到受控绝对路径，使用该路径显式调用。插件候选复制 tools/runtime-guard.mjs 为隔离项目 .opencode/plugins/runtime-guard.ts（先确认该发行版支持此目录与 legacy hook）；不覆盖现有插件。tcsh: `setenv THINKTANK_GUARD_MODE observe`，重启 OpenCode；bash: `export THINKTANK_GUARD_MODE=observe`。确认 .thinktank/runtime-local/events.jsonl 有 loaded 和 oversize，再在隔离项目改为 enforce 并重启。未出现事件即 NOT_SUPPORTED/NOT_TESTED，不启用。回退 unsetenv THINKTANK_GUARD_MODE（bash unset），移除复制的插件，重启。不得提交 runtime-local；部署前在本地 Git exclude 添加 /.thinktank/runtime-local/，确认目录非共享、非符号链接且权限符合项目政策。日志可能敏感；仅授权目录使用，人工清理并监控磁盘。原始输出仅指 hook 实际收到的文本，不保证宿主未预先裁剪。

## 验收

用无敏感内容的 41046 字节单行分别触发 shell/read，确认 observe 不改变返回，enforce 返回不超过 4096/8192 UTF-8 字节，尾部标记可见，原文日志一致。检查普通短输出不变，权限不变，父子会话分别记录。检查后台结果是否经过 hook；未覆盖则记录缺口。对同模型同 AC 独立工作树各跑三次，统计全部 Agent token、失败率（各区间分母）、耗时、最终 AC。不得将缺失 usage 当零。预算与重试目前由显式 CLI 判断，未自动拦截模型请求、自动压缩、停止 provider retry 或强制路由。不得修改 DB。超时仅杀本地进程组，脱离进程组的 HPC 作业需另行确认。日志无硬容量限制。

公开参考：https://opencode.ai/docs/build/plugins/migrate-v1/ 。
