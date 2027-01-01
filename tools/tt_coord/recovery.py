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


def approve_recovery_request(home, project_id, recovery_id, *, approval_file=None,
                             approval_ref=None, approver=None, authorization=None,
                             workspace=None, new_session_id=None, strategy=None):
    """Approve a durable WAIT_APPROVAL recovery request with a trusted operator receipt (CL-03 / H2).

    STRICT INVARIANTS:
      - Approval NEVER accepts bare free strings without a verified operator `approval_file` + `authorization`.
      - Approval ONLY transitions `WAIT_APPROVAL -> APPROVED` (NEVER directly `EXECUTED`!).
        Passing `new_session_id` to `approve_recovery_request` is forbidden; actual execution must go
        through `execute_approved_recovery` with a verified Recovery Bridge receipt.
    """
    from pathlib import Path
    from goal_loop_v2.review_records import verify_recovery_approval_receipt

    pid = stable_id(project_id, 'project_id')
    rid = stable_id(recovery_id, 'recovery_id')
    require(new_session_id is None,
            'APPROVAL_IS_NOT_EXECUTION: approve_recovery_request cannot mark EXECUTED or bind new_session_id; '
            'use execute_approved_recovery with a verified Recovery Bridge receipt')
    require(isinstance(approval_file, str) and approval_file.strip(),
            'UNVERIFIED_RECOVERY_APPROVAL: trusted operator approval_file and authorization are required')
    now = utc_now()

    # Pre-read request & project root outside write tx so file/authorization verification never holds DB lock.
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        row = con_ro.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
        require(row is not None, f'unknown recovery_id: {rid}')
        require(row['project_id'] == pid, 'recovery_id belongs to a different project')
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
        verified = verify_recovery_approval_receipt(
            approval_file=approval_file.strip(),
            expected_project=pid,
            expected_recovery_id=rid,
            expected_session_id=row['session_id'],
            expected_owner_epoch=int(row['owner_epoch']),
            expected_task_id=row['task_id'],
            expected_goal_id=row['goal_id'],
            expected_strategy=strategy,
            authorization=authorization,
            workspace=eff_ws,
        )
        if approval_ref is not None:
            require(approval_ref.strip() == verified['approval_ref'],
                    'UNVERIFIED_RECOVERY_APPROVAL: approval_ref mismatch against receipt')
        if approver is not None:
            require(approver.strip() == verified['approver'],
                    'UNVERIFIED_RECOVERY_APPROVAL: approver mismatch against receipt')
    finally:
        con_ro.close()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            cur_row = c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
            require(cur_row is not None, f'unknown recovery_id: {rid}')
            require(cur_row['project_id'] == pid, 'recovery_id belongs to a different project')
            if cur_row['status'] in ('APPROVED', 'EXECUTED') and cur_row['approval_ref'] == verified['approval_ref']:
                return dict(status='IDEMPOTENT_REPLAY', recovery=dict(cur_row), schema_version=SCHEMA_VERSION)
            require(cur_row['status'] == 'WAIT_APPROVAL',
                    f"cannot approve recovery request in status={cur_row['status']}")
            ev = json.loads(cur_row['evidence_json'] or '{}')
            ev['approval_verification'] = {
                'trust_status': verified['trust_status'],
                'approval_digest': verified['approval_digest'],
                'authority_path': verified['authority_path'],
                'approved_at': now,
            }
            updated = c.execute(
                "UPDATE recovery_requests SET status='APPROVED', approval_ref=?, approver=?, "
                "strategy=?, evidence_json=?, reason='operator_approved_awaiting_bridge_execution', updated_at=? "
                "WHERE recovery_id=? AND status='WAIT_APPROVAL'",
                (verified['approval_ref'], verified['approver'], verified['strategy'],
                 json.dumps(ev, ensure_ascii=False, sort_keys=True), now, rid),
            )
            require(updated.rowcount == 1, 'CAS_CONFLICT: recovery request status changed concurrently')
            out = dict(c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone())
            return dict(status='APPROVED', recovery=out, verification=verified, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def execute_approved_recovery(home, project_id, recovery_id, *, execution_receipt,
                              authorization=None, workspace=None):
    """Transition an APPROVED recovery request to EXECUTED ONLY with verified host/bridge proof (CL-03 / H2).

    `execution_receipt` must be a canonical protected JSON file (inside operator-controlled recovery/approval dir
    outside workspace) proving:
      - `receipt_type == 'recovery_bridge_execution'`
      - `project_id`, `recovery_id`, `old_session_id`, `old_owner_epoch` match
      - `bridge_verified is True`, `old_writer_stopped is True`, `fencing_enforced is True`
      - non-empty `host_receipt_id`, distinct `new_session_id`, and `new_owner_epoch > old_owner_epoch`
    If `task_id` exists in `coord_tasks`, atomically binds `new_session_id` + `new_owner_epoch` via CAS!
    """
    import hashlib
    import os
    from pathlib import Path
    import stat
    from goal_loop_v2.review_records import AUTHORIZATION_ENV, _MAX_ITEM, _TRUSTED_UIDS, _protected_json, _protected_path, _scope_config

    pid = stable_id(project_id, 'project_id')
    rid = stable_id(recovery_id, 'recovery_id')
    require(isinstance(execution_receipt, str) and execution_receipt.strip(),
            'UNVERIFIED_RECOVERY_EXECUTION: execution_receipt file path required')
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    require(isinstance(auth_path, str) and auth_path.strip(),
            'UNVERIFIED_RECOVERY_EXECUTION: trusted operator authorization required')
    now = utc_now()

    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        row = con_ro.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
        require(row is not None, f'unknown recovery_id: {rid}')
        require(row['project_id'] == pid, 'recovery_id belongs to a different project')
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    ws, _, config = _scope_config(eff_ws, auth_path)
    require(config['scope']['project'] == pid, 'CROSS_PROJECT_EXECUTION_RECEIPT')
    exec_dir_raw = config.get('recovery_dir') or config.get('approval_dir')
    require(isinstance(exec_dir_raw, str) and exec_dir_raw.strip(),
            'UNVERIFIED_RECOVERY_EXECUTION: authorization missing recovery_dir/approval_dir')
    exec_dir = _protected_path(exec_dir_raw, ws)
    ed_info = exec_dir.stat()
    require(stat.S_ISDIR(ed_info.st_mode) and ed_info.st_uid in _TRUSTED_UIDS and not ed_info.st_mode & 0o022,
            'UNVERIFIED_RECOVERY_EXECUTION: recovery_dir is not operator-controlled')

    rec_path = _protected_path(execution_receipt.strip(), ws)
    require(rec_path.parent == exec_dir,
            'UNVERIFIED_RECOVERY_EXECUTION: execution receipt resides outside operator-controlled directory')
    doc = _protected_json(rec_path, _MAX_ITEM)
    digest = hashlib.sha256(rec_path.read_bytes()).hexdigest()

    require(doc.get('receipt_type') == 'recovery_bridge_execution',
            'UNVERIFIED_RECOVERY_EXECUTION: receipt_type must be recovery_bridge_execution')
    require(doc.get('project_id') == pid and doc.get('recovery_id') == rid,
            'UNVERIFIED_RECOVERY_EXECUTION: receipt project/recovery mismatch')
    require(doc.get('old_session_id') == row['session_id'],
            'UNVERIFIED_RECOVERY_EXECUTION: old_session_id mismatch')
    require(doc.get('bridge_verified') is True, 'RECOVERY_BRIDGE_NOT_VERIFIED')
    require(doc.get('old_writer_stopped') is True, 'OLD_WRITER_STILL_ACTIVE: cannot execute recovery while old writer is active')
    require(doc.get('fencing_enforced') is True, 'FENCING_NOT_ENFORCED: ownership fencing proof required')
    host_receipt_id = doc.get('host_receipt_id')
    require(isinstance(host_receipt_id, str) and host_receipt_id.strip(),
            'UNVERIFIED_RECOVERY_EXECUTION: missing host_receipt_id')
    new_sid = stable_id(doc.get('new_session_id'), 'new_session_id')
    require(new_sid != row['session_id'], 'UNVERIFIED_RECOVERY_EXECUTION: new_session_id must differ from old session')
    new_epoch = doc.get('new_owner_epoch')
    pre_ev = json.loads(row['evidence_json'] or '{}')
    if (row['status'] == 'EXECUTED' and row['new_session_id'] == new_sid
            and (pre_ev.get('execution_proof') or {}).get('digest') == digest):
        return dict(status='IDEMPOTENT_REPLAY', recovery=dict(row), schema_version=SCHEMA_VERSION)
    require(type(new_epoch) is int and new_epoch > int(row['owner_epoch']),
            f"UNVERIFIED_RECOVERY_EXECUTION: new_owner_epoch ({new_epoch!r}) must be > {row['owner_epoch']}")

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            cur_row = c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone()
            require(cur_row is not None, f'unknown recovery_id: {rid}')
            require(cur_row['project_id'] == pid, 'recovery_id belongs to a different project')
            ev = json.loads(cur_row['evidence_json'] or '{}')
            if (cur_row['status'] == 'EXECUTED' and cur_row['new_session_id'] == new_sid
                    and (ev.get('execution_proof') or {}).get('digest') == digest):
                return dict(status='IDEMPOTENT_REPLAY', recovery=dict(cur_row), schema_version=SCHEMA_VERSION)
            require(cur_row['status'] == 'APPROVED',
                    f"RECOVERY_NOT_APPROVED: cannot execute recovery in status={cur_row['status']}")

            # If bound to a coord_task, atomically fence & advance owner_epoch + owner_session via CAS!
            task_bound = False
            if cur_row['task_id']:
                trow = c.execute(
                    'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?',
                    (pid, cur_row['task_id']),
                ).fetchone()
                if trow is not None:
                    require(int(trow['owner_epoch']) == int(cur_row['owner_epoch']),
                            'OWNER_EPOCH_MISMATCH: task owner_epoch changed before recovery execution')
                    t_upd = c.execute(
                        'UPDATE coord_tasks SET owner_session=?, owner_epoch=?, updated_at=? '
                        'WHERE project_id=? AND task_id=? AND owner_epoch=?',
                        (new_sid, new_epoch, now, pid, cur_row['task_id'], int(cur_row['owner_epoch'])),
                    )
                    require(t_upd.rowcount == 1, 'CAS_CONFLICT: coord_task changed during recovery execution')
                    c.execute(
                        "UPDATE write_intents SET owner_session=?, updated_at=? "
                        "WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                        (new_sid, now, pid, cur_row['task_id']),
                    )
                    task_bound = True

            ev['execution_proof'] = {
                'digest': digest,
                'host_receipt_id': host_receipt_id.strip(),
                'old_writer_stopped': True,
                'fencing_enforced': True,
                'new_session_id': new_sid,
                'old_owner_epoch': int(cur_row['owner_epoch']),
                'new_owner_epoch': new_epoch,
                'task_bound': task_bound,
                'executed_at': now,
            }
            upd = c.execute(
                "UPDATE recovery_requests SET status='EXECUTED', new_session_id=?, owner_epoch=?, "
                "evidence_json=?, reason='verified_bridge_executed', updated_at=? "
                "WHERE recovery_id=? AND status='APPROVED'",
                (new_sid, new_epoch, json.dumps(ev, ensure_ascii=False, sort_keys=True), now, rid),
            )
            require(upd.rowcount == 1, 'CAS_CONFLICT: recovery request status changed concurrently')
            out = dict(c.execute('SELECT * FROM recovery_requests WHERE recovery_id=?', (rid,)).fetchone())
            return dict(status='EXECUTED', recovery=out, task_bound=task_bound, schema_version=SCHEMA_VERSION)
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
