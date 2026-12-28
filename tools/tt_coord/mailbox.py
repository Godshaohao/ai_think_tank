"""R4 SQLite Mailbox, G2 Proactive Objections, and G4 Authoritative Decision Sync.

Single SQLite domain API shared by BOTH `tt coord` CLI and `mcp_server.py` (NO file Mailbox dual-write).
Guarantees:
  - Messages are immutable; ACK/delivery state lives separately in `mailbox_recipients`.
  - Targeted routing only (no implicit global broadcast).
  - Normal agents CANNOT forge `DECISION_UPDATE` or `trusted_human` approval origin.
  - `sync_decision_from_review_record` reads authoritative `review_records.py` approval files,
    projects into `decision_refs`, and emits idempotent `DECISION_UPDATE` Mailbox messages to
    affected registered Chiefs (offline catch-up via inbox pull).
  - Material objections remain visible in `list_objections(open_only=True)` even if a Chief
    defers or rejects them; responding requires explicit reason & evidence refs.
"""
import hashlib
import json
import os
from pathlib import Path
import uuid

from tt_build.project import require
from .store import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    open_regular_nofollow,
    sha256_bytes,
    stable_id,
    utc_now,
    write_tx,
)

MESSAGE_KINDS = (
    'OBSERVATION',
    'PROPOSAL',
    'OBJECTION',
    'REVIEW_REQUEST',
    'ESCALATION',
    'DECISION_UPDATE',
    'HUMAN_CORRECTION',
    'TASK_REQUEST',
    'RESPONSE',
    'INFO',
)
OBJECTION_SEVERITIES = ('INFO', 'MINOR', 'MATERIAL', 'BLOCKING')
OBJECTION_DISPOSITIONS = ('OPEN', 'ACKNOWLEDGED', 'ACCEPTED', 'PARTIAL', 'REJECTED', 'DEFERRED')
MAX_BODY_BYTES = 16 * 1024


def _clamp_limit(limit):
    lim = int(limit if limit is not None else DEFAULT_PAGE_LIMIT)
    require(1 <= lim <= MAX_PAGE_LIMIT, f'limit must be between 1 and {MAX_PAGE_LIMIT}')
    return lim


def _encode_body(body):
    if isinstance(body, str):
        obj = {'text': body}
    elif isinstance(body, dict):
        obj = body
    else:
        raise ValueError('message body must be JSON object or string')
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    require(len(raw.encode('utf-8')) <= MAX_BODY_BYTES, f'message body exceeds {MAX_BODY_BYTES} bytes')
    return raw


