# 智囊团并行构建实施报告 · 2026-12-27（2026-12-28 R0/R1 增补）

## 2026-12-28 v1.1 R0（P0.1-FIX）+ R1（真实 2/4 路 Cargo 验证）

基于 Draft PR #1 分支 `codex/p0-1-cargo-build-isolation` @ `b7c6a573a83344c18cec18005de387e95797a14f`（未触碰 `main`，PR 保持 draft），落地规范 v1.1 第 2 章全部修复项并执行真实 2/4 路 Cargo 并发验收：

1. **移除强制内存准入（FIX-01 / FIX-02）**：`tools/tt`、`state.py`、`runner.py`、`bench_tt_build.py` 移除必需 `--memory-mib`、`memory_budget` 排队检查及 `/proc/meminfo`/`memory.max` 读取；旧 `--memory-mib` 参数与旧 `registry.json` 中的 `memory_mib` 仅作可选兼容并被忽略；保留 CPU jobs、slot 互斥、磁盘余量与进程监督，`max_rss_kib` 仅作非强制诊断。
2. **修复 D1 — 回执、候选与证据分离（FIX-03 / FIX-04 / FIX-07）**：引入 `schema_version=2` 不可变回执与 `evaluate_status()` / `verify_evidence()`，分离 `execution_status`、`candidate_status`、`evidence_status`、`acceptance_eligible` 与结构化 `evidence_refs`；日志删除（`MISSING`）、篡改/软链/越界/错绑（`MISMATCH`）及旧 v1 回执均强制 `acceptance_eligible=false` 且 fail-safe 返回 `UNKNOWN`。`status` 支持 `--receipt <run_id>` 精确检索历史不可变回执。
3. **修复 D2 — 声明式 `build_inputs` manifest（FIX-05 / FIX-06）**：`project.py` 新增 `load_inputs_manifest()` 与 `register --inputs-manifest <path>`，支持显式相对 `file`、有上限 `glob`（默认 256 / 硬上限 1024）、受控 `allowed_external_roots` 与 `artifact_ref` 摘要；校验 `project_id`、路径穿越与符号链接逃逸，不扫描无关目录。
4. **CI 与工作站并发实验（FIX-09 / FIX-10 / FIX-11）**：`bench_tt_build.py` 新增 `--jobs-matrix`、主机 CPU/cgroup/sccache 记录及 v2 回执核验；`.github/workflows/ci.yml` 新增独立 `cargo-concurrency-smoke` Job（仅在核数足够时运行，不足时明确标注 `NOT_TESTED`）。
5. **实测证据（本机 Linux x86_64 8 vCPU / ext4 / `rustc+cargo 1.97.1`）**：
   - `tests/test_tt_build.py`：**14/14 PASS**（28.473s，含无内存准入、D1、D2、v1 兼容、精确回执回归）。
   - `tools/bench_tt_build.py --jobs-matrix 2,4 --repeats 3 --reserve 1`：**PASS**（报告摘要见 [cargo_r1.json](docs/evidence/cargo_r1.json)，`raw_report_sha256=591673f486478f94c982290d77df40702ad188e2c3e568545eb33cdde4efde77`）：`fmt/check/clippy/test` 全 PASS；2/4 路 `shared` 冷构建均观测到真实输出锁等待（2 路 `lock_hits=1` 约 2.06–2.09s；4 路 `lock_hits=3` 约 2.04–2.07s）；2/4 路 `isolated` 与 `worktree` 冷构建均 `lock_hits=0` 且 `build.rs` 真实全重叠（`common_build_script_s=1.535–1.600s`），`original/changed/feature` 变异全部重建且产物哈希不同。
   - 增量矩阵 [delta_acceptance.json](docs/evidence/delta_acceptance.json)：**FIX 10/11 PASS、1 BLOCKED（FIX-11：`sccache` 未安装且缺业务 Rust workspace）**；**COORD-01..28 均保持 `NOT_TESTED`**（尚未进入 R2–R6）。

### 参考源码对照表（REF-01..16）

