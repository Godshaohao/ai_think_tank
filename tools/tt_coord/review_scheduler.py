"""G1 deterministic review scheduler (reuses Goal V2 review_gate semantics; no second Goal state machine).

Defaults:
  - mode = 'observe' (records DUE / NOT_DISPATCHED; never spawns model reviews implicitly).
  - interval_active_minutes = 45, min_interval_minutes = 20 (cooldown applies ONLY to PERIODIC).
  - max_inflight_per_scope = 1 (scoped per scope_key, NOT a global project lock).
  - skip_when_unchanged = True (for PERIODIC only; MANUAL/critical triggers are never swallowed).
  - wake_idle_host = False.
  - Injectable clock (`now_iso`) for deterministic fake-clock & restart/clock-jump testing.
  - SQLite UNIQUE(work_key) deduplicates concurrent ticks across multiple processes.
"""
import datetime
import hashlib
import json
import sqlite3
import uuid

from tt_build.project import require
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    stable_id,
    utc_now,
    write_tx,
)

TRIGGER_TYPES = ('PERIODIC', 'MILESTONE', 'FAILURE', 'AC_REWORK', 'OBJECTION', 'CONFLICT', 'HUMAN_CORRECTION', 'MANUAL')
CRITICAL_TRIGGERS = ('MILESTONE', 'FAILURE', 'AC_REWORK', 'OBJECTION', 'CONFLICT', 'HUMAN_CORRECTION', 'MANUAL')
INFLIGHT_STATUSES = ('DUE', 'INTENT', 'RESULT_UNKNOWN')

DEFAULT_CONFIG = {
    'enabled': True,
    'mode': 'observe',
    'interval_active_minutes': 45,
    'min_interval_minutes': 20,
    'max_inflight_per_scope': 1,
    'skip_when_unchanged': True,
    'wake_idle_host': False,
}