def send_message(home, project_id, *, sender_instance, sender_role, recipients, kind,
                 subject, body, thread_id=None, message_id=None,
                 authority_origin='agent', ref_decision_id=None, ref_review_id=None,
                 _trusted_sync=False):
    """Send an immutable targeted message to explicit recipients inside a single project."""
    pid = stable_id(project_id, 'project_id')
    sender = stable_id(sender_instance, 'sender_instance')
    srole = stable_id(sender_role, 'sender_role')
    require(kind in MESSAGE_KINDS, f'invalid message kind: {kind}')
    require(isinstance(recipients, (list, tuple)) and len(recipients) > 0,
            'recipients must be a non-empty list (no implicit broadcast)')
    rcpts = sorted({stable_id(r, 'recipient_instance') for r in recipients})
    require(isinstance(subject, str) and subject.strip(), 'subject required')
    require(len(subject.encode('utf-8')) <= 256, 'subject exceeds 256 bytes')
    tid = stable_id(thread_id, 'thread_id') if thread_id else None
    mid = stable_id(message_id, 'message_id') if message_id else f'msg-{uuid.uuid4().hex[:16]}'

    # SECURITY (G3/G4): Normal agents may NOT spoof authoritative DECISION_UPDATE or trusted_human origin!
    if kind == 'DECISION_UPDATE' and not _trusted_sync:
        raise PermissionError('FORGED_DECISION_UPDATE: DECISION_UPDATE may only be emitted via trusted decision-ref sync')
    if authority_origin == 'trusted_human' and not _trusted_sync:
        raise PermissionError('FORGED_TRUSTED_HUMAN: agent cannot claim trusted_human authority_origin')

    body_json = _encode_body(body)
    canonical = json.dumps({
        'project_id': pid, 'kind': kind, 'sender': sender, 'sender_role': srole,
        'recipients': rcpts, 'subject': subject.strip(), 'body': json.loads(body_json),
        'ref_decision_id': ref_decision_id, 'ref_review_id': ref_review_id,
    }, ensure_ascii=False, sort_keys=True).encode('utf-8')
    csha = sha256_bytes(canonical)
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute('SELECT * FROM mailbox_messages WHERE message_id=?', (mid,)).fetchone()
            if ex is not None:
                if ex['project_id'] != pid:
                    raise ValueError('CROSS_PROJECT_MESSAGE_ID_CONFLICT')
                if ex['content_sha256'] == csha:
                    return dict(status='IDEMPOTENT_REPLAY', project_id=pid, message_id=mid,
                                kind=ex['kind'], seq=ex['seq'], schema_version=SCHEMA_VERSION)
                return dict(status='MESSAGE_ID_CONFLICT', project_id=pid, message_id=mid,
                            existing_sha256=ex['content_sha256'], incoming_sha256=csha)
            cur = c.execute(
                'INSERT INTO mailbox_messages(message_id, project_id, thread_id, kind, sender_instance, '
                'sender_role, subject, body_json, authority_origin, ref_decision_id, ref_review_id, '
                'content_sha256, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (mid, pid, tid or mid, kind, sender, srole, subject.strip(), body_json,
                 authority_origin, ref_decision_id, ref_review_id, csha, now),
            )
            for r in rcpts:
                c.execute(
                    'INSERT INTO mailbox_recipients(project_id, message_id, recipient_instance, '
                    'delivery_status, acked_at, ack_note, created_at) VALUES (?, ?, ?, ?, NULL, NULL, ?)',
                    (pid, mid, r, 'PENDING', now),
                )
            return dict(
                status='SENT',
                project_id=pid,
                message_id=mid,
                thread_id=tid or mid,
                seq=cur.lastrowid,
                kind=kind,
                recipients=rcpts,
                authority_origin=authority_origin,
                content_sha256=csha,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def inbox(home, project_id, recipient_instance, *, pending_only=False, after_seq=0,
          kind=None, limit=DEFAULT_PAGE_LIMIT):
    pid = stable_id(project_id, 'project_id')
    rcpt = stable_id(recipient_instance, 'recipient_instance')
    lim = _clamp_limit(limit)
    after = max(0, int(after_seq))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        clauses = ['r.project_id=?', 'r.recipient_instance=?', 'm.seq>?']
        params = [pid, rcpt, after]
        if pending_only:
            clauses.append("r.delivery_status='PENDING'")
        if kind:
            require(kind in MESSAGE_KINDS, f'invalid message kind: {kind}')
            clauses.append('m.kind=?')
            params.append(kind)
        rows = [dict(r) for r in con.execute(
            f'SELECT m.seq, m.message_id, m.thread_id, m.kind, m.sender_instance, m.sender_role, '
            f'm.subject, m.body_json, m.authority_origin, m.ref_decision_id, m.ref_review_id, '
            f'm.created_at, r.delivery_status, r.acked_at, r.ack_note '
            f'FROM mailbox_recipients r JOIN mailbox_messages m ON m.message_id = r.message_id '
            f"WHERE {' AND '.join(clauses)} ORDER BY m.seq LIMIT ?",
            (*params, lim),
        ).fetchall()]
        for row in rows:
            row['body'] = json.loads(row.pop('body_json'))
        next_cursor = rows[-1]['seq'] if rows else after
        return dict(
            status='OK', project_id=pid, recipient=rcpt, messages=rows,
            next_cursor=next_cursor, limit=lim, schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def ack_message(home, project_id, message_id, recipient_instance, *, note=None):
    pid = stable_id(project_id, 'project_id')
    mid = stable_id(message_id, 'message_id')
    rcpt = stable_id(recipient_instance, 'recipient_instance')
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM mailbox_recipients WHERE project_id=? AND message_id=? AND recipient_instance=?',
                (pid, mid, rcpt),
            ).fetchone()
            require(row is not None, 'message not found for recipient in project')
            if row['delivery_status'] == 'ACKED':
                return dict(status='ALREADY_ACKED', project_id=pid, message_id=mid,
                            recipient=rcpt, acked_at=row['acked_at'], schema_version=SCHEMA_VERSION)
            c.execute(
                "UPDATE mailbox_recipients SET delivery_status='ACKED', acked_at=?, ack_note=? "
                'WHERE project_id=? AND message_id=? AND recipient_instance=?',
                (now, (str(note)[:256] if note else None), pid, mid, rcpt),
            )
            return dict(status='ACKED', project_id=pid, message_id=mid,
                        recipient=rcpt, acked_at=now, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def thread_messages(home, project_id, thread_id, *, limit=DEFAULT_PAGE_LIMIT):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(thread_id, 'thread_id')
    lim = _clamp_limit(limit)
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        rows = [dict(r) for r in con.execute(
            'SELECT seq, message_id, thread_id, kind, sender_instance, sender_role, subject, '
            'body_json, authority_origin, ref_decision_id, ref_review_id, created_at '
            'FROM mailbox_messages WHERE project_id=? AND thread_id=? ORDER BY seq LIMIT ?',
            (pid, tid, lim),
        ).fetchall()]
        for row in rows:
            row['body'] = json.loads(row.pop('body_json'))
        return dict(status='OK', project_id=pid, thread_id=tid, messages=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def raise_objection(home, project_id, *, raised_by_role, raised_by_session, severity,
                    claim, evidence_refs, impact_refs, minimal_check,
                    review_id=None, candidate_ref=None, objection_id=None,
                    notify_recipients=()):
    """Record a G2 structured objection visible to users (Chiefs cannot delete or hide it)."""
    pid = stable_id(project_id, 'project_id')
    role = stable_id(raised_by_role, 'raised_by_role')
    sess = stable_id(raised_by_session, 'raised_by_session')
    require(severity in OBJECTION_SEVERITIES, f'invalid severity: {severity}')
    require(isinstance(claim, str) and claim.strip(), 'claim required')
    require(isinstance(minimal_check, str) and minimal_check.strip(), 'minimal_check required')
    require(isinstance(evidence_refs, (list, tuple)) and len(evidence_refs) > 0,
            'evidence_refs must be a non-empty list')
    oid = stable_id(objection_id, 'objection_id') if objection_id else f'obj-{uuid.uuid4().hex[:12]}'
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            require(c.execute('SELECT 1 FROM objections WHERE objection_id=?', (oid,)).fetchone() is None,
                    f'objection already exists: {oid}')
            c.execute(
                'INSERT INTO objections(objection_id, project_id, review_id, candidate_ref, '
                'raised_by_role, raised_by_session, severity, claim, evidence_refs_json, '
                'impact_refs_json, minimal_check, requested_disposition, status, '
                'responder_role, responder_session, response_reason, response_evidence_refs_json, '
                'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?)',
                (oid, pid, review_id, candidate_ref, role, sess, severity, claim.strip(),
                 json.dumps(list(evidence_refs), ensure_ascii=False),
                 json.dumps(list(impact_refs or ()), ensure_ascii=False),
                 minimal_check.strip(), 'REVIEW', 'OPEN', now, now),
            )
            return dict(status='OPEN', project_id=pid, objection_id=oid,
                        severity=severity, raised_by_role=role, schema_version=SCHEMA_VERSION)
        res = write_tx(con, op)
    finally:
        con.close()

    if notify_recipients:
        msg = send_message(
            home, pid,
            sender_instance=sess, sender_role=role,
            recipients=list(notify_recipients),
            kind='OBJECTION',
            subject=f'[{severity}] {claim.strip()[:80]}',
            body={'objection_id': oid, 'severity': severity, 'claim': claim.strip(),
                  'evidence_refs': list(evidence_refs), 'minimal_check': minimal_check.strip()},
            ref_review_id=review_id,
            message_id=f'msg-{oid}',
        )
        res['notification_message_id'] = msg['message_id']
    return res


def respond_objection(home, project_id, objection_id, *, disposition, responder_role,
                      responder_session, reason, evidence_refs=()):
    """Record a Chief/chair disposition for an objection (mandatory reason; original claim preserved)."""
    pid = stable_id(project_id, 'project_id')
    oid = stable_id(objection_id, 'objection_id')
    require(disposition in OBJECTION_DISPOSITIONS and disposition != 'OPEN',
            f'invalid disposition: {disposition}')
    require(isinstance(reason, str) and reason.strip(), 'reason required to respond to an objection')
    role = stable_id(responder_role, 'responder_role')
    sess = stable_id(responder_session, 'responder_session')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM objections WHERE project_id=? AND objection_id=?', (pid, oid)
            ).fetchone()
            require(row is not None, f'unknown objection_id in project: {oid}')
            c.execute(
                'UPDATE objections SET status=?, responder_role=?, responder_session=?, '
                'response_reason=?, response_evidence_refs_json=?, updated_at=? '
                'WHERE project_id=? AND objection_id=?',
                (disposition, role, sess, reason.strip(),
                 json.dumps(list(evidence_refs or ()), ensure_ascii=False), now, pid, oid),
            )
            return dict(status='RESPONDED', project_id=pid, objection_id=oid,
                        disposition=disposition, severity=row['severity'],
                        schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def list_objections(home, project_id, *, open_only=False, severity=None, limit=DEFAULT_PAGE_LIMIT):
    """User-visible objection view: DEFERRED and OPEN are never silently hidden."""
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        clauses = ['project_id=?']
        params = [pid]
        if open_only:
            clauses.append("status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED')")
        if severity:
            require(severity in OBJECTION_SEVERITIES, f'invalid severity: {severity}')
            clauses.append('severity=?')
            params.append(severity)
        rows = [dict(r) for r in con.execute(
            f"SELECT * FROM objections WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
            (*params, lim),
        ).fetchall()]
        for r in rows:
            r['evidence_refs'] = json.loads(r.pop('evidence_refs_json'))
            r['impact_refs'] = json.loads(r.pop('impact_refs_json'))
            raw_resp = r.pop('response_evidence_refs_json')
            r['response_evidence_refs'] = json.loads(raw_resp) if raw_resp else []
        return dict(status='OK', project_id=pid, objections=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def sync_decision_from_review_record(home, project_id, approval_file, *,
                                     notify_chiefs=(), scope_level='goal'):
    """Read an authoritative `review_records.py` approval JSON, project into `decision_refs`,
    and emit idempotent `DECISION_UPDATE` Mailbox notifications to affected Chiefs (G4).
    """
    pid = stable_id(project_id, 'project_id')
    require(scope_level in ('goal', 'project', 'task'), f'invalid scope_level: {scope_level}')
    ap = Path(approval_file)
    require(ap.is_absolute() and '..' not in ap.parts, 'approval_file must be canonical absolute')
    fd, _ = open_regular_nofollow(ap)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b''.join(chunks)
    finally:
        os.close(fd)

    csha = sha256_bytes(raw)
    data = json.loads(raw.decode('utf-8'))
    require(isinstance(data, dict) and data.get('approved') is True,
            'approval file must be an approved review_records receipt (approved=true)')
    dec = data.get('decision')
    require(isinstance(dec, dict), 'approval file missing decision object')
    did = stable_id(dec.get('decision_id'), 'decision_id')
    approval_ref = dec.get('approval_ref')
    require(isinstance(approval_ref, str) and approval_ref.strip(),
            'approved decision requires non-empty approval_ref')
    scope = data.get('scope') or {}
    scope_ref = str(scope.get('project') if scope_level == 'project' else (scope.get('goal_id') or scope.get('project')))
    rev = int(dec.get('effective_version') or data.get('minutes_revision') or 1)
    supersedes = dec.get('supersedes')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, rev),
            ).fetchone()
            if ex is not None:
                if ex['content_sha256'] != csha:
                    return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did,
                                revision=rev, existing_sha256=ex['content_sha256'], incoming_sha256=csha)
                proj_status = 'UNCHANGED'
            else:
                if supersedes:
                    c.execute(
                        "UPDATE decision_refs SET status='SUPERSEDED' "
                        "WHERE project_id=? AND decision_id=? AND status='APPROVED'",
                        (pid, str(supersedes)),
                    )
                c.execute(
                    'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                    'status, approval_ref, supersedes, content_sha256, authority_path, observed_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, did, scope_level, scope_ref, rev, 'APPROVED',
                     approval_ref, supersedes, csha, str(ap), now),
                )
                proj_status = 'PROJECTED'

            # Resolve target chiefs: explicit list or all registered chiefs in project
            if notify_chiefs:
                targets = sorted({stable_id(t, 'chief_instance') for t in notify_chiefs})
            else:
                targets = [
                    r['agent_instance_id'] for r in c.execute(
                        "SELECT agent_instance_id FROM agents WHERE project_id=? AND role='chief'", (pid,)
                    ).fetchall()
                ]
            return dict(status=proj_status, project_id=pid, decision_id=did,
                        revision=rev, scope_level=scope_level, scope_ref=scope_ref,
                        supersedes=supersedes, content_sha256=csha, targets=targets)
        res = write_tx(con, op)
    finally:
        con.close()

    if res['status'] == 'DECISION_CONFLICT':
        return res

    # Emit idempotent DECISION_UPDATE notification (deterministic message_id per decision/revision/sha!)
    if res['targets']:
        mid = f"dec-{did}-r{rev}-{csha[:8]}"
        msg = send_message(
            home, pid,
            sender_instance='review-records-sync', sender_role='system',
            recipients=res['targets'],
            kind='DECISION_UPDATE',
            subject=f"Decision {did} (rev {rev}) [{scope_level}:{scope_ref}]",
            body={
                'decision_id': did, 'revision': rev, 'scope_level': scope_level,
                'scope_ref': scope_ref, 'decision': str(dec.get('decision', ''))[:512],
                'approval_ref': approval_ref, 'supersedes': supersedes,
                'content_sha256': csha, 'authority_path': str(ap),
            },
            authority_origin='trusted_human',
            ref_decision_id=did,
            ref_review_id=dec.get('review_id'),
            message_id=mid,
            _trusted_sync=True,
        )
        res['notification'] = msg
    res['authority'] = 'reference_only'
    res['schema_version'] = SCHEMA_VERSION
    return res
