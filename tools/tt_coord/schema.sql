-- Canonical SQLite schema for AI Think Tank Coordination Runtime (R2: Read-Only Projection & Identity).
-- Shared contract for current Python stdlib implementation and future Rust (rusqlite) port.
-- Local filesystem ONLY (WAL mode). Do NOT place on NFS or network filesystems.
-- PRAGMA user_version = 1

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    alias TEXT,
    common_dir_key TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'operator_registered',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worktrees (
    project_id TEXT NOT NULL,
    worktree_id TEXT NOT NULL,
    canonical_root TEXT NOT NULL,
    branch TEXT,
    head_commit TEXT,
    git_dir_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    observed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, worktree_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS agents (
    project_id TEXT NOT NULL,
    agent_instance_id TEXT NOT NULL,
    alias TEXT,
    role TEXT NOT NULL,
    host_instance_id TEXT,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    last_seen TEXT,
    source TEXT NOT NULL DEFAULT 'projection',
    PRIMARY KEY (project_id, agent_instance_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS sessions (
    project_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_instance_id TEXT,
    role TEXT,
    parent_session_id TEXT,
    task_id TEXT,
    goal_id TEXT,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'legacy_task_guard',
    PRIMARY KEY (project_id, session_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS task_projection (
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    goal_id TEXT,
    plan_version INTEGER,
    owner_role TEXT,
    owner_session TEXT,
    delegated_by TEXT,
    state TEXT NOT NULL DEFAULT 'UNKNOWN',
    dispatch_state TEXT,
    rejections INTEGER,
    total_rejections INTEGER,
    source_name TEXT NOT NULL,
    source_version TEXT,
    observed_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    PRIMARY KEY (project_id, task_id, source_name),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS event_projection (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_offset INTEGER,
    kind TEXT NOT NULL,
    session_id TEXT,
    task_id TEXT,
    event_at TEXT,
    payload_sha256 TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    UNIQUE (project_id, source_name, event_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS import_cursors (
    project_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_inode INTEGER,
    byte_offset INTEGER NOT NULL DEFAULT 0,
    last_sha256 TEXT,
    imported_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    partial_tail_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OK',
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_name),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS build_receipt_refs (
    project_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    commit_sha TEXT,
    execution_status TEXT,
    candidate_status TEXT,
    evidence_status TEXT,
    acceptance_eligible INTEGER NOT NULL DEFAULT 0,
    log_sha256 TEXT,
    receipt_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, receipt_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_events_proj_seq ON event_projection(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_proj_task ON event_projection(project_id, task_id, seq);
CREATE INDEX IF NOT EXISTS idx_tasks_proj_state ON task_projection(project_id, state);
CREATE INDEX IF NOT EXISTS idx_sessions_proj_task ON sessions(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_build_refs_proj_task ON build_receipt_refs(project_id, task_id);
