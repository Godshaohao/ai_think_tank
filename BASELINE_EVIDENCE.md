# Baseline Evidence (`d2981b3` / 2026-12-30)

This file records the verified repository checkout, host capabilities, and activation gap baseline before implementing the v1.0 Real-Operation Fix & 7-Capability Spec.

## 1. Repository & Git Anchor

- **Repository**: `Godshaohao/ai_think_tank` (local working copy: `codex/chief-collab-p0`)
- **Base Commit**: `d2981b35e148eec49972ec38d4f0883c1a85723b` (`Docs & manifest (v1.3 D-F): update acceptance matrix, protocol, host probes, and SHA256SUMS`)
- **Untouched Branches**: `main` (`b3c6524`), Draft PR #1 `codex/p0-1-cargo-build-isolation` (`ff6419e`)
- **Package Manifest**: 14 Agents, 37 Skills, 1 production plugin entry (`.opencode/plugins/thinktank-runtime/index.ts`), 460 files verified in `SHA256SUMS.txt`
- **Offline Baseline Suites**: 42/42 PASS (`python3 -B tools/run_all_tests.py --with-graphviz`)

## 2. Host Distinction (Dev Workstation vs Company Intranet Target)

| Dimension | Current Dev Workstation (Observed) | Company Intranet Target (Reported in Spec) |
|---|---|---|
| OS / Arch | Linux x86_64 (8 vCPU) | Linux multi-Chief server |
| `$HOME` / `$PWD` / `/var/tmp` FS | `ext4` (local) | `$HOME` (`/usr2`) & project (`/proj`) on NFS; `/var/tmp` local XFS |
| OpenCode Binary | `/usr/bin/opencode` = `opencode-rune 2.6.4 (stable)` (desktop/GUI, NO `opencode-cli`) | `/tools/dk/tools/opencode/2.5.0/opencode.bin` (CLI v2.5.0) |
| Python / SQLite | Python 3.14.4 / SQLite 3.46.1 (WAL + FTS5) | Local Python 3 / SQLite |
| Node / Git | Node v22.22.1 / Git 2.53.0 | Available on host |
| `sccache` | Not installed (`BLOCKED / NOT_TESTED`) | Reported v0.15.0 installed (A/B still `NOT_TESTED`) |
| `rusqlite` offline cache | Absent (`libsqlite3-sys-0.30.1` + `sqlx-sqlite-0.8.6` present) | Reported cached (still keep Python `sqlite3` as single authority) |

> **Honesty rule**: Dev-workstation offline/unit/subprocess tests are reported strictly as `OFFLINE_PASS`. Intranet v2.5.0 live CLI/model/multi-Chief checks remain `BLOCKED` / `NOT_TESTED` until executed on the target intranet host with explicit user authorization.

## 3. Verified Code Anchors & Baseline Activation Gaps

| Capability | Existing Code Anchor (`d2981b3`) | Baseline Gap Before P0–P8 |
|---|---|---|
| Coord SQLite | `tools/tt_coord/{store.py,schema.sql,importer.py,tasks.py,mailbox.py,mcp_server.py,context_pack.py,review_scheduler.py,eval_harness.py,migrate.py}` | Refuses NFS `$HOME/.tt-coord` by design; no unified `tt setup`/`tt doctor` bootstrap to place `TT_COORD_HOME` on local XFS/ext4 |
| Runtime V2 Hooks | `.opencode/plugins/thinktank-runtime/{index.ts,runtime.mjs,policy.json}` | No direct runtime bridge to `tt_coord`, `TT_STATE_HOME`, Context Pack injection, or review scheduler |
| Strict / Recovery | `runtime.mjs:146-152`, `recovery-executor.mjs` | Single `THINKTANK_STRICT_ORCHESTRATION` toggle couples ownership, task-guard, dispatch, and recovery |
| Context Pack | `tools/tt_coord/context_pack.py` | Fixed `LIMIT 10` on decisions/objections/messages without `total`/`has_more`/`blocking_count` or content-addressed cache |
| Storage Governance | `runtime.mjs` `quota=64MiB` (per-load evidence only) | No disk budget, segment rotation/archiving, WAL monitoring, or `tt storage` CLI |
| Code Mode | `policy.json` (no `execute` budget / `code_mode` policy) | No read-only allowlist or fail-closed nested-call guard |
| Fork / Experiments | None | No `experiments`/`experiment_candidates` schema or isolated candidate contract |
| TUI & Slash Commands | None (`.opencode/commands/` absent) | No read-only TUI panel, fallback CLI panel, or `.opencode/commands/tt-*.md` |
