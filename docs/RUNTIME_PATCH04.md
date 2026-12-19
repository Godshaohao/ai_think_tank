# Patch 04 v2 — advisory context controller

> Wave 0 起，本文中的独立插件部署步骤仅供历史查阅。旧插件归档在 `tools/legacy_plugins/`，当前入口见 [Runtime V2](RUNTIME_V2_INTEGRATION.md)。
替换旧 Patch 04，不是叠加安装。基线 446c262；不改变模型配置，不调用 abort/compact/create。旧 enforce 环境变量自动降级为 observe。先移除旧插件入口（备份到插件目录外），重启；不要让旧 64K abort 插件同时加载。Phase 1/2 的固定阈值仍需同步修改，见 `docs/RUNTIME_PATCH04_MIGRATION.md`。

安装：`node tests/test-context-controller.mjs`；确认内网 OpenCode 支持 legacy event hook 后，在隔离项目复制 `tools/context-controller.mjs` 到 .opencode/plugins/context-controller.ts；tcsh: setenv THINKTANK_CONTEXT_MODE observe。重启，查看 stderr/宿主日志的 thinktank-context-v2。未见真实 message.updated 即 NOT_TESTED。回退：unsetenv THINKTANK_CONTEXT_MODE，移除新入口，重启（不要恢复旧 enforce）。

默认容量600000，预留32000（假设，须核实真实 input/output 限制）；Chief 64/100/128K，Builder 100/128/160K，Decision 64/80/100K，Verifier 64/100/128K，其他100/128/160K；180K风险复核。均为建议动作，不是硬限制。可用 THINKTANK_CONTEXT_POLICY JSON 覆盖，例如 tcsh: setenv THINKTANK_CONTEXT_POLICY '{"capacity":600000,"reserve":32000,"risk":180000,"usageMode":"unverified"}'。usageMode inclusive 表示 input 已含缓存，exclusive 表示 input 与 cache.read/write 互斥（必须验证两者不重叠），unverified 默认仅报告原始 input，不代表完整上下文。缺失或零为 unknown。recordedInput 是本进程本 session 已观测成功消息累计，不是计费或任务总量；重启丢失，失败请求不计。agent 字段缺失使用 default。事件去重集合随会话增长，删除事件清理；长期运行需进一步持久化/限额。未验证实际宿主事件、缓存口径、原生压缩接口。没有自动压缩、检查点、任务级预算或性能采样；由 Chief/未来 Goal Controller 消费建议。不得在运行中直接终止 Builder。

验收：真实父子 session 事件、缓存口径、压缩前后 usage、低于64K不干预、超过128K不 abort、180K风险记录；在安全边界人工 checkpoint 和原生压缩，验证 AC 不丢失。对 64/100/128/160/180/200K 分区统计请求数、失败数、TTFT、耗时及质量，不故意膨胀生产会话。模拟测试不能替代宿主验收。
