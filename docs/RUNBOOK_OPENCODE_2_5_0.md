# AI Think Tank Runbook — Company Intranet OpenCode v2.5.0 (`bash` & `csh/tcsh`)

Target host: Linux server with NFS `$HOME` / project tree and local XFS/ext4 scratch (`/var/tmp` or approved persistent local root), running `/tools/dk/tools/opencode/2.5.0/opencode.bin`.

## 1. Phase 0: Read-Only Host & Mount Audit

```bash
# Works identically in bash and csh/tcsh (no export/setenv needed)
findmnt -T "$HOME"
findmnt -T "$PWD"
findmnt -T /var/tmp
/tools/dk/tools/opencode/2.5.0/opencode.bin --version
python3 -B tools/tt doctor --workspace "$PWD" --cli-path /tools/dk/tools/opencode/2.5.0/opencode.bin --json
```

## 2. Phase 1: Two-Phase Local Bootstrap (`--plan` first, then `--apply`)

```bash
# Step A: Dry-run plan (ZERO files written)
python3 -B tools/tt setup --local-root /var/tmp --workspace "$PWD" --project-id ai-lib --plan

# Step B: After verifying local XFS/ext4 & owner, apply private 0700 layout + SQLite WAL init
python3 -B tools/tt setup --local-root /var/tmp --workspace "$PWD" --project-id ai-lib --apply

# Step C: Verify DB & unified diagnostics
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" \
    TT_STATE_HOME="/var/tmp/thinktank-$(id -u)/runtime" \
    TT_BUILD_HOME="/var/tmp/thinktank-$(id -u)/build" \
    python3 -B tools/tt doctor --project ai-lib --workspace "$PWD" --cli-path /tools/dk/tools/opencode/2.5.0/opencode.bin --json
```

## 3. Launching OpenCode 2.5.0 with Local State & Shared Coordination

### `bash`
```bash
UID_NUM="$(id -u)"
export TT_COORD_HOME="/var/tmp/thinktank-${UID_NUM}/coord"
export TT_STATE_HOME="/var/tmp/thinktank-${UID_NUM}/runtime"
export TT_BUILD_HOME="/var/tmp/thinktank-${UID_NUM}/build"
export TT_COORD_PROJECT="ai-lib"
export THINKTANK_RUNTIME_MODE="enforce"
export THINKTANK_OWNERSHIP_MODE="observe"
export THINKTANK_RECOVERY_MODE="manual"
export THINKTANK_CODE_MODE="readonly"
/tools/dk/tools/opencode/2.5.0/opencode.bin
```

### `csh` / `tcsh`
```csh
set UID_NUM=`id -u`
env TT_COORD_HOME=/var/tmp/thinktank-${UID_NUM}/coord \
    TT_STATE_HOME=/var/tmp/thinktank-${UID_NUM}/runtime \
    TT_BUILD_HOME=/var/tmp/thinktank-${UID_NUM}/build \
    TT_COORD_PROJECT=ai-lib \
    THINKTANK_RUNTIME_MODE=enforce \
    THINKTANK_OWNERSHIP_MODE=observe \
    THINKTANK_RECOVERY_MODE=manual \
    THINKTANK_CODE_MODE=readonly \
    /tools/dk/tools/opencode/2.5.0/opencode.bin
```

> Always launch in a fresh process; do NOT assume setting env vars in one shell updates an already-running background OpenCode server.

## 3.1 Launching the 5th Session: Monitor Chief (`THINKTANK_CHIEF_MODE=monitor`, Read-Only)

Generate a reproducible quoted launch plan (does not mutate running host services):

```bash
python3 -B tools/tt start --local-root /var/tmp --workspace "$PWD" --project-id ai-lib --mode monitor
```

