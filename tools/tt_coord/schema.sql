-- Canonical SQLite schema for AI Think Tank Coordination Runtime (R2.1–R6 + P5 + v1.4/v1.5/v1.6: Schema v6).
-- Shared contract for current Python stdlib implementation and future Rust (rusqlite/sqlx-sqlite) port.
-- Local filesystem ONLY (WAL mode). Do NOT place on NFS or network filesystems.
-- PRAGMA user_version = 7

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    alias TEXT,
    common_dir_key TEXT NOT NULL UNIQUE,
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
    UNIQUE (project_id, git_dir_key),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    worktree_id TEXT,
    source_kind TEXT NOT NULL,
    alias TEXT,
    canonical_path TEXT NOT NULL,
    source_dev INTEGER,
    source_inode INTEGER,
    generation INTEGER NOT NULL DEFAULT 1,
    host_instance_id TEXT,
    registered_by TEXT NOT NULL DEFAULT 'operator',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, source_kind, canonical_path),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS agents (
    project_id TEXT NOT NULL,
    agent_instance_id TEXT NOT NULL,
    alias TEXT,
    role TEXT NOT NULL,
    role_revision INTEGER NOT NULL DEFAULT 0,
    role_status TEXT NOT NULL DEFAULT 'PENDING',
    role_provenance_json TEXT NOT NULL DEFAULT '{}',
    mode TEXT NOT NULL DEFAULT 'execution',
    model TEXT,
    worktree_id TEXT,
    host_instance_id TEXT,
    activation_epoch INTEGER NOT NULL DEFAULT 1,
    member_id TEXT,
    source_namespace TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    read_only INTEGER NOT NULL DEFAULT 0,
    heartbeat_at TEXT,
    last_seen TEXT,
    source_id TEXT,
    source TEXT NOT NULL DEFAULT 'projection',
    PRIMARY KEY (project_id, agent_instance_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS sessions (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    host_instance_id TEXT,
    worktree_id TEXT,
    agent_instance_id TEXT,
    role TEXT,
    parent_session_id TEXT,
    task_id TEXT,
    goal_id TEXT,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    row_state TEXT NOT NULL DEFAULT 'ACTIVE',
    snapshot_generation INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'legacy_task_guard',
    PRIMARY KEY (project_id, source_id, session_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS task_projection (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    worktree_id TEXT,
    goal_id TEXT,
    plan_version INTEGER,
    owner_role TEXT,
    owner_session TEXT,
    delegated_by TEXT,
    state TEXT NOT NULL DEFAULT 'UNKNOWN',
    dispatch_state TEXT,
    row_state TEXT NOT NULL DEFAULT 'ACTIVE',
    snapshot_generation INTEGER NOT NULL DEFAULT 0,
    rejections INTEGER,
    total_rejections INTEGER,
    source_name TEXT NOT NULL,
    source_version TEXT,
    observed_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    PRIMARY KEY (project_id, source_id, task_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS dispatch_attempts (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    dispatch_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    goal_id TEXT,
    parent_session_id TEXT,
    child_session_id TEXT,
    agent TEXT,
    state TEXT NOT NULL,
    last_error TEXT,
    observed_at TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    PRIMARY KEY (project_id, source_id, dispatch_id, attempt_no),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS event_projection (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_id_origin TEXT NOT NULL DEFAULT 'explicit',
    source_name TEXT NOT NULL,
    source_generation INTEGER NOT NULL DEFAULT 1,
    source_offset INTEGER,
    kind TEXT NOT NULL,
    host_instance_id TEXT,
    session_id TEXT,
    parent_session_id TEXT,
    child_session_id TEXT,
    role TEXT,
    task_id TEXT,
    goal_id TEXT,
    dispatch_id TEXT,
    event_at TEXT,
    payload_sha256 TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    UNIQUE (project_id, source_id, event_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS import_cursors (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_dev INTEGER,
    source_inode INTEGER,
    generation INTEGER NOT NULL DEFAULT 1,
    snapshot_generation INTEGER NOT NULL DEFAULT 0,
    cursor_revision INTEGER NOT NULL DEFAULT 0,
    byte_offset INTEGER NOT NULL DEFAULT 0,
    last_sha256 TEXT,
    prefix_sha256 TEXT,
    block_anchors_json TEXT,
    imported_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    partial_tail_bytes INTEGER NOT NULL DEFAULT 0,
    conflict_flag INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OK',
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS build_receipt_refs (
    project_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    commit_sha TEXT,
    candidate_fingerprint TEXT,
    receipt_schema_version INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 1,
    state_rank INTEGER NOT NULL DEFAULT 0,
    execution_status TEXT,
    candidate_status TEXT,
    evidence_status TEXT,
    acceptance_eligible INTEGER NOT NULL DEFAULT 0,
    conflict_status TEXT,
    conflict_detail TEXT,
    log_sha256 TEXT,
    receipt_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, source_id, receipt_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS migration_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    status TEXT NOT NULL,
    backup_path TEXT,
    detail_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

-- R3/G3/G1 tables (declared here so schema v2 is single-version; R3 writes stay opt-in via CLI)
CREATE TABLE IF NOT EXISTS coord_tasks (
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    goal_id TEXT,
    plan_version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'PROPOSED',
    owner_agent TEXT,
    owner_session TEXT,
    owner_epoch INTEGER NOT NULL DEFAULT 0,
    attempt_no INTEGER NOT NULL DEFAULT 0,
    worktree_id TEXT,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    write_paths_json TEXT NOT NULL DEFAULT '[]',
    lease_expires_at TEXT,
    claim_receipt_id TEXT,
    candidate_ref TEXT,
    verification_ref TEXT,
    verification_kind TEXT,
    verification_digest TEXT,
    verified_by TEXT,
    author_session TEXT,
    author_member_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, task_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS write_intents (
    project_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    worktree_id TEXT,
    owner_agent TEXT NOT NULL,
    owner_session TEXT,
    paths_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, intent_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS decision_refs (
    project_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    scope_level TEXT NOT NULL,
    scope_ref TEXT NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    trust_status TEXT NOT NULL DEFAULT 'VERIFIED_HUMAN',
    proof_kind TEXT NOT NULL DEFAULT 'VERIFIED_HUMAN',
    policy_id TEXT,
    policy_revision INTEGER,
    policy_digest TEXT,
    decider_session TEXT,
    decider_role TEXT,
    decider_role_revision INTEGER,
    proposal_id TEXT,
    approval_ref TEXT,
    approver TEXT,
    principal TEXT,
    decision_summary TEXT,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    supersedes TEXT,
    content_sha256 TEXT NOT NULL,
    authority_path TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (project_id, decision_id, revision),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS review_requests (
    review_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    work_key TEXT NOT NULL UNIQUE,
    trigger_type TEXT NOT NULL,
    evidence_digest TEXT,
    candidate_ref TEXT,
    mode TEXT NOT NULL DEFAULT 'observe',
    status TEXT NOT NULL DEFAULT 'DUE',
    disposition TEXT,
    claimed_by TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    attempt_no INTEGER NOT NULL DEFAULT 0,
    plan_revision INTEGER NOT NULL DEFAULT 1,
    idempotency_key TEXT,
    child_sessions_json TEXT NOT NULL DEFAULT '[]',
    participants_json TEXT NOT NULL DEFAULT '[]',
    slot_key TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS review_scheduler_state (
    project_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    last_tick_at TEXT,
    last_review_at TEXT,
    last_evidence_digest TEXT,
    active_seconds_accum INTEGER NOT NULL DEFAULT 0,
    last_activity_at TEXT,
    PRIMARY KEY (project_id, scope_key),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_sources_proj_kind ON sources(project_id, source_kind);
CREATE INDEX IF NOT EXISTS idx_events_proj_seq ON event_projection(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_proj_task ON event_projection(project_id, task_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_proj_goal ON event_projection(project_id, goal_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_proj_dispatch ON event_projection(project_id, dispatch_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_proj_src ON event_projection(project_id, source_id, seq);
CREATE INDEX IF NOT EXISTS idx_tasks_proj_state ON task_projection(project_id, state);
CREATE INDEX IF NOT EXISTS idx_tasks_proj_task ON task_projection(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_dispatch_proj_task ON dispatch_attempts(project_id, task_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_sessions_proj_task ON sessions(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_build_refs_proj_task ON build_receipt_refs(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_coord_tasks_state ON coord_tasks(project_id, state);
CREATE INDEX IF NOT EXISTS idx_write_intents_wt ON write_intents(project_id, worktree_id, status);
CREATE INDEX IF NOT EXISTS idx_review_req_proj_status ON review_requests(project_id, status, updated_at);

-- R4/v1.4 (G2/G4 + Blackboard): SQLite Mailbox, Blackboard Projection, Objections, Decision Outbox
CREATE TABLE IF NOT EXISTS mailbox_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    thread_id TEXT,
    parent_message_id TEXT,
    correlation_id TEXT,
    topic TEXT,
    scope_level TEXT,
    scope_ref TEXT,
    severity TEXT,
    visibility TEXT NOT NULL DEFAULT 'direct',
    goal_id TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,
    sender_instance TEXT NOT NULL,
    sender_role TEXT NOT NULL,
    subject TEXT NOT NULL,
    body_json TEXT NOT NULL,
    authority_origin TEXT NOT NULL DEFAULT 'agent',
    ref_decision_id TEXT,
    ref_review_id TEXT,
    content_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS mailbox_recipients (
    project_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    recipient_instance TEXT NOT NULL,
    delivery_status TEXT NOT NULL DEFAULT 'PENDING',
    handling_status TEXT NOT NULL DEFAULT 'PENDING',
    acked_at TEXT,
    handled_at TEXT,
    response_message_id TEXT,
    recipient_kind TEXT NOT NULL DEFAULT 'session',
    handler_session TEXT,
    handler_epoch INTEGER NOT NULL DEFAULT 0,
    ack_note TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, message_id, recipient_instance),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (message_id) REFERENCES mailbox_messages(message_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS decision_outbox (
    outbox_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    message_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS recovery_requests (
    recovery_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    goal_id TEXT,
    task_id TEXT,
    session_id TEXT NOT NULL,
    dispatch_id TEXT,
    owner_epoch INTEGER NOT NULL DEFAULT 0,
    worktree_id TEXT,
    recovery_mode TEXT NOT NULL DEFAULT 'manual',
    failure_category TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'WAIT_APPROVAL',
    approval_ref TEXT,
    approver TEXT,
    new_session_id TEXT,
    strategy TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS objections (
    objection_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    review_id TEXT,
    candidate_ref TEXT,
    raised_by_role TEXT NOT NULL,
    raised_by_session TEXT NOT NULL,
    severity TEXT NOT NULL,
    claim TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    impact_refs_json TEXT NOT NULL,
    minimal_check TEXT NOT NULL,
    requested_disposition TEXT NOT NULL DEFAULT 'REVIEW',
    status TEXT NOT NULL DEFAULT 'OPEN',
    responder_role TEXT,
    responder_session TEXT,
    response_reason TEXT,
    response_evidence_refs_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

-- R5 (G5): Bounded Context Pack snapshots (references authoritative state; never replaces it)
CREATE TABLE IF NOT EXISTS context_packs (
    pack_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    goal_id TEXT,
    task_id TEXT,
    scope_ref TEXT,
    content_sha256 TEXT NOT NULL,
    pack_json TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

-- R6 (G6): Recorded evaluation runs (offline/fixture/host/live strictly separated)
CREATE TABLE IF NOT EXISTS eval_runs (
    eval_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    level TEXT NOT NULL,
    label TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_mailbox_msg_proj_seq ON mailbox_messages(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_mailbox_msg_thread ON mailbox_messages(project_id, thread_id, seq);
CREATE INDEX IF NOT EXISTS idx_mailbox_rcpt_inbox ON mailbox_recipients(project_id, recipient_instance, delivery_status);
CREATE INDEX IF NOT EXISTS idx_objections_proj_status ON objections(project_id, status, severity);
CREATE INDEX IF NOT EXISTS idx_context_packs_proj_task ON context_packs(project_id, task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_eval_runs_proj ON eval_runs(project_id, created_at);

-- P5: Agent Fork / Experiment candidates (isolated from formal project decision_refs until approved)
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    goal_id TEXT,
    parent_task_id TEXT,
    parent_session_id TEXT,
    base_commit TEXT NOT NULL,
    base_context_pack_id TEXT,
    baseline_acceptance_ref TEXT,
    dataset_digest TEXT,
    fork_kind TEXT NOT NULL DEFAULT 'reconstructed_fork',
    budget_total INTEGER NOT NULL,
    spent_total INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',
    winning_candidate_id TEXT,
    approval_ref TEXT,
    review_ref TEXT,
    integration_check_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS experiment_candidates (
    candidate_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    role_model TEXT NOT NULL,
    session_id TEXT,
    task_id TEXT,
    worktree_id TEXT NOT NULL,
    branch_ref TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL DEFAULT 1,
    allocated_budget INTEGER NOT NULL,
    measured_usage INTEGER NOT NULL DEFAULT 0,
    artifact_ref TEXT,
    verification_ref TEXT,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'PROPOSED',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (experiment_id, worktree_id),
    UNIQUE (experiment_id, branch_ref),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_experiments_proj ON experiments(project_id, status);
CREATE INDEX IF NOT EXISTS idx_exp_candidates_exp ON experiment_candidates(experiment_id, status);
CREATE INDEX IF NOT EXISTS idx_mailbox_msg_vis ON mailbox_messages(project_id, visibility, seq);
CREATE INDEX IF NOT EXISTS idx_mailbox_msg_topic ON mailbox_messages(project_id, topic, seq);
CREATE INDEX IF NOT EXISTS idx_recovery_req_proj ON recovery_requests(project_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_decision_outbox_proj ON decision_outbox(project_id, status);

-- v1.6 Schema v6: Optional explicit Members, Member-Session Bindings & Operator-Authorized Decision Policies
CREATE TABLE IF NOT EXISTS members (
    project_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    display_alias TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_by TEXT NOT NULL DEFAULT 'operator',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, member_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS member_bindings (
    project_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    agent_instance_id TEXT NOT NULL,
    bound_role TEXT NOT NULL DEFAULT 'UNKNOWN',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    bound_by TEXT NOT NULL DEFAULT 'operator',
    bound_at TEXT NOT NULL,
    PRIMARY KEY (project_id, member_id, agent_instance_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, member_id) REFERENCES members(project_id, member_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS decision_policies (
    project_id TEXT NOT NULL,
    policy_id TEXT NOT NULL,
    policy_revision INTEGER NOT NULL,
    autonomy TEXT NOT NULL,
    risk_appetite TEXT NOT NULL,
    arch_priority TEXT NOT NULL,
    scope_preferences_json TEXT NOT NULL DEFAULT '[]',
    authority_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    policy_digest TEXT NOT NULL,
    authority_path TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    principal TEXT NOT NULL,
    valid_until TEXT,
    activated_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT,
    PRIMARY KEY (project_id, policy_id, policy_revision),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_agents_member ON agents(project_id, member_id);
CREATE INDEX IF NOT EXISTS idx_members_proj ON members(project_id, status);
CREATE INDEX IF NOT EXISTS idx_member_bindings_session ON member_bindings(project_id, agent_instance_id);
CREATE INDEX IF NOT EXISTS idx_decision_policies_proj ON decision_policies(project_id, status, policy_id, policy_revision);

-- v1.6.3 Schema v7: Immutable runtime-captured Decision Proposals with trusted provenance
CREATE TABLE IF NOT EXISTS decision_proposals (
    project_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    requested_revision INTEGER NOT NULL DEFAULT 1,
    scope_level TEXT NOT NULL DEFAULT 'goal',
    scope_ref TEXT NOT NULL,
    goal_id TEXT,
    task_id TEXT,
    worktree_id TEXT,
    candidate_ref TEXT,
    operation TEXT NOT NULL,
    selected TEXT NOT NULL,
    decision_summary TEXT NOT NULL,
    alternative TEXT,
    crux TEXT,
    flip_conditions_json TEXT NOT NULL DEFAULT '[]',
    residual_risks_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    proposal_json TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    raw_digest TEXT NOT NULL,
    raw_evidence_path TEXT,
    parent_session_id TEXT NOT NULL,
    decider_session TEXT NOT NULL,
    decider_role TEXT NOT NULL,
    decider_role_revision INTEGER NOT NULL DEFAULT 0,
    decider_activation_epoch INTEGER NOT NULL DEFAULT 1,
    dispatch_id TEXT,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    host_instance_id TEXT,
    call_id TEXT,
    policy_id TEXT,
    policy_revision INTEGER,
    policy_digest TEXT,
    completion_status TEXT NOT NULL DEFAULT 'COMPLETED',
    status TEXT NOT NULL DEFAULT 'CAPTURED',
    captured_by TEXT NOT NULL DEFAULT 'runtime_hook',
    captured_at TEXT NOT NULL,
    activated_decision_rev INTEGER,
    activated_approval_ref TEXT,
    reason_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, proposal_id),
    FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_decision_proposals_proj ON decision_proposals(project_id, status, captured_at);
CREATE INDEX IF NOT EXISTS idx_decision_proposals_dec ON decision_proposals(project_id, decision_id, requested_revision);
CREATE INDEX IF NOT EXISTS idx_decision_proposals_disp ON decision_proposals(project_id, dispatch_id, attempt_no);