def _parse_iso(raw):
    if raw is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(raw, datetime.datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=datetime.timezone.utc)
    s = str(raw).strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    dt = datetime.datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def _work_key(project_id, scope_key, trigger_type, evidence_digest, issue_id):
    canonical = json.dumps(
        [project_id, scope_key, trigger_type, evidence_digest or '', issue_id or ''],
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _normalize_cfg(config=None):
    cfg = dict(DEFAULT_CONFIG)
    if config:
        cfg.update(config)
    require(cfg['mode'] in ('observe', 'enforce'), f"invalid review mode: {cfg['mode']}")
    require(int(cfg['interval_active_minutes']) >= 1, 'interval_active_minutes must be >= 1')
    require(int(cfg['min_interval_minutes']) >= 0, 'min_interval_minutes must be >= 0')
    require(int(cfg['max_inflight_per_scope']) >= 1, 'max_inflight_per_scope must be >= 1')
    return cfg


def review_tick(home, project_id, scope_key, *, trigger_type='PERIODIC', evidence_digest=None,
                candidate_ref=None, issue_id=None, active_delta_seconds=0, now_iso=None,
                claimed_by='scheduler', config=None, bridge_verified=False):
    """Evaluate a deterministic review trigger and atomically claim at most one review request."""
    pid = stable_id(project_id, 'project_id')
    skey = stable_id(scope_key, 'scope_key')
    require(trigger_type in TRIGGER_TYPES, f'invalid trigger_type: {trigger_type}')
    cfg = _normalize_cfg(config)
    now_dt = _parse_iso(now_iso)
    now = now_dt.isoformat()
    mode = cfg['mode']
    # Never silently claim enforce dispatch unless caller attests a verified host bridge.
    eff_status = 'INTENT' if (mode == 'enforce' and bridge_verified) else 'NOT_DISPATCHED'

    if not cfg['enabled']:
        return dict(status='DISABLED', project_id=pid, scope_key=skey, schema_version=SCHEMA_VERSION)

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')

            st = c.execute(
                'SELECT * FROM review_scheduler_state WHERE project_id=? AND scope_key=?',
                (pid, skey),
            ).fetchone()
            last_tick_dt = _parse_iso(st['last_tick_at']) if (st and st['last_tick_at']) else None
            last_rev_dt = _parse_iso(st['last_review_at']) if (st and st['last_review_at']) else None
            last_digest = st['last_evidence_digest'] if st else None
            accum_s = int(st['active_seconds_accum']) if st else 0

            # Clock jump backward guard (REV-01): never fire spurious reviews or go negative.
            if last_tick_dt is not None and now_dt < last_tick_dt:
                return dict(
                    status='CLOCK_JUMP_IGNORED',
                    project_id=pid, scope_key=skey, trigger_type=trigger_type,
                    now=now, last_tick_at=st['last_tick_at'], schema_version=SCHEMA_VERSION,
                )

            if active_delta_seconds > 0:
                accum_s += int(active_delta_seconds)

            def save_state(new_last_rev=None, new_accum=None, new_digest=None):
                lr = new_last_rev if new_last_rev is not None else (st['last_review_at'] if st else None)
                ac = new_accum if new_accum is not None else accum_s
                dg = new_digest if new_digest is not None else last_digest
                c.execute(
                    'INSERT INTO review_scheduler_state(project_id, scope_key, last_tick_at, last_review_at, '
                    'last_evidence_digest, active_seconds_accum, last_activity_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, scope_key) DO UPDATE SET '
                    'last_tick_at=excluded.last_tick_at, last_review_at=excluded.last_review_at, '
                    'last_evidence_digest=excluded.last_evidence_digest, '
                    'active_seconds_accum=excluded.active_seconds_accum, '
                    'last_activity_at=excluded.last_activity_at',
                    (pid, skey, now, lr, dg, ac, now if active_delta_seconds > 0 else (st['last_activity_at'] if st else None)),
                )

            if trigger_type == 'PERIODIC':
                interval_s = int(cfg['interval_active_minutes']) * 60
                cooldown_s = int(cfg['min_interval_minutes']) * 60
                # Cooldown check (only for PERIODIC; critical events bypass cooldown!)
                if last_rev_dt is not None and (now_dt - last_rev_dt).total_seconds() < cooldown_s:
                    save_state(new_accum=accum_s)
                    return dict(status='COOLDOWN', project_id=pid, scope_key=skey,
                                trigger_type=trigger_type, active_seconds_accum=accum_s,
                                schema_version=SCHEMA_VERSION)
                # Not yet due by active time
                if accum_s < interval_s:
                    save_state(new_accum=accum_s)
                    return dict(status='NOT_DUE', project_id=pid, scope_key=skey,
                                trigger_type=trigger_type, active_seconds_accum=accum_s,
                                required_seconds=interval_s, schema_version=SCHEMA_VERSION)
                # Skip when unchanged (no wasted model spend!)
                if cfg['skip_when_unchanged'] and evidence_digest and last_digest and evidence_digest == last_digest:
                    save_state(new_accum=0)
                    return dict(status='SKIPPED_UNCHANGED', project_id=pid, scope_key=skey,
                                trigger_type=trigger_type, evidence_digest=evidence_digest,
                                schema_version=SCHEMA_VERSION)

            # Work key deduplication (REV-03): exact same semantic issue returns existing review_id.
            wk = _work_key(pid, skey, trigger_type, evidence_digest, issue_id)
            existing_wk = c.execute('SELECT * FROM review_requests WHERE work_key=?', (wk,)).fetchone()
            if existing_wk is not None:
                return dict(
                    status='DEDUPED',
                    project_id=pid, scope_key=skey,
                    review_id=existing_wk['review_id'],
                    request_status=existing_wk['status'],
                    trigger_type=existing_wk['trigger_type'],
                    mode=existing_wk['mode'],
                    schema_version=SCHEMA_VERSION,
                )

            # Per-scope in-flight bound (never a project-wide global lock!)
            ph = ','.join('?' for _ in INFLIGHT_STATUSES)
            inflight_cnt = c.execute(
                f'SELECT COUNT(*) FROM review_requests WHERE project_id=? AND scope_key=? AND status IN ({ph})',
                (pid, skey, *INFLIGHT_STATUSES),
            ).fetchone()[0]
            if inflight_cnt >= int(cfg['max_inflight_per_scope']):
                return dict(
                    status='INFLIGHT_LIMIT',
                    project_id=pid, scope_key=skey, trigger_type=trigger_type,
                    inflight=inflight_cnt, max_inflight_per_scope=int(cfg['max_inflight_per_scope']),
                    schema_version=SCHEMA_VERSION,
                )

            # Emit at most ONE review request (restart/long-idle never bursts dozens of missed slots!).
            rev_id = f'rev-{uuid.uuid4().hex[:12]}'
            slot_key = f"{now_dt.strftime('%Y%m%dT%H%M')}" if trigger_type == 'PERIODIC' else trigger_type
            detail = {
                'issue_id': issue_id,
                'bridge_verified': bool(bridge_verified),
                'wake_idle_host': False,
                'note': 'observe mode: recorded without spawning model' if eff_status == 'NOT_DISPATCHED' else 'intent recorded for verified bridge',
            }
            try:
                c.execute(
                    'INSERT INTO review_requests(review_id, project_id, scope_key, work_key, trigger_type, '
                    'evidence_digest, candidate_ref, mode, status, disposition, claimed_by, lease_epoch, '
                    'slot_key, detail_json, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, ?, ?, ?, ?)',
                    (rev_id, pid, skey, wk, trigger_type, evidence_digest, candidate_ref,
                     mode, eff_status, claimed_by, slot_key, json.dumps(detail), now, now),
                )
            except sqlite3.IntegrityError:
                ex = c.execute('SELECT * FROM review_requests WHERE work_key=?', (wk,)).fetchone()
                return dict(status='DEDUPED', project_id=pid, scope_key=skey,
                            review_id=ex['review_id'], request_status=ex['status'],
                            schema_version=SCHEMA_VERSION)

            # Reset accumulated active seconds to 0 (single slot per gap, never burst-replay).
            save_state(new_last_rev=now, new_accum=0, new_digest=evidence_digest)
            return dict(
                status='CREATED',
                project_id=pid, scope_key=skey,
                review_id=rev_id,
                request_status=eff_status,
                trigger_type=trigger_type,
                mode=mode,
                evidence_digest=evidence_digest,
                candidate_ref=candidate_ref,
                claimed_by=claimed_by,
                lease_epoch=1,
                schema_version=SCHEMA_VERSION,
            )

        return write_tx(con, op)
    finally:
        con.close()


def reconcile_review(home, review_id, *, host_state, detail=None, disposition=None,
                     child_sessions=None, participants=None, intent=None, detail_extra=None, now_iso=None):
    """Reconcile an existing review request without re-dispatching unknown work (REV-04 / A3 / G1)."""
    rid = stable_id(review_id, 'review_id')
    require(
        host_state in ('COMPLETED', 'RESULT_UNKNOWN', 'SUPERSEDED', 'DEFERRED',
                       'PREPARED', 'STARTED', 'EXECUTING', 'EXISTS', 'VERIFIED_NOT_CREATED'),
        f'invalid host_state: {host_state}',
    )
    now = _parse_iso(now_iso).isoformat()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM review_requests WHERE review_id=?', (rid,)).fetchone()
            require(row is not None, f'unknown review_id: {rid}')
            if row['status'] == 'COMPLETED':
                return dict(status='ALREADY_COMPLETED', review_id=rid,
                            request_status='COMPLETED', can_redispatch=False, schema_version=SCHEMA_VERSION)
            if host_state in ('COMPLETED', 'SUPERSEDED', 'DEFERRED'):
                new_status = 'COMPLETED'
                disp = disposition or (host_state if host_state in ('SUPERSEDED', 'DEFERRED') else row['disposition'])
            else:
                new_status = host_state
                disp = disposition or row['disposition']
            merged = json.loads(row['detail_json'] or '{}')
            if detail:
                merged['reconcile'] = str(detail)[:256]
            if isinstance(intent, dict):
                merged['intent'] = intent
            if isinstance(detail_extra, dict):
                merged.update(detail_extra)
            cs_json = json.dumps(list(child_sessions)) if child_sessions is not None else row['child_sessions_json']
            part_json = json.dumps(list(participants)) if participants is not None else row['participants_json']
            c.execute(
                'UPDATE review_requests SET status=?, disposition=?, detail_json=?, '
                'child_sessions_json=?, participants_json=?, updated_at=? WHERE review_id=?',
                (new_status, disp, json.dumps(merged), cs_json, part_json, now, rid),
            )
            return dict(
                status='RECONCILED', review_id=rid, request_status=new_status,
                disposition=disp, can_redispatch=(new_status == 'VERIFIED_NOT_CREATED'),
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def promote_observe_review(home, project_id, review_id, *, expected_candidate_ref=None,
                           expected_plan_revision=None, now_iso=None):
    """Explicitly promote a historical observe-mode review request to enforce `DUE` after candidate verification (A3)."""
    pid = stable_id(project_id, 'project_id')
    rid = stable_id(review_id, 'review_id')
    now = _parse_iso(now_iso).isoformat()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM review_requests WHERE review_id=?', (rid,)).fetchone()
            require(row is not None, f'unknown review_id: {rid}')
            require(row['project_id'] == pid, 'review_id belongs to a different project')
            require(row['mode'] == 'observe', f"review {rid} is already mode={row['mode']}")
            require(row['status'] in ('DUE', 'NOT_DISPATCHED'), f"cannot promote review in status={row['status']}")
            if expected_candidate_ref is not None and row['candidate_ref'] and row['candidate_ref'] != expected_candidate_ref:
                raise ValueError(f"STALE_CANDIDATE: stored={row['candidate_ref']} != expected={expected_candidate_ref}")
            eff_plan_rev = int(expected_plan_revision) if expected_plan_revision is not None else int(row['plan_revision'] or 1)
            merged = json.loads(row['detail_json'] or '{}')
            merged['promoted_from_observe_at'] = now
            c.execute(
                "UPDATE review_requests SET mode='enforce', status='DUE', plan_revision=?, detail_json=?, updated_at=? "
                "WHERE review_id=? AND mode='observe'",
                (eff_plan_rev, json.dumps(merged), now, rid),
            )
            return dict(
                status='PROMOTED_TO_ENFORCE', review_id=rid, project_id=pid,
                mode='enforce', request_status='DUE', plan_revision=eff_plan_rev,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def review_due_status(home, project_id, scope_key=None):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if scope_key:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM review_scheduler_state WHERE project_id=? AND scope_key=?',
                (pid, stable_id(scope_key, 'scope_key')),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM review_scheduler_state WHERE project_id=? ORDER BY scope_key', (pid,)
            ).fetchall()]
        return dict(status='OK', project_id=pid, scopes=rows, mode='observe', schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def review_list(home, project_id, *, scope_key=None, status=None, limit=20):
    pid = stable_id(project_id, 'project_id')
    lim = max(1, min(100, int(limit)))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        clauses = ['project_id=?']
        params = [pid]
        if scope_key:
            clauses.append('scope_key=?')
            params.append(stable_id(scope_key, 'scope_key'))
        if status:
            clauses.append('status=?')
            params.append(status)
        rows = [dict(r) for r in con.execute(
            f"SELECT * FROM review_requests WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?",
            (*params, lim),
        ).fetchall()]
        return dict(status='OK', project_id=pid, reviews=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def review_show(home, review_id):
    rid = stable_id(review_id, 'review_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        row = con.execute('SELECT * FROM review_requests WHERE review_id=?', (rid,)).fetchone()
        if row is None:
            return dict(status='NOT_FOUND', review_id=rid, schema_version=SCHEMA_VERSION)
        d = dict(row)
        d['detail'] = json.loads(d.pop('detail_json') or '{}')
        return dict(status='OK', review=d, schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def _record_receipt_objections_and_complete(home, pid, rid, candidate, receipt, *, now_iso=None):
    """Record material objections from a verified quiescent ReviewBridge receipt and complete the review."""
    from .mailbox import raise_objection

    recorded_objections = []
    for obj in receipt.get('objections') or []:
        if obj.get('material'):
            oid = f"obj-{rid}-{obj['id']}"
            try:
                raise_objection(
                    home, pid,
                    raised_by_role=obj.get('role') or 'challenger',
                    raised_by_session=receipt.get('chief_session_id') or 'bridge',
                    severity='MATERIAL',
                    claim=obj.get('detail') or f"Material objection {obj['id']}",
                    evidence_refs=[obj.get('evidence_ref') or f'review:{rid}'],
                    impact_refs=[f'review:{rid}'],
                    minimal_check=obj.get('minimal_check') or 'Verify material objection before approval',
                    review_id=rid,
                    candidate_ref=candidate,
                    objection_id=oid,
                )
                recorded_objections.append(oid)
            except ValueError:
                pass
    sessions = list(receipt.get('sessions') or [])
    participants = list(receipt.get('participants') or [])
    reconcile_review(
        home, rid, host_state='COMPLETED',
        disposition=receipt.get('disposition'),
        child_sessions=sessions,
        participants=participants,
        detail=f"disposition={receipt.get('disposition')};sessions={len(sessions)}",
        now_iso=now_iso,
    )
    return dict(
        status='DISPATCHED_AND_COMPLETED',
        review_id=rid,
        request_status='COMPLETED',
        quiescent=True,
        disposition=receipt.get('disposition'),
        participants=participants,
        child_sessions=sessions,
        recorded_objections=recorded_objections,
        schema_version=SCHEMA_VERSION,
    )


def _verify_completed_receipt_binding(receipt, *, review_id, candidate, scope, host_scope, required_roles):
    """Validate that a completed ReviewBridge receipt strictly binds request, candidate, scope, host_scope, and roles."""
    if not isinstance(receipt, dict) or receipt.get('status') != 'COMPLETED':
        return 'receipt_not_completed'
    if receipt.get('isolated_read_only') is not True:
        return 'receipt_not_isolated_read_only'
    if receipt.get('review_id') != review_id:
        return 'receipt_review_id_mismatch'
    if receipt.get('candidate') != candidate:
        return 'receipt_candidate_mismatch'
    if receipt.get('scope') != scope:
        return 'receipt_scope_mismatch'
    if host_scope and receipt.get('host_scope') != host_scope:
        return 'receipt_host_scope_mismatch'
    participants = receipt.get('participants')
    sessions = receipt.get('sessions')
    if not isinstance(participants, list) or not isinstance(sessions, list) or len(sessions) < 3:
        return 'receipt_missing_independent_sessions'
    roles_present = set()
    session_ids = set()
    for p in participants:
        if not isinstance(p, dict) or not p.get('role') or not p.get('session_id'):
            return 'receipt_malformed_participant'
        if p['role'] == 'builder':
            return 'receipt_builder_forbidden_in_readonly_review'
        roles_present.add(p['role'])
        session_ids.add(p['session_id'])
    if len(session_ids) != len(participants):
        return 'receipt_duplicate_participant_sessions'
    if not set(required_roles) <= roles_present:
        return 'receipt_missing_required_roles'
    if 'chief' not in roles_present:
        return 'receipt_missing_chief_participant'
    return None


def dispatch_review_via_bridge(home, project_id, review_id, workspace, bridge_manifest, *,
                               required_roles=('decision-expert', 'challenger'),
                               scope_version=1, expected_candidate_ref=None,
                               claimed_by='review-scheduler',
                               allow_retry_after_verified_not_created=False,
                               now_iso=None):
    """Execute or reconcile a review request through the REAL Goal V2 ReviewBridge (A3 / G1 / CL-01).

    Aligns strictly with `goal_loop_v2.review_bridge.ReviewBridge`:
      - `bridge.start(request, on_prepared)`
      - `bridge.reconcile(request, intent)`
      - `bridge.quiescent(receipt)`
    """
    from pathlib import Path
    from goal_loop_v2.review_bridge import ReviewBridge, required_roles as validate_required_roles

    pid = stable_id(project_id, 'project_id')
    rid = stable_id(review_id, 'review_id')
    ws = Path(workspace).resolve(strict=True)
    now = _parse_iso(now_iso).isoformat()
    req_roles = validate_required_roles({'required_roles': list(required_roles)})

    # Step 1: Read current review state (read-only) and verify project/mode/candidate/plan_revision.
    shown = review_show(home, rid)
    require(shown['status'] == 'OK', f'unknown review_id: {rid}')
    rec = shown['review']
    require(rec['project_id'] == pid, 'review_id belongs to a different project')
    if rec['mode'] == 'observe':
        return dict(status='OBSERVE_MODE_NO_DISPATCH', review_id=rid, request_status=rec['status'],
                    start_called=False, schema_version=SCHEMA_VERSION)
    if rec['status'] == 'COMPLETED':
        return dict(status='ALREADY_COMPLETED', review_id=rid, request_status='COMPLETED',
                    start_called=False, schema_version=SCHEMA_VERSION)
    if expected_candidate_ref is not None and rec.get('candidate_ref') and rec['candidate_ref'] != expected_candidate_ref:
        return dict(status='STALE_CANDIDATE_REJECTED', review_id=rid,
                    stored_candidate=rec.get('candidate_ref'), expected_candidate=expected_candidate_ref,
                    start_called=False, schema_version=SCHEMA_VERSION)
    if rec.get('plan_revision') is not None and int(scope_version) < int(rec['plan_revision']):
        return dict(status='STALE_PLAN_REVISION_REJECTED', review_id=rid,
                    stored_plan_revision=rec.get('plan_revision'), incoming_scope_version=int(scope_version),
                    start_called=False, schema_version=SCHEMA_VERSION)

    try:
        bridge = ReviewBridge(ws, str(bridge_manifest))
    except (RuntimeError, ValueError, OSError) as exc:
        return dict(status='BLOCKED_UNVERIFIED_BRIDGE', review_id=rid,
                    reason=str(exc)[:200], start_called=False, schema_version=SCHEMA_VERSION)

    if not (callable(getattr(bridge, 'reconcile', None)) and callable(getattr(bridge, 'quiescent', None))
            and callable(getattr(bridge, 'start', None))):
        return dict(status='BLOCKED_UNVERIFIED_BRIDGE', review_id=rid,
                    reason='bridge lacks start/reconcile/quiescent contract',
                    start_called=False, schema_version=SCHEMA_VERSION)

    goal_id = rec['scope_key'].split(':', 1)[1] if ':' in rec['scope_key'] else rec['scope_key']
    candidate = rec.get('candidate_ref') or rec.get('evidence_digest') or 'unpinned-candidate'
    host_scope = getattr(bridge, 'host_scope', None)
    scope = {'project': pid, 'goal_id': goal_id, 'version': int(scope_version)}

    # Step 2: If already in-flight or RESULT_UNKNOWN, NEVER call bridge.start() — reconcile via bridge.reconcile() ONLY!
    in_flight_states = ('INTENT', 'PREPARED', 'STARTED', 'EXECUTING', 'EXISTS', 'RESULT_UNKNOWN', 'DISPATCHED')
    if rec['status'] in in_flight_states:
        saved_detail = rec.get('detail') or {}
        saved_intent = saved_detail.get('intent')
        if not isinstance(saved_intent, dict) or saved_intent.get('state') != 'INTENT':
            reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                             detail='missing_durable_intent_cannot_reconcile', now_iso=now_iso)
            return dict(status='RESULT_UNKNOWN', review_id=rid,
                        reason='missing_durable_intent_cannot_reconcile',
                        start_called=False, reconciled_via_bridge=False, schema_version=SCHEMA_VERSION)
        if saved_intent.get('candidate') != candidate:
            return dict(status='STALE_CANDIDATE_REJECTED', review_id=rid,
                        stored_candidate=saved_intent.get('candidate'), expected_candidate=candidate,
                        start_called=False, schema_version=SCHEMA_VERSION)
        if saved_intent.get('scope') != scope:
            return dict(status='STALE_PLAN_REVISION_REJECTED', review_id=rid,
                        stored_scope=saved_intent.get('scope'), expected_scope=scope,
                        start_called=False, schema_version=SCHEMA_VERSION)
        if host_scope and saved_intent.get('host_scope') != host_scope:
            return dict(status='HOST_SCOPE_MISMATCH_REJECTED', review_id=rid,
                        stored_host_scope=saved_intent.get('host_scope'), bridge_host_scope=host_scope,
                        start_called=False, schema_version=SCHEMA_VERSION)

        saved_roles = saved_detail.get('required_roles') or req_roles
        eff_roles = list(dict.fromkeys([*saved_roles, *req_roles]))
        reconcile_req = {
            'review_id': rid,
            'attempt_no': int(rec.get('attempt_no') or 1),
            'idempotency_key': rec.get('idempotency_key') or f'{rid}:a{int(rec.get("attempt_no") or 1)}:p{int(scope_version)}',
            'candidate': candidate,
            'scope': scope,
            'required_roles': eff_roles,
        }
        try:
            reconciled = bridge.reconcile(reconcile_req, saved_intent)
        except Exception as exc:  # noqa: BLE001
            reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                             detail=f'reconcile_error:{exc.__class__.__name__}', now_iso=now_iso)
            return dict(status='RESULT_UNKNOWN', review_id=rid, reconcile_error=str(exc)[:200],
                        start_called=False, reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)

        if reconciled is None:
            reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                             detail='reconcile_returned_none_no_duplicate_start', now_iso=now_iso)
            return dict(status='RESULT_UNKNOWN', review_id=rid, request_status='RESULT_UNKNOWN',
                        start_called=False, reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)

        if isinstance(reconciled, dict) and reconciled.get('status') == 'COMPLETED':
            bind_err = _verify_completed_receipt_binding(
                reconciled, review_id=rid, candidate=candidate, scope=scope,
                host_scope=host_scope, required_roles=eff_roles,
            )
            if bind_err:
                reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                                 detail=f'reconcile_binding_invalid:{bind_err}', now_iso=now_iso)
                return dict(status='STALE_RECEIPT_REJECTED', review_id=rid, reason=bind_err,
                            start_called=False, reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)
            if not bridge.quiescent(reconciled):
                reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                                 detail='reconcile_not_quiescent', now_iso=now_iso)
                return dict(status='NOT_QUIESCENT', review_id=rid, receipt=reconciled,
                            start_called=False, reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)
            done = _record_receipt_objections_and_complete(home, pid, rid, candidate, reconciled, now_iso=now_iso)
            done['reconciled_via_bridge'] = True
            done['start_called'] = False
            return done

        if isinstance(reconciled, dict) and reconciled.get('status') == 'NOT_CREATED':
            reconcile_review(home, rid, host_state='VERIFIED_NOT_CREATED',
                             detail='host_confirmed_not_created', now_iso=now_iso)
            if not allow_retry_after_verified_not_created:
                return dict(status='VERIFIED_NOT_CREATED', review_id=rid, can_redispatch=True,
                            start_called=False, reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)
            # Fall through to controlled CAS claim for a new attempt!
        else:
            next_st = 'EXECUTING' if (isinstance(reconciled, dict) and reconciled.get('status') in ('RUNNING', 'STARTED', 'PENDING')) else 'RESULT_UNKNOWN'
            reconcile_review(home, rid, host_state=next_st,
                             detail='reconcile_pending_no_duplicate_start', now_iso=now_iso)
            return dict(status='RECONCILED_PENDING_NO_DUPLICATE_START', review_id=rid,
                        request_status=next_st, receipt=reconciled, start_called=False,
                        reconciled_via_bridge=True, schema_version=SCHEMA_VERSION)

    # Step 3: Atomic short-tx CAS claim BEFORE invoking bridge.start() (prevents concurrent double-start!).
    durable_intent = {
        'review_id': rid,
        'candidate': candidate,
        'scope': scope,
        'host_scope': host_scope,
        'state': 'INTENT',
    }
    con = connect(home, readonly=False)
    try:
        def cas_claim(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM review_requests WHERE review_id=?', (rid,)).fetchone()
            if row is None:
                return dict(claimed=False, reason='NOT_FOUND')
            if row['mode'] == 'observe':
                return dict(claimed=False, reason='OBSERVE_MODE_NO_DISPATCH')
            if row['status'] == 'COMPLETED':
                return dict(claimed=False, reason='ALREADY_COMPLETED')
            if row['status'] not in ('DUE', 'NOT_DISPATCHED', 'VERIFIED_NOT_CREATED'):
                return dict(claimed=False, reason='CONCURRENT_CLAIM_OR_IN_FLIGHT', current_status=row['status'])
            new_attempt = int(row['attempt_no'] or 0) + 1
            new_epoch = int(row['lease_epoch'] or 0) + 1
            idem_key = f'{rid}:a{new_attempt}:p{int(scope_version)}'
            merged_detail = json.loads(row['detail_json'] or '{}')
            merged_detail['intent'] = durable_intent
            merged_detail['required_roles'] = req_roles
            merged_detail['host_scope'] = host_scope
            merged_detail['claimed_by'] = claimed_by
            merged_detail['attempt_no'] = new_attempt
            cur = c.execute(
                "UPDATE review_requests SET status='PREPARED', attempt_no=?, lease_epoch=?, "
                "plan_revision=?, claimed_by=?, idempotency_key=?, detail_json=?, updated_at=? "
                "WHERE review_id=? AND status IN ('DUE', 'NOT_DISPATCHED', 'VERIFIED_NOT_CREATED') AND lease_epoch=?",
                (new_attempt, new_epoch, int(scope_version), claimed_by, idem_key,
                 json.dumps(merged_detail), now, rid, row['lease_epoch']),
            )
            if cur.rowcount != 1:
                return dict(claimed=False, reason='CAS_RACE_LOST')
            return dict(claimed=True, attempt_no=new_attempt, lease_epoch=new_epoch, idempotency_key=idem_key)
        claim_res = write_tx(con, cas_claim)
    finally:
        con.close()

    if not claim_res['claimed']:
        return dict(
            status=claim_res['reason'], review_id=rid,
            current_status=claim_res.get('current_status'),
            start_called=False, schema_version=SCHEMA_VERSION,
        )

    # Step 4: Execute bridge.start() OUTSIDE SQLite transaction with durable on_prepared callback.
    prepared = []

    def _on_prepared(prep_payload):
        prepared.append(prep_payload)
        reconcile_review(
            home, rid, host_state='STARTED',
            detail=f"prepared_attempt={claim_res['attempt_no']}",
            intent=prep_payload if isinstance(prep_payload, dict) else durable_intent,
            now_iso=now_iso,
        )

    start_req = {
        'review_id': rid,
        'attempt_no': claim_res['attempt_no'],
        'idempotency_key': claim_res['idempotency_key'],
        'candidate': candidate,
        'scope': scope,
        'required_roles': req_roles,
    }
    try:
        receipt = bridge.start(start_req, on_prepared=_on_prepared)
    except Exception as exc:  # noqa: BLE001
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                         detail=f'bridge_start_error:{exc.__class__.__name__}', now_iso=now_iso)
        return dict(status='RESULT_UNKNOWN', review_id=rid, error=str(exc)[:200],
                    prepared=len(prepared), start_called=True, schema_version=SCHEMA_VERSION)

    if receipt is None:
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                         detail='bridge_start_returned_none', now_iso=now_iso)
        return dict(status='RESULT_UNKNOWN', review_id=rid, receipt=None,
                    prepared=len(prepared), start_called=True, schema_version=SCHEMA_VERSION)

    if receipt.get('status') == 'PENDING':
        reconcile_review(home, rid, host_state='EXECUTING',
                         detail='bridge_start_pending_in_flight', now_iso=now_iso)
        return dict(status='RESULT_UNKNOWN', review_id=rid, request_status='EXECUTING',
                    receipt=receipt, prepared=len(prepared), start_called=True,
                    schema_version=SCHEMA_VERSION)

    if receipt.get('status') != 'COMPLETED':
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                         detail='bridge_incomplete_status', now_iso=now_iso)
        return dict(status='RESULT_UNKNOWN', review_id=rid, receipt=receipt,
                    prepared=len(prepared), start_called=True, schema_version=SCHEMA_VERSION)

    bind_err = _verify_completed_receipt_binding(
        receipt, review_id=rid, candidate=candidate, scope=scope,
        host_scope=host_scope, required_roles=req_roles,
    )
    if bind_err:
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN',
                         detail=f'start_binding_invalid:{bind_err}', now_iso=now_iso)
        return dict(status='STALE_RECEIPT_REJECTED', review_id=rid, reason=bind_err,
                    start_called=True, schema_version=SCHEMA_VERSION)

    if not bridge.quiescent(receipt):
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN', detail='bridge_not_quiescent', now_iso=now_iso)
        return dict(status='NOT_QUIESCENT', review_id=rid, receipt=receipt,
                    start_called=True, schema_version=SCHEMA_VERSION)

    done = _record_receipt_objections_and_complete(home, pid, rid, candidate, receipt, now_iso=now_iso)
    done['start_called'] = True
    done['attempt_no'] = claim_res['attempt_no']
    return done


