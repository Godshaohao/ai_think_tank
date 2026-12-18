# Runtime & Context Engineering

基线 7c7aee5。保留原有角色、权限、Goal 与知识审批。规则是提示词约束；runtime_guard 是显式调用的确定性工具，不是自动拦截器。

## 使用

在授权目录预先建立日志目录，使用唯一文件名：

```sh
python3 tools/runtime_guard.py run --log logs/search-001.log -- grep -nE '19|17|37' target.html
python3 tools/runtime_guard.py preview logs/search-001.log --limit 4096
python3 tools/runtime_guard.py decide --tokens 48000 --failures 0
```

Shell 复合命令需要明确选择实际 shell；不绕过权限。日志可能包含敏感数据，只在授权项目中保存，不自动入库或推送。预览限制的是原始字节，JSON 转义后可能更长；日志磁盘容量由项目管理。该工具不负责超时终止或后台作业。输入 token 由实际运行观测提供，不将字符数冒充 token。

## 实际集成门槛

OpenCode 2.5.0 的实际发行版、插件 API、provider adapter 未获得运行验证。不要自动安装未经核实的 hook。下一阶段先在隔离项目核对工具返回 hook 是否覆盖 shell/read、异步 background-result 是否经过同一路径、请求前消息转换是否能取得预算、失败事件是否可阻止自动重试、compaction/session API 是否可调用。每项必须有实际轨迹；不支持则保持显式工具与人工交接。禁止直接修改会话 DB 或删除历史消息。

## A/B 验收

同模型、同输入、同 AC、同授权、独立工作树，至少重复三次；记录父子会话 input/output、usage 缺失、缓存字段、请求耗时、失败与实际尝试数、最终 AC。对各输入区间分别统计成功与失败分母；失败输入未知时单列，代理值另列。统计全 Agent 成本，不只 Chief。

- 完整 HTML：Chief 实际调用 Builder；必要 Skill 有加载轨迹；Verifier 独立验收。
- 41,046 字节单行：完整日志保留，普通预览最多 4096 原始字节。
- 32K/48K/64K：分别提醒、检查点、停止扩展并压缩或交接；未取得 token 时标未知。
- 注入连续三次传输失败：第二次改变策略，第三次停止；确认旧写入者退出、核对磁盘后恢复。
- 异步专家返回：检查真实 background-result，不只启动回执。
- 新会话：保留 Goal 版本、AC、已验证产物与下一步；不重复写入；临时日志不进入 Wiki。

初始目标：常规峰值 64K 内、全 Agent 累计 input 下降 60%，质量不降。均为待验证目标，非实测结论。