| ID | 项目 / 来源 | 状态 | 版本 / 许可 / MSRV | 用途与不照搬边界 |
|---|---|---|---|---|
| REF-01 | `git/git`（worktree） | 实际复用 | 本机 `git 2.53.0`（GPL-2.0） | R0/R1 独立 worktree 隔离与 `git-common-dir` 身份核对；不宣称 OS 沙箱 |
| REF-02 | `rust-lang/cargo`（build cache / metadata） | 实际复用 | 本机 `cargo 1.97.1` / `rustc 1.97.1`（MIT/Apache-2.0） | `CARGO_TARGET_DIR`/`CARGO_BUILD_BUILD_DIR` 与 `cargo metadata` 校验；不删活动锁 |
| REF-03 | `mozilla/sccache`（Rust.md） | 暂缓 | 未安装（`NOT_TESTED`） | 列为 R1 `FIX-11` 可选对照；不强依赖，禁止 Agent 自设 `RUSTC_WRAPPER` |
| REF-04 | `gastownhall/beads`（coordination / ready.go） | 机制参考 | 未引入依赖（待 R2/R3 核对固定 commit） | 借鉴 DAG ready、原子 claim 与交接；不引入 Dolt 及第二套 issue 真值 |
| REF-05 | `Dicklesworthstone/mcp_agent_mail_rust` | 机制参考 | 未引入依赖（待 R3/R4 核对固定 commit） | 借鉴定向线程、建议性预留与结构化身份；不采用双写 archive/DB 真值 |
| REF-06 | Agent Mail Issues `#154`/`#112`/`#187` | 机制参考 | 公开历史案例（不推断当前是否已修） | 转化为 R2–R4 负例回归：无界列表、归档/DB 漂移、重建串项目 ID |
| REF-07 | `gastownhall/gastown`（architecture / mail） | 机制参考 | 未引入依赖（待 R3/R4 核对固定 commit） | 借鉴工作区生命周期与每目标 ref 候选序列；不复制等级组织或批量二分 |
| REF-08 | `microsoft/autogen`（Magentic-One / `#4177`） | 机制参考 | 未引入依赖 | 借鉴任务/进度账本分离与停滞重规划；不引入强制单 Orchestrator |
| REF-09 | `MAST`（arxiv:2503.13657） | 机制参考 | 公开论文与分类表 | 用于 R3–R6 失败分类映射与负例验收；不以 LLM-as-judge 替代确定性测试 |
| REF-10 | `rusqlite` / SQLite WAL | 暂缓 | 待 R2 锁定（兼容本机 Rust 工具链与 SQLite 3.46+） | 用于 R2 只读投影与本地事务；禁止 NFS WAL 与任意 SQL |
| REF-11 | `modelcontextprotocol/rust-sdk`（`rmcp`） | 暂缓 | 待 R4 锁定并实测 OpenCode 兼容性 | 用于 R4 共享本地 MCP 服务；不默认代理所有 Shell |
| REF-12 | `langchain-ai/langgraph`（Persistence） | 机制参考 | 未引入依赖 | 借鉴 thread checkpoint 与跨 thread store 分离；不替换 Goal Loop V2 |
| REF-13 | `letta-ai/letta` / `openai-agents-python` | 机制参考 | 未引入依赖 | 借鉴分层记忆与按需加载；不新增云依赖或全量复制对话 |
| REF-14 | 本仓库 `.opencode/skills/llm-wiki-engineering` | 实际复用 | 仓库内受控版本（无新外部依赖） | 保持既有来源/Claim/changeset/发布与回滚权威；不新建第二套 Wiki |
| REF-15 | `asg017/sqlite-vec` | 暂缓 | 未引入依赖（待 R6 实测） | 可选派生语义索引；FTS 与精确 ID 先行 |
| REF-16 | `anomalyco/opencode` | 暂缓 | 仅本机 2.6.4 Mock E2E；内网 2.5.0 待验 | 不用新版本文档推定旧宿主能力（如后台自动唤醒） |

---

## 历史记录（2026-12-27 b7c6a57，保留原事实）

上游 main 为 b3c65240a372284ea48edfd2415db29ae79e2e5a。交付范围为 P0.0 审计和 P0.1 可试用的构建管理器。P0.1 真实验收 BLOCKED。未推送，未运行生产任务。

## 修改和使用

1. 先读 [基线](BASELINE_AUDIT.md) 和 [设计决定](docs/ADR_BUILD_SLOTS.md)。保留 14 个角色、37 个 Skill 和唯一插件。未变更两位协调角色已有派发权限、Task Guard 默认值、Goal 验收契约、Wiki、WASM 或历史工具调用处理。
2. [操作和回退](docs/BUILD_MANAGER.md) 覆盖安装条件、可信登记、诊断、命令、JSON、证据和清理边界。工具入口为 tools/tt。tools/tt_build 下 project.py 核对 Git、配置、工具链与输出，state.py 管理私有登记和共享预算，runner.py 监督子进程并生成凭据。Builder 仅对已启用的项目按需使用。
3. [受控实验](tools/bench_tt_build.py) 使用 [零第三方依赖的 Rust 测试工作区](tools/build_probe/Cargo.toml)。tests/test_tt_build.py 覆盖本地真实文件系统和受控子进程。tools/run_all_tests.py 默认只加进程测试，显式指定 --cargo-evidence 才执行工作站实验。CI 仅使用预装工具检查 Rust 样例，缺组件发出警告。CI 绿灯不等于真实并行验收。
4. [验收矩阵](docs/evidence/acceptance.json) 包含 AC-001 至 AC-034，记录被测代码提交、命令、限制和证据摘要。变更按审计、实现、CI、交付整理分提交。发布使用 Git 跟踪文件与 SHA256SUMS.txt，未改写 project_bundle 内的历史归档。

## 阶段判定

|阶段|结果|证据和边界|
|---|---|---|
|P0.0|PASS|已核对 Git 树，记录现有写者、基线和未知项|
|P0.1|BLOCKED|实现及进程替身回归已交付，缺预置 Rust 与 Cargo。没有真实并行或提速结论|
|P0.2 至 P2.1|NOT_TESTED|按规范第 11 节保留阶段门槛，未实施新的跨会话服务、消息、恢复和索引|

解除 P0.1 阻塞需在已预置工具链的隔离工作站运行构建实验，复核共享目录确有等待、2/4 路独立编译区间真实重叠、产物及候选正确、无越权与配额异常。随后才能进入 Rust 只读投影。详见 [已知限制](KNOWN_LIMITATIONS.md)。
