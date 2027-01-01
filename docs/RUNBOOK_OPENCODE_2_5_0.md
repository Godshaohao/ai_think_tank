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