_ROLE_ROUTING_TABLE = {
    'OBJECTION': ('decision-expert', 'challenger'),
    'FAILURE': ('challenger', 'system-architect'),
    'AC_REWORK': ('verifier', 'decision-expert'),
    'MILESTONE': ('decision-expert', 'system-architect', 'verifier'),
    'PERIODIC': ('decision-expert', 'challenger'),
    'HUMAN_CORRECTION': ('decision-expert', 'knowledge-architect'),
    'MANUAL': ('decision-expert',),
}


def compute_dedup_active_seconds(timestamps, *, bucket_seconds=60, max_gap_seconds=300):
    """Compute deduplicated active work seconds from event timestamps (D3).

    Multiple concurrent heartbeats/events inside the same bucket are counted ONCE,
    and backwards clock jumps never produce negative active time.
    """
    parsed = []
    for ts in timestamps:
        if not isinstance(ts, str) or not ts.strip():
            continue
        try:
            dt = _parse_iso(ts)
            parsed.append(dt.timestamp())
        except ValueError:
            continue
    if len(parsed) < 2:
        return 0
    parsed.sort()
    total = 0
    prev = parsed[0]
    seen_buckets = {int(prev // bucket_seconds)}
    for t in parsed[1:]:
        delta = t - prev
        if delta <= 0:
            continue
        bucket = int(t // bucket_seconds)
        if bucket in seen_buckets:
            prev = t
            continue
        seen_buckets.add(bucket)
        if delta <= max_gap_seconds:
            total += int(delta)
        else:
            total += bucket_seconds
        prev = t
    return total


def evaluate_events_for_reviews(home, project_id, scope_key, *,
                                candidate_ref=None, mode='observe', bridge_verified=False,
                                config=None, now_iso=None):
    """Connect real imported events & open material objections to the deterministic review scheduler (D3).

    Never spawns models in observe mode; returns recommended roles strictly from the 14-agent roster.
    """
    pid = stable_id(project_id, 'project_id')
    skey = stable_id(scope_key, 'scope_key')
    goal_filter = skey.split(':', 1)[1] if skey.startswith('goal:') else None
    cfg = dict(DEFAULT_CONFIG)
    if config:
        cfg.update(config)
    cfg['mode'] = mode

    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        st_row = con.execute(
            'SELECT * FROM review_scheduler_state WHERE project_id=? AND scope_key=?', (pid, skey)
        ).fetchone()
        since_ts = st_row['last_tick_at'] if st_row else None

        # 1. Open MATERIAL/BLOCKING objections are NEVER swallowed by periodic cooldown!
        mat_objs = con.execute(
            "SELECT objection_id, severity, claim, candidate_ref FROM objections "
            "WHERE project_id=? AND status IN ('OPEN', 'ACKNOWLEDGED') AND severity IN ('MATERIAL', 'BLOCKING') "
            "ORDER BY created_at DESC LIMIT 5",
            (pid,),
        ).fetchall()

        # 2. Recent imported events since last_tick_at
        if goal_filter:
            ev_rows = con.execute(
                'SELECT event_id, kind, event_at, payload_sha256 FROM event_projection '
                'WHERE project_id=? AND (goal_id=? OR goal_id IS NULL) ORDER BY seq DESC LIMIT 200',
                (pid, goal_filter),
            ).fetchall()
        else:
            ev_rows = con.execute(
                'SELECT event_id, kind, event_at, payload_sha256 FROM event_projection '
                'WHERE project_id=? ORDER BY seq DESC LIMIT 200',
                (pid,),
            ).fetchall()
    finally:
        con.close()

    filtered_evs = [r for r in ev_rows if not since_ts or (r['event_at'] and r['event_at'] > since_ts)]
    fail_evs = [r for r in filtered_evs if r['kind'] in ('failure', 'session_recovery_triggered', 'task_guard_error')]
    conflict_evs = [r for r in filtered_evs if r['kind'] in ('worktree_conflict', 'task_ownership')]
    active_sec = compute_dedup_active_seconds([r['event_at'] for r in filtered_evs if r['event_at']])
    ev_digest = hashlib.sha256(
        json.dumps([r['payload_sha256'] for r in filtered_evs[:50]] + [candidate_ref or ''], sort_keys=True).encode('utf-8')
    ).hexdigest()[:16] if (filtered_evs or candidate_ref) else None

    # Determine highest-priority trigger (event-driven triggers take precedence over periodic timer)
    trigger = 'PERIODIC'
    issue_id = None
    if mat_objs:
        trigger = 'OBJECTION'
        issue_id = mat_objs[0]['objection_id']
    elif conflict_evs:
        trigger = 'CONFLICT'
        issue_id = conflict_evs[0]['event_id']
    elif len(fail_evs) >= 2:
        trigger = 'FAILURE'
        issue_id = fail_evs[0]['event_id']

    tick_res = review_tick(
        home, pid, skey,
        trigger_type=trigger,
        evidence_digest=ev_digest,
        candidate_ref=candidate_ref,
        issue_id=issue_id,
        active_delta_seconds=active_sec,
        now_iso=now_iso,
        config=cfg,
        bridge_verified=bridge_verified,
    )
    tick_res['recommended_roles'] = list(_ROLE_ROUTING_TABLE.get(trigger, ('decision-expert',)))
    tick_res['dedup_active_seconds'] = active_sec
    tick_res['observed_events'] = len(filtered_evs)
    tick_res['open_material_objections'] = len(mat_objs)
    tick_res['conflict_events'] = len(conflict_evs)
    tick_res['llm_calls'] = 0
    return tick_res
