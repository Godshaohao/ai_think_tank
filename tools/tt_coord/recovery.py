"""E2: Durable Manual & Auto Recovery Request Ledger (`recovery_requests` table).

Reuses the existing recovery bridge/ledger concepts without creating a second recovery engine:
  - `manual` mode persists a durable `WAIT_APPROVAL` request with original session, dispatch, owner_epoch,
    failure category, and evidence; NEVER executes recovery until trusted operator approval.
  - `auto` mode fails closed (`BLOCKED`) unless BOTH active ownership fencing (`ownershipMode=='enforce'`)
    AND a verified recovery bridge AND old-writer quiescence proof are present.
  - Approving/rejecting is idempotent; rejecting NEVER forcibly releases unrelated tasks' ownership.
"""
from __future__ import annotations

import json
import uuid

from tt_build.project import require
from .store import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    sanitize_untrusted_text,
    stable_id,
    utc_now,
    write_tx,
)

VALID_RECOVERY_STATUSES = ('WAIT_APPROVAL', 'APPROVED', 'REJECTED', 'EXECUTED', 'BLOCKED', 'EXPIRED')


def create_recovery_request(home, project_id, *, session_id, failure_category,
                            recovery_mode='manual', goal_id=None, task_id=None,
                            dispatch_id=None, owner_epoch=0, worktree_id=None,
                            evidence=None, strategy=None, recovery_id=None,
                            ownership_enforced=False, bridge_verified=False,
                            old_writer_stopped=False):
    """Persist a durable recovery request (manual -> WAIT_APPROVAL; auto without fencing/bridge -> BLOCKED)."""
    pid = stable_id(project_id, 'project_id')
    sid = stable_id(session_id, 'session_id')
    require(recovery_mode in ('off', 'observe', 'manual', 'auto'), f'invalid recovery_mode: {recovery_mode}')
    require(isinstance(failure_category, str) and failure_category.strip(), 'failure_category required')
    rid = stable_id(recovery_id, 'recovery_id') if recovery_id else f'rec-{uuid.uuid4().hex[:12]}'
    now = utc_now()

    if recovery_mode == 'observe' or recovery_mode == 'off':
        return dict(
            status='NO_ACTION', recovery_mode=recovery_mode, project_id=pid,
            session_id=sid, schema_version=SCHEMA_VERSION,
        )

    init_status = 'WAIT_APPROVAL'
    reason = 'awaiting_trusted_human_approval'
    if recovery_mode == 'auto':
        if not ownership_enforced:
            init_status, reason = 'BLOCKED', 'AUTO_RECOVERY_MISSING_OWNERSHIP_ENFORCE_FENCING'
        elif not bridge_verified:
            init_status, reason = 'BLOCKED', 'AUTO_RECOVERY_MISSING_VERIFIED_BRIDGE'
        elif not old_writer_stopped:
            init_status, reason = 'BLOCKED', 'AUTO_RECOVERY_OLD_WRITER_NOT_PROVEN_STOPPED'
        else:
            init_status, reason = 'APPROVED', 'auto_verified_fencing_and_quiescence'

    ev_json = json.dumps(evidence if isinstance(evidence, dict) else {'detail': sanitize_untrusted_text(evidence, 512)},
                         ensure_ascii=False, sort_keys=True)

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
            if ex is not None:
                require(ex['project_id'] == pid, 'CROSS_PROJECT_RECOVERY_ID')
                return dict(status='IDEMPOTENT_REPLAY', recovery=dict(ex), schema_version=SCHEMA_VERSION)
            c.execute(
                'INSERT INTO recovery_requests(recovery_id, project_id, goal_id, task_id, session_id, '
                'dispatch_id, owner_epoch, worktree_id, recovery_mode, failure_category, evidence_json, '
                'status, strategy, reason, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (rid, pid, goal_id, task_id, sid, dispatch_id, int(owner_epoch), worktree_id,
                 recovery_mode, failure_category.strip(), ev_json, init_status,
                 strategy or 'new_session_inherit_task', reason, now, now),
            )
            row = dict(c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone())
            return dict(status=init_status, recovery=row, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def approve_recovery_request(home, project_id, recovery_id, *, approval_ref, approver,
                             new_session_id=None, strategy=None):
    """Approve a durable WAIT_APPROVAL recovery request with explicit trusted operator approval_ref (E2)."""
    pid = stable_id(project_id, 'project_id')
    rid = stable_id(recovery_id, 'recovery_id')
    require(isinstance(approval_ref, str) and approval_ref.strip(), 'approval_ref required')
    require(isinstance(approver, str) and approver.strip(), 'approver required')
    new_sid = stable_id(new_session_id, 'new_session_id') if new_session_id else None
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
            require(row is not None, f'unknown recovery_id: {rid}')
            require(row['project_id'] == pid, 'recovery_id belongs to a different project')
            if row['status'] in ('APPROVED', 'EXECUTED') and row['approval_ref'] == approval_ref.strip():
                return dict(status='IDEMPOTENT_REPLAY', recovery=dict(row), schema_version=SCHEMA_VERSION)
            require(row['status'] == 'WAIT_APPROVAL',
                    f"cannot approve recovery request in status={row['status']}")
            next_st = 'EXECUTED' if new_sid else 'APPROVED'
            c.execute(
                'UPDATE recovery_requests SET status=?, approval_ref=?, approver=?, '
                'new_session_id=COALESCE(?, new_session_id), strategy=COALESCE(?, strategy), '
                'reason=?, updated_at=? WHERE recovery_id=? AND status=?',
                (next_st, approval_ref.strip(), approver.strip(), new_sid, strategy,
                 'operator_approved', now, rid, 'WAIT_APPROVAL'),
            )
            out = dict(c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone())
            return dict(status=next_st, recovery=out, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def reject_recovery_request(home, project_id, recovery_id, *, approver, reason):
    """Reject a pending recovery request without altering any other task's ownership (E2)."""
    pid = stable_id(project_id, 'project_id')
    rid = stable_id(recovery_id, 'recovery_id')
    require(isinstance(approver, str) and approver.strip(), 'approver required')
    require(isinstance(reason, str) and reason.strip(), 'reason required')
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
            require(row is not None, f'unknown recovery_id: {rid}')
            require(row['project_id'] == pid, 'recovery_id belongs to a different project')
            if row['status'] == 'REJECTED':
                return dict(status='IDEMPOTENT_REPLAY', recovery=dict(row), schema_version=SCHEMA_VERSION)
            require(row['status'] == 'WAIT_APPROVAL', f"cannot reject recovery request in status={row['status']}")
            c.execute(
                "UPDATE recovery_requests SET status='REJECTED', approver=?, reason=?, updated_at=? "
                "WHERE recovery_id=? AND status='WAIT_APPROVAL'",
                (approver.strip(), sanitize_untrusted_text(reason, 256), now, rid),
            )
            out = dict(c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone())
            return dict(status='REJECTED', recovery=out, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def list_recovery_requests(home, project_id, *, status=None, limit=DEFAULT_PAGE_LIMIT):
    pid = stable_id(project_id, 'project_id')
    lim = max(1, min(MAX_PAGE_LIMIT, int(limit)))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if status:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM recovery_requests WHERE project_id=? AND status=? ORDER BY updated_at DESC LIMIT ?',
                (pid, status, lim),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM recovery_requests WHERE project_id=? ORDER BY updated_at DESC LIMIT ?',
                (pid, lim),
            ).fetchall()]
        return dict(status='OK', project_id=pid, requests=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()