### `csh` / `tcsh` (Monitor Chief, Strictly Read-Only)
```csh
set UID_NUM=`id -u`
env TT_COORD_HOME=/var/tmp/thinktank-${UID_NUM}/coord \
    TT_STATE_HOME=/var/tmp/thinktank-${UID_NUM}/runtime \
    TT_BUILD_HOME=/var/tmp/thinktank-${UID_NUM}/build \
    TT_COORD_PROJECT=ai-lib \
    THINKTANK_RUNTIME_MODE=enforce \
    THINKTANK_CHIEF_MODE=monitor \
    THINKTANK_OWNERSHIP_MODE=observe \
    THINKTANK_RECOVERY_MODE=manual \
    THINKTANK_CODE_MODE=readonly \
    /tools/dk/tools/opencode/2.5.0/opencode.bin
```

Inside the Monitor Chief chat, run `/tt-panel` to render the deterministic Markdown team snapshot.
If the host binary lacks an embedded TUI panel slot (`refreshMode=CLI_WATCH`), open an adjacent terminal pane (or optional Superhao/WezTerm pane) and run the zero-LLM watch loop:

```bash
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" \
    python3 -B tools/tt panel --project ai-lib --watch --interval 2
```

## 4. Daily Inspection, TUI Panel, Schema v5 Migration & Storage Operations

```bash
# Upgrade an existing v2/v3/v4 coord DB to schema v5 (backup-first; quarantines pre-v5 unverified decisions)
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt coord migrate

# Read-only CLI dashboard (text / markdown / json / specific --view / --watch)
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt panel --project ai-lib --format markdown
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt panel --project ai-lib --view blackboard --json
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt panel --project ai-lib --view ownership --json

# Storage quota, WAL checkpoint plan, and verified Online Backup
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt storage status --project ai-lib --json
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt storage compact --plan
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt storage backup --backup-root "/var/tmp/thinktank-$(id -u)/backups" --apply

# Seal & gzip-archive fully imported events.jsonl (never modifies active unimported bytes)
env TT_COORD_HOME="/var/tmp/thinktank-$(id -u)/coord" python3 -B tools/tt storage archive --project ai-lib --source-id <source_id> --archive-root "/var/tmp/thinktank-$(id -u)/archive" --dry-run
```

## 5. Safe Rollback Procedure

1. Stop active Chief/Builder sessions and verify zero active `*.lock` files in `$TT_STATE_HOME`.
2. Switch any newly enabled capability back to safe defaults (`THINKTANK_OWNERSHIP_MODE=observe`, `THINKTANK_RECOVERY_MODE=manual`, `THINKTANK_CODE_MODE=off`, `THINKTANK_REVIEW_MODE=observe`) without deleting historical records or locks.
3. If restoring a SQLite backup, ALWAYS restore to a brand-new directory and verify integrity before repointing `TT_COORD_HOME`:
```bash
python3 -B tools/tt storage verify --backup-file /var/tmp/thinktank-$(id -u)/backups/<file>.sqlite
python3 -B tools/tt storage restore --backup-file /var/tmp/thinktank-$(id -u)/backups/<file>.sqlite --target-dir /var/tmp/thinktank-$(id -u)/coord-restored --apply
```

## 6. Intranet OpenCode 2.5.0 Acceptance Playbook (v1.5 Batch J — Isolated Test Repo Only)

> **NEVER run fault-injection acceptance steps against a live production branch.** Run on a dedicated isolated Git test repository with local `/var/tmp` SQLite WAL.

1. **4 Chiefs + 1 Monitor Chief startup**:
   - Create two extra linked Git worktrees (`git worktree add ../wt-c -b exp-c`, `git worktree add ../wt-d -b exp-d`) and register them via `tt coord register-worktree`.
   - Launch Chief A and Chief B in the main worktree, Chief C in `wt-c`, Chief D in `wt-d` (`THINKTANK_RUNTIME_MODE=enforce`, `THINKTANK_OWNERSHIP_MODE=observe`, `THINKTANK_RECOVERY_MODE=manual`, `THINKTANK_REVIEW_MODE=observe`).
   - Launch the 5th session with `THINKTANK_CHIEF_MODE=monitor` and open `/tt-panel` (or run `python3 -B tools/tt panel --project <pid> --watch --interval 2` in an adjacent pane — 0 LLM calls).
2. **Cross-Chief task, mailbox & write-intent verification**:
   - Register & claim disjoint tasks on the shared worktree + parallel same-path tasks on `wt-c`/`wt-d`.
   - Send a `BLOCKED` or `TASK_REQUEST` message (`tt coord mail send`), confirm read in prompt/context does NOT auto-ACK, then explicitly ACK (`tt coord mail ack`).
   - In an isolated session with `THINKTANK_OWNERSHIP_MODE=enforce`, verify overlapping write on the shared worktree is rejected (`SHARED_WORKTREE_WRITE_CONFLICT`) while disjoint paths and `wt-c`/`wt-d` remain allowed.
3. **Active review & human decision revision (`v1 -> v2`)**:
   - Record an observe-mode review (`tt coord review tick`), promote to enforce (`tt coord review promote`), and dispatch through the verified read-only `ReviewBridge` (`tt coord review dispatch`) confirming real child Session IDs and quiescence.
   - Approve operator decision `v1`, then revise to `v2` (`review_records.py` + `tt coord decision-ref sync`), confirming all Chiefs' Context Packs project ONLY `v2` while `v1` is `SUPERSEDED`.
4. **Controlled manual recovery (`WAIT_APPROVAL -> APPROVED -> EXECUTED`)**:
   - Inject transient transport retry exhaustion in `THINKTANK_RECOVERY_MODE=manual`; confirm Monitor Chief shows `pending_recovery_requests=1`.
   - Approve via operator receipt (`tt coord recovery approve --approval-file ... --authorization ...` -> `APPROVED` ONLY), then execute via verified Recovery Bridge receipt (`tt coord recovery execute --execution-receipt ...` -> `EXECUTED` + new `owner_epoch`).
5. **4-way Cargo verification & lifecycle recovery**:
   - Run 4 concurrent Cargo jobs across isolated target directories/worktrees (`tools/bench_tt_build.py --output /var/tmp/tt-cargo-e2e`) and verify v2 `build_receipt` ingestion and acceptance eligibility.
   - Close one Chief session, confirm Monitor transitions it to `EXITED` (or `STALE` if killed abruptly), then relaunch cleanly.
6. **Evidence capture**:
   - Record OpenCode version, Git SHA, sanitized env config, project/host/session/task/review IDs, event cursor before/after, latency, LLM call count (`0` for watch/observe), and mark any unexecuted step `NOT_TESTED`.

## 6.1 Graduated Intranet Pilot Order (v1.5-R Batch K4 — 2 Chiefs first, then 4 Chiefs)

Before running a 4-Chief stress pilot on intranet OpenCode 2.5.0, execute the two-step rollout on an isolated Git test repo:

1. **Stage 1 (2 Chiefs + 1 Monitor Chief)**:
   - Run Chief A & Chief B on the same worktree + Monitor Chief (`THINKTANK_CHIEF_MODE=monitor`).
   - Verify optional production-chain flags when opting in:
     - `THINKTANK_AUTO_COORD_CLAIM=1` (opt-in dispatch → SQLite `coord_task` claim/write-intent → `session.deleted` release)
     - `THINKTANK_REQUIRE_COORD_CLAIM=1` (optional strict gate requiring an active claimed coord task before writes in `ownershipMode=enforce`)
     - `THINKTANK_REVIEW_BRIDGE_MANIFEST=/path/to/verified_review_bridge.json` (required whenever `THINKTANK_REVIEW_MODE=enforce`; omitting it explicitly emits `BLOCKED_UNVERIFIED_BRIDGE` instead of silently downgrading to `observe`)
   - Confirm: whole-worktree vs path-scoped write conflict enforcement, Chief A→B offline `TASK_REQUEST` → `ACCEPTED` → claim → explicit `ACK`, scoped Context Pack (`goal:G1` isolated from `goal:G10`), and single-START enforce review dispatch.
2. **Stage 2 (Scale to 4 Chiefs + 1 Monitor Chief)**:
   - Only after Stage 1 passes with zero unresolved anomalies, add `wt-c` and `wt-d` Chiefs and run §6 steps 1–6 end-to-end.
