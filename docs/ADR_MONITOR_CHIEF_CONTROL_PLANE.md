# ADR: Monitor Chief, In-Chat Team Control Plane & Production Correctness Hardening (v1.4)

- **Date**: 2027-01-01
- **Branch**: `codex/chief-collab-p0`
- **Baseline**: `d9b8dfadb6dbcee135cc8775b245d847550dda9f`
- **Status**: Accepted (Offline Verified; Intranet OpenCode 2.5.0 Live Verification Pending)

## 1. Context

Multi-Chief collaboration (3–4 peer Chiefs + independent Decision Expert / Challenger / domain specialists) requires an observable, trustworthy in-chat control plane without introducing a 15th agent, a global Super Chief, or a standalone Electron IDE, while preserving all existing constraints (no memory admission quotas, single SQLite WAL authority on local disk, Goal V2 + `review_records.py` approval authority).

## 2. Decisions

1. **Unified Effective Config & Sticky Local Parent vs Private State Root (A1)**:
   - Precedence: `trusted operator CLI overrides > explicit env vars > project .thinktank/config.toml > safe defaults`.
   - `check_local_parent_dir` allows either a verified local sticky public parent (`/var/tmp`, `1777`, root/system-owned) OR a private user-owned local dir, and creates a `0700` user-owned `thinktank-<uid>` root beneath it without ever `chmod`-ing the parent.
   - `tt doctor` and `runtime.mjs` share the exact same `runtime_dir` computation (`<TT_STATE_HOME>/projects/<project_id>/worktrees/<worktree_id>`).

2. **Single-Authority Human Decision Provenance (A2)**:
   - All `decision_refs` `APPROVED` projections (`sync_decision_from_review_record` and `project_decision_ref`) MUST validate against `review_records.verify_approved_decision_record` + operator authorization outside the workspace.
   - Cross-project receipts, forged standalone JSON, goal→project scope escalation, cross-scope supersede, and stale revision replay are rejected.
   - Pre-v5 legacy `APPROVED` rows are preserved and marked `QUARANTINED_UNVERIFIED` during `v4 -> v5` migration until explicitly re-verified.
   - Outbox delivery (`decision_outbox`) ensures interrupted notifications can be replayed idempotently.

3. **Idempotent ReviewBridge & Unforgeable DAG Verification (A3–A4)**:
   - `dispatch_review_via_bridge` uses short-tx CAS (`DUE/VERIFIED_NOT_CREATED -> PREPARED`) before invoking external subprocesses, and strictly runs `bridge.lookup()` on any in-flight or `RESULT_UNKNOWN` state (never duplicate `START`).
   - `coord_tasks` remains explicitly `coord_projection_opt_in` and `DONE` requires either a verified Cargo v2 `build_receipt_refs` entry or an independent canonical Verifier JSON receipt (rejecting self-verification, fake strings, stale epochs/candidates, and mismatched AC versions).

4. **Monitor Chief as Trusted Read-Only Mode of Existing `chief` (C1–C5)**:
   - Implemented via `THINKTANK_CHIEF_MODE=monitor` (plus `execution` and operator-granted `coordination`), keeping exact **14 Agents / 37 Skills / 1 production plugin entry**.
   - Both `ownership.mjs` (runtime `execute.before`) and `mcp_server.py` (`--mode monitor`) enforce strict read-only tool admission, blocking writes, dispatches, ACKs, review ticks, and mutating shell/MCP calls.
   - **Same-UID Boundary Honesty**: Within the same OS user account, shell/filesystem isolation relies on OpenCode's tool/permission guard and trusted runtime hooks; if a host exposes unrestricted arbitrary shell execution under the same UID, OS-level separation requires distinct service accounts or a trusted broker.

5. **Schema v5 Additive Migration & Single SQLite Store (B1–E3)**:
   - Additive backup-first migration from v2/v3/v4 → v5 adds agent heartbeat/mode fields, verified decision summary/provenance, review attempt tracking, task verification digests, unified Blackboard/Mailbox columns (`visibility`, `topic`, `handling_status`), `decision_outbox`, and durable `recovery_requests`.
   - Context Pack read path runs inside a pure `mode=ro` connection on cache hits and `--no-persist` runtime hooks (zero `BEGIN IMMEDIATE` write locks on routine reads).
   - Segment rotation uses an exclusive lockfile, post-seal trailing-bytes capture, and streaming 64 KiB SHA-256 + gzip verification.

6. **Optional Superhao / WezTerm Terminal Adapter (F1–F2)**:
   - `tools/tt_terminal/wezterm_adapter.py` maps UI panes to worktrees read-only using safe argv plans; UI identity is strictly separated from trusted session/task identity and is never required for core operation.
