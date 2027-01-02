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
    sanitize_untrusted_text,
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
    'TASK_OFFER',
    'HANDOFF',
    'BLOCKED',
    'RESPONSE',
    'INFO',
)
HANDLING_STATUSES = ('PENDING', 'ACKED', 'ACCEPTED', 'DECLINED', 'NEGOTIATING', 'HANDLING', 'HANDLED', 'FAILED')
VISIBILITIES = ('direct', 'blackboard')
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


def send_message(home, project_id, *, sender_instance, sender_role, recipients=(), kind,
                 subject, body, thread_id=None, message_id=None,
                 parent_message_id=None, correlation_id=None,
                 topic=None, scope_level=None, scope_ref=None, severity=None,
                 visibility='direct', goal_id=None, task_id=None,
                 authority_origin='agent', ref_decision_id=None, ref_review_id=None,
                 recipient_kind='session', _trusted_sync=False):
    """Send an immutable targeted Mailbox message or shared Blackboard post inside a single SQLite store (D1 / CO-14)."""
    pid = stable_id(project_id, 'project_id')
    sender = stable_id(sender_instance, 'sender_instance')
    srole = stable_id(sender_role, 'sender_role')
    require(kind in MESSAGE_KINDS, f'invalid message kind: {kind}')
    require(visibility in VISIBILITIES, f'invalid visibility: {visibility}')
    require(recipient_kind in ('session', 'member'), f'invalid recipient_kind: {recipient_kind}')
    if visibility == 'direct':
        require(isinstance(recipients, (list, tuple)) and len(recipients) > 0,
                'recipients must be a non-empty list (no implicit broadcast)')
    else:
        require(isinstance(recipients, (list, tuple)), 'recipients must be a list/tuple')
    rcpts = sorted({stable_id(r, 'recipient_instance') for r in recipients})
    require(isinstance(subject, str) and subject.strip(), 'subject required')
    require(len(subject.encode('utf-8')) <= 256, 'subject exceeds 256 bytes')
    tid = stable_id(thread_id, 'thread_id') if thread_id else None
    mid = stable_id(message_id, 'message_id') if message_id else f'msg-{uuid.uuid4().hex[:16]}'
    pmid = stable_id(parent_message_id, 'parent_message_id') if parent_message_id else None
    cid = stable_id(correlation_id, 'correlation_id') if correlation_id else None
    top = stable_id(topic, 'topic') if topic else None
    gid = stable_id(goal_id, 'goal_id') if goal_id else None
    tkid = stable_id(task_id, 'task_id') if task_id else None
    if scope_level is not None:
        require(scope_level in ('project', 'goal', 'task', 'review'), f'invalid scope_level: {scope_level}')
    if severity is not None:
        require(severity in OBJECTION_SEVERITIES, f'invalid severity: {severity}')

    # SECURITY (G3/G4/D1): Normal agents may NOT spoof authoritative DECISION_UPDATE or trusted_human origin!
    if kind == 'DECISION_UPDATE' and not _trusted_sync:
        raise PermissionError('FORGED_DECISION_UPDATE: DECISION_UPDATE may only be emitted via trusted decision-ref sync')
    if authority_origin == 'trusted_human' and not _trusted_sync:
        raise PermissionError('FORGED_TRUSTED_HUMAN: agent cannot claim trusted_human authority_origin')

    body_json = _encode_body(body)
    canonical = json.dumps({
        'project_id': pid, 'kind': kind, 'sender': sender, 'sender_role': srole,
        'recipients': rcpts, 'subject': subject.strip(), 'body': json.loads(body_json),
        'visibility': visibility, 'topic': top, 'scope_level': scope_level, 'scope_ref': scope_ref,
        'correlation_id': cid, 'parent_message_id': pmid, 'severity': severity,
        'goal_id': gid, 'task_id': tkid,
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
                                kind=ex['kind'], seq=ex['seq'], visibility=ex['visibility'],
                                schema_version=SCHEMA_VERSION)
                return dict(status='MESSAGE_ID_CONFLICT', project_id=pid, message_id=mid,
                            existing_sha256=ex['content_sha256'], incoming_sha256=csha)
            cur = c.execute(
                'INSERT INTO mailbox_messages(message_id, project_id, thread_id, parent_message_id, '
                'correlation_id, topic, scope_level, scope_ref, severity, visibility, goal_id, task_id, '
                'kind, sender_instance, sender_role, subject, body_json, authority_origin, '
                'ref_decision_id, ref_review_id, content_sha256, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (mid, pid, tid or mid, pmid, cid, top, scope_level, str(scope_ref) if scope_ref else None,
                 severity, visibility, gid, tkid, kind, sender, srole, subject.strip(), body_json,
                 authority_origin, ref_decision_id, ref_review_id, csha, now),
            )
            for r in rcpts:
                if recipient_kind == 'member':
                    m_ex = c.execute(
                        "SELECT 1 FROM members WHERE project_id=? AND member_id=? AND status='ACTIVE'",
                        (pid, r),
                    ).fetchone()
                    require(m_ex is not None, f'UNKNOWN_MEMBER_RECIPIENT: active member_id={r!r} required for recipient_kind=member')
                c.execute(
                    'INSERT INTO mailbox_recipients(project_id, message_id, recipient_instance, '
                    'delivery_status, handling_status, acked_at, handled_at, response_message_id, '
                    'recipient_kind, handler_session, handler_epoch, ack_note, created_at) '
                    'VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?, NULL, 0, NULL, ?)',
                    (pid, mid, r, 'PENDING', 'PENDING', recipient_kind, now),
                )
            return dict(
                status='SENT',
                project_id=pid,
                message_id=mid,
                thread_id=tid or mid,
                parent_message_id=pmid,
                correlation_id=cid,
                topic=top,
                visibility=visibility,
                seq=cur.lastrowid,
                kind=kind,
                recipients=rcpts,
                recipient_kind=recipient_kind,
                authority_origin=authority_origin,
                content_sha256=csha,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def claim_member_message_handler(home, project_id, message_id, *, member_id, handler_session):
    """Atomic single-handler CAS for a member-addressed Mailbox message (v1.6 CO-14).

    - Only a session explicitly bound to `member_id` may claim handler ownership.
    - At most ONE active session handles the message; competing active session gets `ALREADY_HANDLED`.
    - Same session replay is idempotent (`IDEMPOTENT_HANDLER`).
    - If the previous handler session is `EXITED` or `STALE`, another bound session may take over,
      incrementing `handler_epoch` monotonically.
    """
    from .store import normalize_agent_status

    pid = stable_id(project_id, 'project_id')
    mid = stable_id(message_id, 'message_id')
    mem = stable_id(member_id, 'member_id')
    hsess = stable_id(handler_session, 'handler_session')
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            # Verify caller session is explicitly bound to this Member
            bound = c.execute(
                "SELECT 1 FROM member_bindings WHERE project_id=? AND member_id=? AND agent_instance_id=? AND status='ACTIVE'",
                (pid, mem, hsess),
            ).fetchone()
            require(bound is not None,
                    f'UNAUTHORIZED_MEMBER_HANDLER: session {hsess!r} is not explicitly bound to member {mem!r}')
            rcpt = c.execute(
                'SELECT * FROM mailbox_recipients WHERE project_id=? AND message_id=? AND recipient_instance=?',
                (pid, mid, mem),
            ).fetchone()
            require(rcpt is not None, f'unknown member mailbox recipient {mem!r} for message {mid!r}')
            require(rcpt['recipient_kind'] == 'member',
                    f'message {mid!r} recipient {mem!r} is not member-addressed')
            if rcpt['delivery_status'] == 'ACKED':
                return dict(status='ALREADY_ACKED', message_id=mid, member_id=mem,
                            handler_session=rcpt['handler_session'], handler_epoch=rcpt['handler_epoch'],
                            schema_version=SCHEMA_VERSION)
            cur_handler = rcpt['handler_session']
            cur_epoch = int(rcpt['handler_epoch'] or 0)
            if cur_handler == hsess:
                return dict(status='IDEMPOTENT_HANDLER', message_id=mid, member_id=mem,
                            handler_session=hsess, handler_epoch=cur_epoch, schema_version=SCHEMA_VERSION)
            if cur_handler is not None:
                prev_ag = c.execute(
                    'SELECT status, heartbeat_at, last_seen FROM agents WHERE project_id=? AND agent_instance_id=?',
                    (pid, cur_handler),
                ).fetchone()
                prev_disp = 'EXITED'
                if prev_ag is not None:
                    prev_disp = normalize_agent_status(
                        prev_ag['status'], heartbeat_at=prev_ag['heartbeat_at'], last_seen=prev_ag['last_seen'],
                    )['display_status']
                if prev_disp not in ('EXITED', 'STALE', 'COMPLETED'):
                    return dict(
                        status='ALREADY_HANDLED',
                        message_id=mid,
                        member_id=mem,
                        active_handler_session=cur_handler,
                        handler_epoch=cur_epoch,
                        schema_version=SCHEMA_VERSION,
                    )
            next_epoch = cur_epoch + 1
            upd = c.execute(
                "UPDATE mailbox_recipients SET handler_session=?, handler_epoch=?, handling_status='HANDLING', handled_at=? "
                "WHERE project_id=? AND message_id=? AND recipient_instance=? AND handler_epoch=?",
                (hsess, next_epoch, now, pid, mid, mem, cur_epoch),
            )
            if upd.rowcount != 1:
                return dict(status='HANDLER_RACE_LOST', message_id=mid, member_id=mem, schema_version=SCHEMA_VERSION)
            return dict(
                status='CLAIMED_HANDLER',
                message_id=mid,
                member_id=mem,
                handler_session=hsess,
                handler_epoch=next_epoch,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def post_blackboard(home, project_id, *, sender_instance, sender_role, kind, topic,
                    subject, body, scope_level='project', scope_ref=None,
                    goal_id=None, task_id=None, severity='INFO', thread_id=None,
                    parent_message_id=None, correlation_id=None, notify_recipients=(),
                    message_id=None):
    """Post an immutable shared Blackboard entry in the single SQLite coordination store (D1)."""
    require(kind not in ('DECISION_UPDATE',), 'DECISION_UPDATE cannot be posted directly to blackboard')
    return send_message(
        home, project_id,
        sender_instance=sender_instance, sender_role=sender_role,
        recipients=list(notify_recipients),
        kind=kind, subject=subject, body=body,
        thread_id=thread_id, message_id=message_id,
        parent_message_id=parent_message_id, correlation_id=correlation_id,
        topic=topic, scope_level=scope_level, scope_ref=scope_ref or project_id,
        severity=severity, visibility='blackboard',
        goal_id=goal_id, task_id=task_id,
        authority_origin='agent',
    )


def list_blackboard(home, project_id, *, topic=None, scope_ref=None, goal_id=None,
                    task_id=None, after_seq=0, limit=DEFAULT_PAGE_LIMIT):
    """Read-only Blackboard subscription query (NEVER ACKs messages, strictly project-isolated, D1)."""
    pid = stable_id(project_id, 'project_id')
    lim = _clamp_limit(limit)
    after = max(0, int(after_seq))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        clauses = ['project_id=?', "visibility='blackboard'", 'seq>?']
        params = [pid, after]
        if topic:
            clauses.append('topic=?')
            params.append(stable_id(topic, 'topic'))
        if scope_ref:
            clauses.append('scope_ref=?')
            params.append(str(scope_ref))
        if goal_id:
            clauses.append('goal_id=?')
            params.append(stable_id(goal_id, 'goal_id'))
        if task_id:
            clauses.append('task_id=?')
            params.append(stable_id(task_id, 'task_id'))
        where = ' AND '.join(clauses)
        total = con.execute(f'SELECT COUNT(*) FROM mailbox_messages WHERE {where}', tuple(params)).fetchone()[0]
        rows = [dict(r) for r in con.execute(
            f'SELECT * FROM mailbox_messages WHERE {where} ORDER BY seq LIMIT ?',
            (*params, lim),
        ).fetchall()]
        for r in rows:
            r['body'] = json.loads(r.pop('body_json'))
            r['subject'] = sanitize_untrusted_text(r.get('subject', ''), 256)
        next_cursor = rows[-1]['seq'] if rows else after
        return dict(
            status='OK', project_id=pid, posts=rows, total=total,
            next_cursor=next_cursor, read_only=True, schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def _verify_handler_ownership(rec, *, handler_session=None, handler_epoch=None, action='handle'):
    """Enforce handler_session + handler_epoch fencing for member/claimed mailbox messages (v1.6.1 Batch D)."""
    is_member = (rec['recipient_kind'] == 'member')
    cur_handler = rec['handler_session']
    cur_epoch = int(rec['handler_epoch'] or 0)
    needs_fencing = is_member or (cur_handler is not None)
    if needs_fencing:
        require(cur_handler is not None and cur_epoch >= 1,
                f"HANDLER_CLAIM_REQUIRED: message {rec['message_id']!r} must be claimed via claim-handler before {action}")
        require(handler_session is not None and handler_epoch is not None,
                f"HANDLER_OWNERSHIP_REQUIRED: {action} on claimed/member message {rec['message_id']!r} requires handler_session and handler_epoch")
        hs = stable_id(handler_session, 'handler_session')
        he = int(handler_epoch)
        if cur_handler != hs or cur_epoch != he:
            raise ValueError(
                f"STALE_HANDLER_EPOCH: cannot {action} {rec['message_id']!r} as ({hs!r}, epoch={he}); "
                f"active handler is ({cur_handler!r}, epoch={cur_epoch})"
            )
        return hs, he, True
    if handler_epoch is not None and int(handler_epoch) != cur_epoch:
        raise ValueError(
            f"STALE_HANDLER_EPOCH: expected handler_epoch={cur_epoch}, got {int(handler_epoch)}"
        )
    return handler_session, cur_epoch, False


def respond_task_request(home, project_id, message_id, recipient_instance, *,
                         decision, responder_role='chief', reason='',
                         proposed_scope=None, response_message_id=None,
                         handler_session=None, handler_epoch=None):
    """Record explicit handling decision (ACCEPTED/DECLINED/NEGOTIATING/HANDLING/HANDLED/FAILED) on a request (D2 + Batch D).

    Strictly distinct from read ACK: only the targeted recipient (and for member/claimed messages, ONLY the
    active `(handler_session, handler_epoch)` owner!) may respond, sending a correlated RESPONSE back to sender.
    """
    pid = stable_id(project_id, 'project_id')
    mid = stable_id(message_id, 'message_id')
    rcpt = stable_id(recipient_instance, 'recipient_instance')
    rrole = stable_id(responder_role, 'responder_role')
    require(decision in ('ACCEPTED', 'DECLINED', 'NEGOTIATING', 'HANDLING', 'HANDLED', 'FAILED'),
            f'invalid task request decision: {decision}')
    resp_mid = stable_id(response_message_id, 'response_message_id') if response_message_id else f'resp-{mid}-{rcpt}-{decision.lower()}'
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            orig = c.execute(
                'SELECT * FROM mailbox_messages WHERE project_id=? AND message_id=?', (pid, mid)
            ).fetchone()
            require(orig is not None, f'unknown message_id={mid} in project={pid}')
            rec = c.execute(
                'SELECT * FROM mailbox_recipients WHERE project_id=? AND message_id=? AND recipient_instance=?',
                (pid, mid, rcpt),
            ).fetchone()
            require(rec is not None, f'UNAUTHORIZED_RESPONDER: {rcpt} is not a targeted recipient of {mid}')
            eff_hs, eff_he, fenced = _verify_handler_ownership(
                rec, handler_session=handler_session, handler_epoch=handler_epoch, action='respond',
            )
            if rec['handling_status'] == decision and rec['response_message_id'] == resp_mid:
                return dict(status='IDEMPOTENT_REPLAY', project_id=pid, message_id=mid,
                            recipient=rcpt, handling_status=decision, response_message_id=resp_mid,
                            handler_session=eff_hs, handler_epoch=eff_he,
                            sender_instance=orig['sender_instance'], thread_id=orig['thread_id'])
            if fenced:
                upd = c.execute(
                    "UPDATE mailbox_recipients SET delivery_status='ACKED', acked_at=COALESCE(acked_at, ?), "
                    'handling_status=?, handled_at=?, response_message_id=?, ack_note=? '
                    'WHERE project_id=? AND message_id=? AND recipient_instance=? '
                    'AND handler_session=? AND handler_epoch=?',
                    (now, decision, now, resp_mid, sanitize_untrusted_text(reason, 256),
                     pid, mid, rcpt, eff_hs, eff_he),
                )
                require(upd.rowcount == 1, f'STALE_HANDLER_EPOCH: concurrent handler takeover during respond on {mid}')
            else:
                c.execute(
                    "UPDATE mailbox_recipients SET delivery_status='ACKED', acked_at=COALESCE(acked_at, ?), "
                    'handling_status=?, handled_at=?, response_message_id=?, ack_note=? '
                    'WHERE project_id=? AND message_id=? AND recipient_instance=?',
                    (now, decision, now, resp_mid, sanitize_untrusted_text(reason, 256), pid, mid, rcpt),
                )
            return dict(
                status='RECORDED', project_id=pid, message_id=mid, recipient=rcpt,
                handling_status=decision, response_message_id=resp_mid,
                handler_session=eff_hs, handler_epoch=eff_he,
                sender_instance=orig['sender_instance'], thread_id=orig['thread_id'],
                goal_id=orig['goal_id'], task_id=orig['task_id'],
            )
        res = write_tx(con, op)
    finally:
        con.close()

    reply_sender = res['handler_session'] if res.get('handler_session') else rcpt
    reply = send_message(
        home, pid,
        sender_instance=reply_sender, sender_role=rrole,
        recipients=[res['sender_instance']],
        kind='RESPONSE',
        subject=f"[{decision}] Re: {mid}",
        body={
            'in_reply_to': mid,
            'decision': decision,
            'reason': sanitize_untrusted_text(reason, 512),
            'proposed_scope': proposed_scope,
            'recipient': rcpt,
            'handler_session': res.get('handler_session'),
            'handler_epoch': res.get('handler_epoch'),
        },
        thread_id=res['thread_id'],
        parent_message_id=mid,
        correlation_id=mid,
        goal_id=res.get('goal_id'),
        task_id=res.get('task_id'),
        message_id=resp_mid,
    )
    res['response_message'] = reply
    res['schema_version'] = SCHEMA_VERSION
    return res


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
            f'm.created_at, r.delivery_status, r.handling_status, r.recipient_kind, '
            f'r.handler_session, r.handler_epoch, r.acked_at, r.ack_note '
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


def ack_message(home, project_id, message_id, recipient_instance, *, note=None,
                handler_session=None, handler_epoch=None):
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
            eff_hs, eff_he, fenced = _verify_handler_ownership(
                row, handler_session=handler_session, handler_epoch=handler_epoch, action='ack',
            )
            if row['delivery_status'] == 'ACKED':
                return dict(status='ALREADY_ACKED', project_id=pid, message_id=mid,
                            recipient=rcpt, handler_session=eff_hs, handler_epoch=eff_he,
                            acked_at=row['acked_at'], schema_version=SCHEMA_VERSION)
            if fenced:
                upd = c.execute(
                    "UPDATE mailbox_recipients SET delivery_status='ACKED', acked_at=?, ack_note=? "
                    'WHERE project_id=? AND message_id=? AND recipient_instance=? '
                    'AND handler_session=? AND handler_epoch=?',
                    (now, (str(note)[:256] if note else None), pid, mid, rcpt, eff_hs, eff_he),
                )
                require(upd.rowcount == 1, f'STALE_HANDLER_EPOCH: concurrent handler takeover during ack on {mid}')
            else:
                c.execute(
                    "UPDATE mailbox_recipients SET delivery_status='ACKED', acked_at=?, ack_note=? "
                    'WHERE project_id=? AND message_id=? AND recipient_instance=?',
                    (now, (str(note)[:256] if note else None), pid, mid, rcpt),
                )
            return dict(status='ACKED', project_id=pid, message_id=mid,
                        recipient=rcpt, handler_session=eff_hs, handler_epoch=eff_he,
                        acked_at=now, schema_version=SCHEMA_VERSION)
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
                                     authorization=None, workspace=None, decision_id=None,
                                     notify_chiefs=(), scope_level=None,
                                     _simulate_outbox_interrupt=False):
    """Verify an authoritative `review_records.py` approval receipt against operator authorization,
    project into `decision_refs` with `VERIFIED_HUMAN` provenance, enqueue an idempotent outbox entry,
    and deliver `DECISION_UPDATE` Mailbox notifications to affected Chiefs (A2 / G4).
    """
    from goal_loop_v2.review_records import verify_approved_decision_record

    pid = stable_id(project_id, 'project_id')
    if scope_level is not None:
        require(scope_level in ('goal', 'project', 'task'), f'invalid scope_level: {scope_level}')

    # Resolve canonical project workspace from SQLite if caller did not pass workspace explicitly.
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    verified = verify_approved_decision_record(
        approval_file=approval_file,
        expected_project=pid,
        authorization=authorization,
        workspace=eff_ws,
        decision_id=decision_id,
        expected_scope_level=scope_level,
    )
    did = stable_id(verified['decision_id'], 'decision_id')
    eff_scope_level = verified['scope_level']
    eff_scope_ref = verified['scope_ref']
    rev = int(verified['revision'])
    csha = verified['content_sha256']
    supersedes = verified['supersedes']
    approval_ref = verified['approval_ref']
    now = utc_now()
    mid = f"dec-{did}-r{rev}-{csha[:8]}"
    outbox_id = f"out-{did}-r{rev}-{csha[:8]}"

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')

            # Reject stale revision replay when a newer verified (human or policy) revision already exists for (pid, did).
            max_row = c.execute(
                "SELECT MAX(revision) AS max_rev FROM decision_refs "
                "WHERE project_id=? AND decision_id=? AND trust_status IN ('VERIFIED_HUMAN', 'POLICY_AUTHORIZED')",
                (pid, did),
            ).fetchone()
            if max_row and max_row['max_rev'] is not None and rev < int(max_row['max_rev']):
                raise ValueError(
                    f"STALE_REVISION_REPLAY: incoming revision {rev} < existing revision {max_row['max_rev']} for {did}"
                )

            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, rev),
            ).fetchone()
            if ex is not None:
                if ex['content_sha256'] != csha:
                    return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did,
                                revision=rev, existing_sha256=ex['content_sha256'], incoming_sha256=csha)
                if ex['status'] in ('SUPERSEDED', 'REVOKED') and verified['status'] == 'APPROVED':
                    raise ValueError(
                        f"REVOKED_OR_SUPERSEDED_DECISION_IMMUTABLE: {did}@r{rev} is {ex['status']} and cannot revert to APPROVED"
                    )
                # Re-verify quarantined legacy row if exact content digest matches trusted approval!
                if ex['trust_status'] != 'VERIFIED_HUMAN':
                    c.execute(
                        "UPDATE decision_refs SET trust_status='VERIFIED_HUMAN', approver=?, principal=?, "
                        "decision_summary=?, evidence_refs_json=?, observed_at=? "
                        "WHERE project_id=? AND decision_id=? AND revision=?",
                        (verified['approver'], verified['principal'], verified['decision_summary'],
                         json.dumps(verified['evidence_refs'], ensure_ascii=False), now, pid, did, rev),
                    )
                    proj_status = 'REVERIFIED'
                else:
                    proj_status = 'UNCHANGED'
            else:
                if supersedes:
                    sup_rows = c.execute(
                        "SELECT decision_id, scope_level, scope_ref, status FROM decision_refs "
                        "WHERE project_id=? AND decision_id=?",
                        (pid, str(supersedes)),
                    ).fetchall()
                    for sr in sup_rows:
                        if sr['scope_level'] != eff_scope_level or sr['scope_ref'] != eff_scope_ref:
                            raise ValueError(
                                f"CROSS_SCOPE_SUPERSEDE_REJECTED: {did} ({eff_scope_level}:{eff_scope_ref}) "
                                f"cannot supersede {supersedes} ({sr['scope_level']}:{sr['scope_ref']})"
                            )
                    c.execute(
                        "UPDATE decision_refs SET status='SUPERSEDED' "
                        "WHERE project_id=? AND decision_id=? AND scope_level=? AND scope_ref=? AND status='APPROVED'",
                        (pid, str(supersedes), eff_scope_level, eff_scope_ref),
                    )
                # Newer verified human revision ALWAYS supersedes older human or policy revisions in same scope (G3/DE-05).
                superseded_policy = False
                if verified['status'] == 'APPROVED':
                    pol_prev = c.execute(
                        "SELECT 1 FROM decision_refs WHERE project_id=? AND decision_id=? "
                        "AND scope_level=? AND scope_ref=? AND revision < ? AND status='APPROVED' "
                        "AND trust_status='POLICY_AUTHORIZED'",
                        (pid, did, eff_scope_level, eff_scope_ref, rev),
                    ).fetchone()
                    superseded_policy = pol_prev is not None
                    c.execute(
                        "UPDATE decision_refs SET status='SUPERSEDED' "
                        "WHERE project_id=? AND decision_id=? AND scope_level=? AND scope_ref=? AND revision < ? AND status='APPROVED'",
                        (pid, did, eff_scope_level, eff_scope_ref, rev),
                    )
                c.execute(
                    'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                    'status, trust_status, proof_kind, approval_ref, approver, principal, decision_summary, '
                    'evidence_refs_json, supersedes, content_sha256, authority_path, observed_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, did, eff_scope_level, eff_scope_ref, rev, verified['status'],
                     'VERIFIED_HUMAN', 'VERIFIED_HUMAN', approval_ref, verified['approver'], verified['principal'],
                     verified['decision_summary'], json.dumps(verified['evidence_refs'], ensure_ascii=False),
                     supersedes, csha, verified['authority_path'], now),
                )
                proj_status = 'PROJECTED'

            if notify_chiefs:
                targets = sorted({stable_id(t, 'chief_instance') for t in notify_chiefs})
            else:
                targets = [
                    r['agent_instance_id'] for r in c.execute(
                        "SELECT agent_instance_id FROM agents WHERE project_id=? AND role='chief' AND COALESCE(read_only, 0)=0",
                        (pid,),
                    ).fetchall()
                ]
            if targets:
                c.execute(
                    'INSERT OR IGNORE INTO decision_outbox(outbox_id, project_id, decision_id, revision, '
                    'content_sha256, targets_json, message_id, status, attempts, created_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)',
                    (outbox_id, pid, did, rev, csha, json.dumps(targets), mid, 'PENDING', now),
                )
            return dict(
                status=proj_status, project_id=pid, decision_id=did,
                revision=rev, scope_level=eff_scope_level, scope_ref=eff_scope_ref,
                trust_status='VERIFIED_HUMAN', approver=verified['approver'], principal=verified['principal'],
                decision_summary=verified['decision_summary'], evidence_refs=verified['evidence_refs'],
                supersedes=supersedes, content_sha256=csha, targets=targets,
                outbox_id=outbox_id if targets else None,
            )
        res = write_tx(con, op)
    finally:
        con.close()

    if res['status'] == 'DECISION_CONFLICT':
        return res

    if res['targets'] and not _simulate_outbox_interrupt:
        flushed = flush_decision_outbox(home, pid, outbox_id=outbox_id, review_id=verified.get('review_id'))
        if flushed['delivered']:
            res['notification'] = flushed['delivered'][0]['message']
    elif res['targets'] and _simulate_outbox_interrupt:
        res['outbox_status'] = 'PENDING_REPLAY'

    res['authority'] = 'reference_only'
    res['schema_version'] = SCHEMA_VERSION
    return res


def flush_decision_outbox(home, project_id, *, outbox_id=None, review_id=None):
    """Idempotently deliver pending `decision_outbox` entries to Chief mailboxes (A2 reliable outbox)."""
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if outbox_id:
            rows = [dict(r) for r in con.execute(
                "SELECT o.*, d.scope_level, d.scope_ref, d.approval_ref, d.approver, d.principal, "
                "d.decision_summary, d.supersedes, d.authority_path, d.evidence_refs_json "
                "FROM decision_outbox o JOIN decision_refs d "
                "ON d.project_id=o.project_id AND d.decision_id=o.decision_id AND d.revision=o.revision "
                "WHERE o.project_id=? AND o.outbox_id=? AND o.status!='DELIVERED'",
                (pid, outbox_id),
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                "SELECT o.*, d.scope_level, d.scope_ref, d.approval_ref, d.approver, d.principal, "
                "d.decision_summary, d.supersedes, d.authority_path, d.evidence_refs_json "
                "FROM decision_outbox o JOIN decision_refs d "
                "ON d.project_id=o.project_id AND d.decision_id=o.decision_id AND d.revision=o.revision "
                "WHERE o.project_id=? AND o.status!='DELIVERED' ORDER BY o.created_at",
                (pid,),
            ).fetchall()]
    finally:
        con.close()

    delivered = []
    for row in rows:
        targets = json.loads(row['targets_json'])
        if not targets:
            continue
        msg = send_message(
            home, pid,
            sender_instance='review-records-sync', sender_role='system',
            recipients=targets,
            kind='DECISION_UPDATE',
            subject=f"Decision {row['decision_id']} (rev {row['revision']}) [{row['scope_level']}:{row['scope_ref']}]",
            body={
                'decision_id': row['decision_id'], 'revision': row['revision'],
                'scope_level': row['scope_level'], 'scope_ref': row['scope_ref'],
                'decision': row['decision_summary'] or '',
                'approver': row['approver'], 'principal': row['principal'],
                'approval_ref': row['approval_ref'], 'supersedes': row['supersedes'],
                'evidence_refs': json.loads(row['evidence_refs_json'] or '[]'),
                'content_sha256': row['content_sha256'], 'authority_path': row['authority_path'],
                'trust_status': 'VERIFIED_HUMAN',
            },
            authority_origin='trusted_human',
            ref_decision_id=row['decision_id'],
            ref_review_id=review_id,
            message_id=row['message_id'],
            _trusted_sync=True,
        )
        now = utc_now()
        con_w = connect(home, readonly=False)
        try:
            def mark(c):
                c.execute(
                    "UPDATE decision_outbox SET status='DELIVERED', attempts=attempts+1, delivered_at=?, last_error=NULL "
                    "WHERE outbox_id=?",
                    (now, row['outbox_id']),
                )
            write_tx(con_w, mark)
        finally:
            con_w.close()
        delivered.append(dict(outbox_id=row['outbox_id'], message=msg))
    return dict(status='OK', project_id=pid, delivered_count=len(delivered), delivered=delivered)
