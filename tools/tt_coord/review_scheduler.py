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


def reconcile_review(home, review_id, *, host_state, detail=None, now_iso=None):
    """Reconcile an existing review request without re-dispatching unknown work (REV-04)."""
    rid = stable_id(review_id, 'review_id')
    require(host_state in ('COMPLETED', 'RESULT_UNKNOWN', 'SUPERSEDED', 'DEFERRED'),
            f'invalid host_state: {host_state}')
    now = _parse_iso(now_iso).isoformat()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM review_requests WHERE review_id=?', (rid,)).fetchone()
            require(row is not None, f'unknown review_id: {rid}')
            if row['status'] == 'COMPLETED':
                return dict(status='ALREADY_COMPLETED', review_id=rid,
                            request_status='COMPLETED', schema_version=SCHEMA_VERSION)
            new_status = 'COMPLETED' if host_state in ('COMPLETED', 'SUPERSEDED', 'DEFERRED') else 'RESULT_UNKNOWN'
            disp = host_state if host_state in ('SUPERSEDED', 'DEFERRED') else None
            merged = json.loads(row['detail_json'] or '{}')
            if detail:
                merged['reconcile'] = str(detail)[:256]
            c.execute(
                'UPDATE review_requests SET status=?, disposition=?, detail_json=?, updated_at=? WHERE review_id=?',
                (new_status, disp, json.dumps(merged), now, rid),
            )
            return dict(status='RECONCILED', review_id=rid, request_status=new_status,
                        disposition=disp, can_redispatch=False, schema_version=SCHEMA_VERSION)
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


def dispatch_review_via_bridge(home, project_id, review_id, workspace, bridge_manifest, *,
                               required_roles=('decision-expert', 'challenger'),
                               scope_version=1, now_iso=None):
    """Execute a pending review request through the verified Goal V2 ReviewBridge subprocess (P3 §6.3)."""
    from pathlib import Path
    from goal_loop_v2.review_bridge import ReviewBridge
    from .mailbox import raise_objection

    pid = stable_id(project_id, 'project_id')
    rid = stable_id(review_id, 'review_id')
    ws = Path(workspace).resolve(strict=True)
    shown = review_show(home, rid)
    require(shown['status'] == 'OK', f'unknown review_id: {rid}')
    rec = shown['review']
    require(rec['project_id'] == pid, 'review_id belongs to a different project')
    if rec['mode'] == 'observe':
        return dict(status='OBSERVE_MODE_NO_DISPATCH', review_id=rid, request_status=rec['status'],
                    schema_version=SCHEMA_VERSION)
    if rec['status'] == 'COMPLETED':
        return dict(status='ALREADY_COMPLETED', review_id=rid, request_status='COMPLETED',
                    schema_version=SCHEMA_VERSION)

    bridge = ReviewBridge(ws, str(bridge_manifest))
    goal_id = rec['scope_key'].split(':', 1)[1] if ':' in rec['scope_key'] else rec['scope_key']
    candidate = rec.get('candidate_ref') or rec.get('evidence_digest') or 'unpinned-candidate'
    prepared = []
    receipt = bridge.start(
        {
            'review_id': rid,
            'candidate': candidate,
            'scope': {'project': pid, 'goal_id': goal_id, 'version': scope_version},
            'required_roles': list(required_roles),
        },
        on_prepared=prepared.append,
    )
    if receipt is None or receipt.get('status') != 'COMPLETED':
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN', detail='bridge_incomplete_or_pending', now_iso=now_iso)
        return dict(status='RESULT_UNKNOWN', review_id=rid, receipt=receipt,
                    prepared=len(prepared), schema_version=SCHEMA_VERSION)

    quiescent = bridge.quiescent(receipt)
    if not quiescent:
        reconcile_review(home, rid, host_state='RESULT_UNKNOWN', detail='bridge_not_quiescent', now_iso=now_iso)
        return dict(status='NOT_QUIESCENT', review_id=rid, receipt=receipt, schema_version=SCHEMA_VERSION)

    # Record any material objections raised by independent experts into G2 objections table
    recorded_objections = []
    for obj in receipt.get('objections') or []:
        if obj.get('material'):
            oid = f"obj-{rid}-{obj['id']}"
            try:
                raise_objection(
                    home, pid,
                    raised_by_role='challenger', raised_by_session=receipt.get('chief_session_id') or 'bridge',
                    severity='MATERIAL', claim=obj.get('detail') or f"Material objection {obj['id']}",
                    evidence_refs=[obj.get('evidence_ref') or f'review:{rid}'],
                    impact_refs=[f'review:{rid}'], minimal_check='Verify material objection before approval',
                    review_id=rid, candidate_ref=candidate, objection_id=oid,
                )
                recorded_objections.append(oid)
            except ValueError:
                pass  # idempotent if already recorded

    reconcile_review(home, rid, host_state='COMPLETED',
                     detail=f"disposition={receipt.get('disposition')};sessions={len(receipt.get('sessions', []))}",
                     now_iso=now_iso)
    return dict(
        status='DISPATCHED_AND_COMPLETED',
        review_id=rid,
        request_status='COMPLETED',
        quiescent=True,
        disposition=receipt.get('disposition'),
        participants=receipt.get('participants'),
        recorded_objections=recorded_objections,
        schema_version=SCHEMA_VERSION,
    )
