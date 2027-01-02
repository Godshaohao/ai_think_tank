"""Explicit, backup-first forward migration from coord schema v1 -> v2 (P0R-10).

Guarantees:
  - Never silently rewrites v1 DB during normal open/init.
  - Creates a verified SQLite Backup API snapshot before modifying schema.
  - Maps legacy sources to registered source_id rows; marks projects with >1 worktree
    and potentially overwritten legacy source_names as AMBIGUOUS_REIMPORT_REQUIRED.
  - Atomic single-transaction table migration; interrupted migration leaves v1 intact
    and re-running is idempotent.
  - Rejects unknown user_version values.
"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from tt_build.project import require
from .store import SCHEMA_PATH, SCHEMA_VERSION, connect, db_path, utc_now


def _legacy_source_id(project_id, source_kind, source_name, path_hint):
    h = hashlib.sha256(f'v1:{project_id}:{source_kind}:{source_name}:{path_hint}'.encode('utf-8')).hexdigest()[:16]
    return f'src-v1-{h}'


def _backup_db(src_path, backup_dir=None):
    bdir = Path(backup_dir) if backup_dir else (src_path.parent / 'backups')
    bdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    bpath = bdir / f'coord-v1-{uuid.uuid4().hex[:12]}.sqlite'
    src = sqlite3.connect(f'file:{src_path}?mode=ro', uri=True)
    dst = sqlite3.connect(str(bpath))
    try:
        src.backup(dst)
        chk = dst.execute('PRAGMA integrity_check').fetchone()[0]
        require(chk == 'ok', f'backup integrity_check failed: {chk}')
    finally:
        dst.close()
        src.close()
    os.chmod(bpath, 0o600)
    return bpath


def _infer_kind(source_name, cursor_path):
    if source_name == 'task_guard' or (cursor_path and cursor_path.endswith('task-guard.json')):
        return 'task_guard'
    if source_name == 'dispatch_state' or (cursor_path and cursor_path.endswith('dispatch-state.json')):
        return 'dispatch_state'
    if source_name == 'build_receipt':
        return 'build_receipt_root'
    return 'events'


def migrate_v1_to_v2(home, *, backup_dir=None, _fault_after_copy=False):
    os.umask(0o077)
    p = db_path(home)
    require(p.is_file(), 'coordination database not initialized')
    con = connect(home, readonly=False)
    try:
        cur_ver = con.execute('PRAGMA user_version').fetchone()[0]
        if cur_ver == SCHEMA_VERSION:
            return dict(status='ALREADY_MIGRATED', schema_version=SCHEMA_VERSION, db=str(p))
        if cur_ver in (2, 3, 4, 5, 6):
            return _migrate_additive_to_latest(con, p, from_ver=cur_ver, backup_dir=backup_dir)
        require(cur_ver == 1, f'unsupported source schema user_version={cur_ver}; only v1..v6 -> v{SCHEMA_VERSION} is supported')

        backup_path = _backup_db(p, backup_dir=backup_dir)
        started_at = utc_now()
        ambiguous_sources = []
        migrated_sources = 0

        # Use legacy schema inspection before rebuilding tables inside a single transaction.
        wt_counts = {
            r['project_id']: r['cnt']
            for r in con.execute('SELECT project_id, COUNT(*) AS cnt FROM worktrees GROUP BY project_id').fetchall()
        }
        old_projects = [dict(r) for r in con.execute('SELECT * FROM projects').fetchall()]
        old_worktrees = [dict(r) for r in con.execute('SELECT * FROM worktrees').fetchall()]
        old_agents = [dict(r) for r in con.execute('SELECT * FROM agents').fetchall()]
        old_sessions = [dict(r) for r in con.execute('SELECT * FROM sessions').fetchall()]
        old_tasks = [dict(r) for r in con.execute('SELECT * FROM task_projection').fetchall()]
        old_events = [dict(r) for r in con.execute('SELECT * FROM event_projection').fetchall()]
        old_cursors = [dict(r) for r in con.execute('SELECT * FROM import_cursors').fetchall()]
        old_receipts = [dict(r) for r in con.execute('SELECT * FROM build_receipt_refs').fetchall()]

        # Deduplicate projects by common_dir_key conservatively (keep earliest, record conflicts).
        seen_common = {}
        project_conflicts = []
        for pr in old_projects:
            cdk = pr['common_dir_key']
            if cdk in seen_common:
                project_conflicts.append({'kept': seen_common[cdk], 'duplicate': pr['project_id'], 'common_dir_key': cdk})
            else:
                seen_common[cdk] = pr['project_id']

        if project_conflicts:
            return dict(
                status='BLOCKED_DUPLICATE_PROJECT_COMMON_DIR',
                schema_version=1,
                backup_path=str(backup_path),
                conflicts=project_conflicts,
            )

        schema_sql = SCHEMA_PATH.read_text(encoding='utf-8')
        # Prepare a fresh staging schema table rename strategy inside an atomic transaction.
        con.execute('PRAGMA foreign_keys = OFF')
        try:
            con.execute('BEGIN IMMEDIATE')
            try:
                for tbl in ('projects', 'worktrees', 'agents', 'sessions', 'task_projection',
                            'event_projection', 'import_cursors', 'build_receipt_refs'):
                    con.execute(f'DROP TABLE IF EXISTS {tbl}_v1_bak')
                    con.execute(f'ALTER TABLE {tbl} RENAME TO {tbl}_v1_bak')
                # Drop old indexes if names collide
                for idx in ('idx_events_proj_seq', 'idx_events_proj_task', 'idx_tasks_proj_state',
                            'idx_sessions_proj_task', 'idx_build_refs_proj_task'):
                    con.execute(f'DROP INDEX IF EXISTS {idx}')

                # Strip SQL line comments BEFORE splitting on ';' so semicolons in comments do not break DDL.
                cleaned_sql = '\n'.join(ln for ln in schema_sql.splitlines() if not ln.strip().startswith('--'))
                for stmt in cleaned_sql.split(';'):
                    s = stmt.strip()
                    if not s or s.upper().startswith('PRAGMA '):
                        continue
                    con.execute(s)

                for pr in old_projects:
                    con.execute(
                        'INSERT INTO projects(project_id, alias, common_dir_key, canonical_root, source_kind, created_at) '
                        'VALUES (?, ?, ?, ?, ?, ?)',
                        (pr['project_id'], pr.get('alias'), pr['common_dir_key'], pr['canonical_root'],
                         pr.get('source_kind') or 'operator_registered', pr['created_at']),
                    )

                wt_seen = set()
                wt_conflicts = []
                for wt in old_worktrees:
                    key = (wt['project_id'], wt['git_dir_key'])
                    if key in wt_seen:
                        wt_conflicts.append({'project_id': wt['project_id'], 'worktree_id': wt['worktree_id'],
                                             'git_dir_key': wt['git_dir_key']})
                        continue
                    wt_seen.add(key)
                    con.execute(
                        'INSERT INTO worktrees(project_id, worktree_id, canonical_root, branch, head_commit, '
                        'git_dir_key, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (wt['project_id'], wt['worktree_id'], wt['canonical_root'], wt.get('branch'),
                         wt.get('head_commit'), wt['git_dir_key'], wt.get('status') or 'ACTIVE', wt['observed_at']),
                    )
                if wt_conflicts:
                    raise RuntimeError(f'AMBIGUOUS_WORKTREE_DUPLICATE: {wt_conflicts}')

                cursor_map = {}
                source_map = {}

                def ensure_source(pid, sname, path_hint, kind_hint=None):
                    k = (pid, sname)
                    if k in source_map:
                        return source_map[k]
                    skind = kind_hint or _infer_kind(sname, path_hint)
                    sid = _legacy_source_id(pid, skind, sname, path_hint or sname)
                    amb = wt_counts.get(pid, 0) > 1 and sname in ('task_guard', 'dispatch_state', 'runtime_events')
                    sstatus = 'AMBIGUOUS_REIMPORT_REQUIRED' if amb else 'LEGACY_MIGRATED'
                    note = (
                        'multiple worktrees existed in v1 with shared default source_name; re-register and reimport authoritative files'
                        if amb else 'migrated from schema v1'
                    )
                    if amb:
                        ambiguous_sources.append({'project_id': pid, 'source_id': sid, 'source_name': sname})
                    con.execute(
                        'INSERT OR IGNORE INTO sources(source_id, project_id, worktree_id, source_kind, alias, '
                        'canonical_path, source_dev, source_inode, generation, host_instance_id, registered_by, '
                        'status, notes, created_at, updated_at) VALUES (?, ?, NULL, ?, ?, ?, NULL, ?, 1, NULL, ?, ?, ?, ?, ?)',
                        (sid, pid, skind, sname, path_hint or f'legacy://{pid}/{skind}/{sname}',
                         cursor_map.get(k, {}).get('source_inode'), 'migration_v1_to_v2',
                         sstatus, note, started_at, started_at),
                    )
                    source_map[k] = (sid, sstatus)
                    return sid, sstatus

                for cur in old_cursors:
                    k = (cur['project_id'], cur['source_name'])
                    cursor_map[k] = cur
                    sid, sstatus = ensure_source(cur['project_id'], cur['source_name'], cur['source_path'])
                    migrated_sources += 1
                    con.execute(
                        'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                        'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                        'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                        'conflict_flag, status, last_error, updated_at) '
                        'VALUES (?, ?, ?, ?, NULL, ?, 1, 0, 1, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)',
                        (cur['project_id'], sid, cur['source_name'], cur['source_path'], cur.get('source_inode'),
                         cur.get('byte_offset') or 0, cur.get('last_sha256'), cur.get('last_sha256'),
                         cur.get('imported_count') or 0, cur.get('error_count') or 0,
                         cur.get('partial_tail_bytes') or 0,
                         1 if sstatus == 'AMBIGUOUS_REIMPORT_REQUIRED' else 0,
                         'AMBIGUOUS_REIMPORT_REQUIRED' if sstatus == 'AMBIGUOUS_REIMPORT_REQUIRED' else cur.get('status') or 'OK',
                         cur.get('last_error'), cur['updated_at']),
                    )

                for ag in old_agents:
                    con.execute(
                        'INSERT INTO agents(project_id, agent_instance_id, alias, role, host_instance_id, '
                        'status, last_seen, source_id, source) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)',
                        (ag['project_id'], ag['agent_instance_id'], ag.get('alias'), ag['role'],
                         ag.get('host_instance_id'), ag.get('status') or 'UNKNOWN', ag.get('last_seen'),
                         ag.get('source') or 'projection'),
                    )

                for ss in old_sessions:
                    sid, sstatus = ensure_source(ss['project_id'], ss.get('source') or 'task_guard', None, 'task_guard')
                    con.execute(
                        'INSERT INTO sessions(project_id, source_id, session_id, host_instance_id, worktree_id, '
                        'agent_instance_id, role, parent_session_id, task_id, goal_id, status, row_state, '
                        'snapshot_generation, observed_at, source) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)',
                        (ss['project_id'], sid, ss['session_id'], ss.get('agent_instance_id'), ss.get('role'),
                         ss.get('parent_session_id'), ss.get('task_id'), ss.get('goal_id'),
                         ss.get('status') or 'UNKNOWN',
                         'AMBIGUOUS' if sstatus == 'AMBIGUOUS_REIMPORT_REQUIRED' else 'ACTIVE',
                         ss['observed_at'], ss.get('source') or 'legacy_task_guard'),
                    )

                for tk in old_tasks:
                    sid, sstatus = ensure_source(tk['project_id'], tk['source_name'], None)
                    con.execute(
                        'INSERT INTO task_projection(project_id, source_id, task_id, worktree_id, goal_id, '
                        'plan_version, owner_role, owner_session, delegated_by, state, dispatch_state, '
                        'row_state, snapshot_generation, rejections, total_rejections, source_name, '
                        'source_version, observed_at, payload_sha256) '
                        'VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)',
                        (tk['project_id'], sid, tk['task_id'], tk.get('goal_id'), tk.get('plan_version'),
                         tk.get('owner_role'), tk.get('owner_session'), tk.get('delegated_by'),
                         tk.get('state') or 'UNKNOWN', tk.get('dispatch_state'),
                         'AMBIGUOUS' if sstatus == 'AMBIGUOUS_REIMPORT_REQUIRED' else 'ACTIVE',
                         tk.get('rejections'), tk.get('total_rejections'), tk['source_name'],
                         tk.get('source_version'), tk['observed_at'], tk['payload_sha256']),
                    )

                for ev in old_events:
                    sid, _ = ensure_source(ev['project_id'], ev['source_name'], None, 'events')
                    con.execute(
                        'INSERT INTO event_projection(seq, project_id, source_id, event_id, event_id_origin, '
                        'source_name, source_generation, source_offset, kind, host_instance_id, session_id, '
                        'parent_session_id, child_session_id, role, task_id, goal_id, dispatch_id, event_at, '
                        'payload_sha256, summary_json, imported_at) '
                        'VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, NULL, ?, NULL, NULL, NULL, ?, NULL, NULL, ?, ?, ?, ?)',
                        (ev['seq'], ev['project_id'], sid, ev['event_id'], 'legacy_v1', ev['source_name'],
                         ev.get('source_offset'), ev['kind'], ev.get('session_id'), ev.get('task_id'),
                         ev.get('event_at'), ev['payload_sha256'], ev['summary_json'], ev['imported_at']),
                    )

                for rc in old_receipts:
                    sid, _ = ensure_source(rc['project_id'], 'build_receipt', f'legacy://{rc["project_id"]}/build_receipt',
                                           'build_receipt_root')
                    con.execute(
                        'INSERT INTO build_receipt_refs(project_id, source_id, receipt_id, task_id, commit_sha, '
                        'candidate_fingerprint, receipt_schema_version, revision, state_rank, execution_status, '
                        'candidate_status, evidence_status, acceptance_eligible, conflict_status, conflict_detail, '
                        'log_sha256, receipt_sha256, observed_at, updated_at) '
                        'VALUES (?, ?, ?, ?, ?, NULL, 1, 1, 0, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)',
                        (rc['project_id'], sid, rc['receipt_id'], rc['task_id'], rc.get('commit_sha'),
                         rc.get('execution_status'), rc.get('candidate_status'), rc.get('evidence_status'),
                         int(bool(rc.get('acceptance_eligible', 0))), rc.get('log_sha256'),
                         rc['receipt_sha256'], rc['observed_at'], rc['observed_at']),
                    )

                if _fault_after_copy:
                    raise RuntimeError('INJECTED_MIGRATION_CRASH')

                for tbl in ('projects', 'worktrees', 'agents', 'sessions', 'task_projection',
                            'event_projection', 'import_cursors', 'build_receipt_refs'):
                    con.execute(f'DROP TABLE {tbl}_v1_bak')

                fk_errs = con.execute('PRAGMA foreign_key_check').fetchall()
                require(not fk_errs, f'foreign_key_check failed after migration: {fk_errs}')
                finished_at = utc_now()
                detail = dict(
                    projects=len(old_projects),
                    worktrees=len(old_worktrees),
                    migrated_sources=migrated_sources,
                    ambiguous_sources=ambiguous_sources,
                    tasks=len(old_tasks),
                    events=len(old_events),
                    receipts=len(old_receipts),
                )
                con.execute(
                    'INSERT INTO migration_log(from_version, to_version, status, backup_path, detail_json, started_at, finished_at) '
                    'VALUES (1, ?, ?, ?, ?, ?, ?)',
                    (SCHEMA_VERSION, 'AMBIGUOUS_REIMPORT_REQUIRED' if ambiguous_sources else 'OK',
                     str(backup_path), json.dumps(detail, ensure_ascii=False), started_at, finished_at),
                )
                con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
                con.execute('COMMIT')
                return dict(
                    status='MIGRATED_WITH_AMBIGUITY' if ambiguous_sources else 'MIGRATED',
                    from_version=1,
                    schema_version=SCHEMA_VERSION,
                    backup_path=str(backup_path),
                    **detail,
                )
            except BaseException:
                if con.in_transaction:
                    con.execute('ROLLBACK')
                raise
        finally:
            con.execute('PRAGMA foreign_keys = ON')
    finally:
        con.close()


_V5_ADDITIVE_COLUMNS = (
    ('agents', 'mode', "TEXT NOT NULL DEFAULT 'execution'"),
    ('agents', 'model', 'TEXT'),
    ('agents', 'worktree_id', 'TEXT'),
    ('agents', 'heartbeat_at', 'TEXT'),
    ('agents', 'read_only', 'INTEGER NOT NULL DEFAULT 0'),
    ('coord_tasks', 'candidate_ref', 'TEXT'),
    ('coord_tasks', 'verification_ref', 'TEXT'),
    ('coord_tasks', 'verification_kind', 'TEXT'),
    ('coord_tasks', 'verification_digest', 'TEXT'),
    ('coord_tasks', 'verified_by', 'TEXT'),
    ('decision_refs', 'trust_status', "TEXT NOT NULL DEFAULT 'VERIFIED_HUMAN'"),
    ('decision_refs', 'approver', 'TEXT'),
    ('decision_refs', 'principal', 'TEXT'),
    ('decision_refs', 'decision_summary', 'TEXT'),
    ('decision_refs', 'evidence_refs_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('review_requests', 'attempt_no', 'INTEGER NOT NULL DEFAULT 0'),
    ('review_requests', 'plan_revision', 'INTEGER NOT NULL DEFAULT 1'),
    ('review_requests', 'idempotency_key', 'TEXT'),
    ('review_requests', 'child_sessions_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('review_requests', 'participants_json', "TEXT NOT NULL DEFAULT '[]'"),
    ('mailbox_messages', 'parent_message_id', 'TEXT'),
    ('mailbox_messages', 'correlation_id', 'TEXT'),
    ('mailbox_messages', 'topic', 'TEXT'),
    ('mailbox_messages', 'scope_level', 'TEXT'),
    ('mailbox_messages', 'scope_ref', 'TEXT'),
    ('mailbox_messages', 'severity', 'TEXT'),
    ('mailbox_messages', 'visibility', "TEXT NOT NULL DEFAULT 'direct'"),
    ('mailbox_messages', 'goal_id', 'TEXT'),
    ('mailbox_messages', 'task_id', 'TEXT'),
    ('mailbox_recipients', 'handling_status', "TEXT NOT NULL DEFAULT 'PENDING'"),
    ('mailbox_recipients', 'handled_at', 'TEXT'),
    ('mailbox_recipients', 'response_message_id', 'TEXT'),
    # v1.6 Schema v6 additive columns (identity, verifier independence, delegated decision policy, member mailbox CAS)
    ('agents', 'role_revision', 'INTEGER NOT NULL DEFAULT 0'),
    ('agents', 'role_status', "TEXT NOT NULL DEFAULT 'PENDING'"),
    ('agents', 'role_provenance_json', "TEXT NOT NULL DEFAULT '{}'"),
    ('agents', 'activation_epoch', 'INTEGER NOT NULL DEFAULT 1'),
    ('agents', 'member_id', 'TEXT'),
    ('agents', 'source_namespace', "TEXT NOT NULL DEFAULT 'default'"),
    ('coord_tasks', 'author_session', 'TEXT'),
    ('coord_tasks', 'author_member_id', 'TEXT'),
    ('decision_refs', 'proof_kind', "TEXT NOT NULL DEFAULT 'VERIFIED_HUMAN'"),
    ('decision_refs', 'policy_id', 'TEXT'),
    ('decision_refs', 'policy_revision', 'INTEGER'),
    ('decision_refs', 'policy_digest', 'TEXT'),
    ('decision_refs', 'decider_session', 'TEXT'),
    ('decision_refs', 'decider_role', 'TEXT'),
    ('decision_refs', 'decider_role_revision', 'INTEGER'),
    ('mailbox_recipients', 'recipient_kind', "TEXT NOT NULL DEFAULT 'session'"),
    ('mailbox_recipients', 'handler_session', 'TEXT'),
    ('mailbox_recipients', 'handler_epoch', 'INTEGER NOT NULL DEFAULT 0'),
    # v1.6.3 Schema v7 additive columns
    ('decision_refs', 'proposal_id', 'TEXT'),
)


def _migrate_additive_to_latest(con, p, *, from_ver, backup_dir=None):
    """Additive backup-first forward migration from schema v2/v3/v4 -> latest (v5)."""
    backup_path = _backup_db(p, backup_dir=backup_dir)
    started_at = utc_now()
    schema_sql = SCHEMA_PATH.read_text(encoding='utf-8')
    cleaned_sql = '\n'.join(ln for ln in schema_sql.splitlines() if not ln.strip().startswith('--'))
    con.execute('BEGIN IMMEDIATE')
    try:
        # 1. Create any new tables first (before adding columns/indexes that depend on them).
        stmts = [s.strip() for s in cleaned_sql.split(';') if s.strip() and not s.strip().upper().startswith('PRAGMA ')]
        for s in stmts:
            if s.upper().startswith('CREATE TABLE'):
                con.execute(s)
        # 2. Add v5 additive columns idempotently.
        added_cols = []
        for tbl, col, ddl in _V5_ADDITIVE_COLUMNS:
            existing_cols = {r[1] for r in con.execute(f'PRAGMA table_info({tbl})').fetchall()}
            if col not in existing_cols:
                con.execute(f'ALTER TABLE {tbl} ADD COLUMN {col} {ddl}')
                added_cols.append(f'{tbl}.{col}')
        # 3. Create any new indexes.
        for s in stmts:
            if not s.upper().startswith('CREATE TABLE'):
                con.execute(s)
        # 4. Quarantine pre-v5 APPROVED decision_refs rows as QUARANTINED_UNVERIFIED until re-verified (A2).
        quarantined = 0
        if from_ver < 5:
            cur = con.execute(
                "UPDATE decision_refs SET trust_status='QUARANTINED_UNVERIFIED' "
                "WHERE status='APPROVED' AND trust_status='VERIFIED_HUMAN'"
            )
            quarantined = cur.rowcount
        fk_errs = con.execute('PRAGMA foreign_key_check').fetchall()
        require(not fk_errs, f'foreign_key_check failed after v{from_ver}->v{SCHEMA_VERSION} migration: {fk_errs}')
        finished_at = utc_now()
        con.execute(
            'INSERT INTO migration_log(from_version, to_version, status, backup_path, detail_json, started_at, finished_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (from_ver, SCHEMA_VERSION, 'OK', str(backup_path),
             json.dumps({'additive': True, 'added_columns': added_cols, 'quarantined_legacy_decisions': quarantined}),
             started_at, finished_at),
        )
        con.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        con.execute('COMMIT')
        return dict(
            status='MIGRATED',
            from_version=from_ver,
            schema_version=SCHEMA_VERSION,
            backup_path=str(backup_path),
            added_columns=added_cols,
            quarantined_legacy_decisions=quarantined,
        )
    except BaseException:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise
