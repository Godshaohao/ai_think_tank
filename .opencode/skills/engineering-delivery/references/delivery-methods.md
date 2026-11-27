# Engineering Delivery：执行与迁移检查方法

## 1. 动手前最小调查

```text
project root / git status
current branch / uncommitted changes
Goal/AC version / readonly acceptance location
relevant source / configuration / entry point
runtime (OS, shell, Python/Tcl/EDA tools)
current reproducible failure / logs / outputs
```

不要先运行全仓库大型构建；先定位目标功能的入口和最小回归。

## 2. 失败归因树

```text
无法启动
  ├─ 入口命令/路径/权限
  └─ 软件版本/许可证/环境初始化
能启动但无正确输出
  ├─ 输入缺失或 Schema 变化
  ├─ 算法/业务语义错误
  └─ 输出位置/单位/Corner/缓存不一致
结果正确但用户失败
  ├─ 信息结构/流程问题
  └─ 目标或验收定义问题
```

每个分支应给一个最小验证命令或样例。

## 3. Shell 迁移防坑

- `tcsh/csh` 的 `setenv A value`、`set A = value` 与 Bash 的 `export A=value` 不兼容。
- 需要使用原工具支持的命令行模式或由 `tcsh -c 'source setup.csh; ...'` 启动；确保引用路径，勿直接拼接未经验证的用户输入。
- 长路径、空格、软链、文件权限、挂载和 cwd 均会影响运行。
- 如果工具的退出码不能反映语义失败，需要额外检查其报告/输出内容。

## 4. 变更优先级

1. 修复明确且可复现的 bug。
2. 复用已有配置和脚本，不引入新的专用框架。
3. 对跨项目重复需求再考虑公共工具，并量化维护收益。
4. 模型、数据权威与用户目标变化要返回对应专家和用户确认。

## 5. Git 与权限

先 `git status --short` 识别已有改动；避免强制 reset/clean 或覆盖未提交工作。提交/推送/发布/修改生产系统必须获得相应授权。临时生成文件与实际改动要分开记录。

## 6. 快速测试 vs 正式验收

Builder 运行快速测试以尽早发现实现错误；Verifier 从独立 Oracle 出发做正式判断。不要让 Builder 自动改正式验收的 expected 值。

## 7. 交接示例

```text
Issue: 路径迁移后 STA 报告缺失
Input: 旧新环境路径与启动脚本
Change: 修改 scripts/run_sta.csh 的初始化命令
Local check: 已执行 <实际命令>, exit=0，报告存在
Open: 尚未检查 corner/derate/SPEF 语义是否一致
Verifier request: 与旧环境已确认基准比较 corner 和报告关键字段
```

禁止填写并未执行的命令与不存在的结果路径。
