"""Read-only importers from legacy JSON/JSONL authorities into SQLite R2 projection.

Guarantees:
  - Never modifies any legacy source file.
  - Rejects symlinks.
  - Deduplicates identical events by (project_id, source_name, event_id); raises explicit
    conflict error if the same event_id arrives with a different payload SHA-256.
  - Detects trailing truncated JSONL line and keeps cursor BEFORE the partial line.
  - Detects file truncation or inode rotation and reports SOURCE_ROTATED_OR_TRUNCATED
    without silently dropping previously imported history.
  - Updates projection rows and import_cursors in a single SQLite transaction.
"""
import hashlib
import json
import os
from pathlib import Path

from tt_build.project import require
from .store import connect, sha256_bytes, stable_id, utc_now, write_tx

MAX_SUMMARY_BYTES = 1024


def _check_regular(path):
    p = Path(path)
    require(p.is_absolute() and not p.is_symlink() and p.is_file(), f'expected regular non-symlink file: {p}')
    return p


def _truncate_summary(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    if len(raw.encode('utf-8')) <= MAX_SUMMARY_BYTES:
        return raw
    slim = {k: obj[k] for k in ('kind', 'at', 'session', 'task_id', 'code', 'state', 'action') if k in obj}
    return json.dumps(slim, ensure_ascii=False, sort_keys=True)[:MAX_SUMMARY_BYTES]


def _file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def import_events_jsonl(home, project_id, source_path, *, source_name='runtime_events'):
    pid = stable_id(project_id, 'project_id')
    sname = stable_id(source_name, 'source_name')
    p = _check_regular(source_path)
    st = p.stat()
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            proj = c.execute('SELECT project_id FROM projects WHERE project_id=?', (pid,)).fetchone()
            require(proj is not None, 'unknown project_id')
            cur = c.execute(
                'SELECT * FROM import_cursors WHERE project_id=? AND source_name=?',
                (pid, sname),
            ).fetchone()
            prev_offset = cur['byte_offset'] if cur else 0
            prev_inode = cur['source_inode'] if cur else None
            imported = cur['imported_count'] if cur else 0
            errors = cur['error_count'] if cur else 0
            rotated = False
            if cur is not None and (prev_inode != st.st_ino or st.st_size < prev_offset):
                rotated = True
                start_offset = 0
            else:
                start_offset = prev_offset

            raw = p.read_bytes()
            slice_bytes = raw[start_offset:]
            pos = start_offset
            new_imported = 0
            new_errors = 0
            conflicts = []
            partial_tail = 0

            # Process only newline-terminated lines so a trailing truncated write pauses the cursor safely.
            idx = 0
            while idx < len(slice_bytes):
                nl = slice_bytes.find(b'\n', idx)
                if nl == -1:
                    partial_tail = len(slice_bytes) - idx
                    break
                line_bytes = slice_bytes[idx:nl]
                line_start = pos
                pos += (nl - idx) + 1
                idx = nl + 1
                if not line_bytes.strip():
                    continue
                payload_sha = sha256_bytes(line_bytes)
                try:
                    text = line_bytes.decode('utf-8')
                    obj = json.loads(text)
                    require(isinstance(obj, dict), 'event line must be JSON object')
                except (UnicodeDecodeError, ValueError):
                    new_errors += 1
                    continue

                ev_id = str(obj.get('event_id') or obj.get('id') or f'off:{st.st_ino}:{line_start}:{payload_sha[:12]}')
                existing = c.execute(
                    'SELECT payload_sha256 FROM event_projection '
                    'WHERE project_id=? AND source_name=? AND event_id=?',
                    (pid, sname, ev_id),
                ).fetchone()
                if existing:
                    if existing['payload_sha256'] != payload_sha:
                        conflicts.append({'event_id': ev_id, 'existing_sha256': existing['payload_sha256'],
                                          'new_sha256': payload_sha})
                    continue

                kind = str(obj.get('kind') or obj.get('type') or obj.get('phase') or 'unknown')
                session_id = obj.get('session') or obj.get('session_id') or obj.get('sessionID')
                task_id = obj.get('task_id') or obj.get('task')
                event_at = obj.get('at') or obj.get('timestamp')
                c.execute(
                    'INSERT INTO event_projection(project_id, event_id, source_name, source_offset, '
                    'kind, session_id, task_id, event_at, payload_sha256, summary_json, imported_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, ev_id, sname, line_start, kind,
                     str(session_id) if session_id else None,
                     str(task_id) if task_id else None,
                     str(event_at) if event_at else None,
                     payload_sha, _truncate_summary(obj), now),
                )
                new_imported += 1

            status = (
                'EVENT_ID_CONFLICT' if conflicts
                else 'SOURCE_ROTATED_OR_TRUNCATED' if rotated
                else 'PARTIAL_TAIL' if partial_tail
                else 'DEGRADED' if new_errors
                else 'OK'
            )
            last_err = (
                f'event_id conflicts: {len(conflicts)}' if conflicts
                else 'source file rotated or truncated; re-scanned from 0 without deleting history' if rotated
                else f'trailing partial line ({partial_tail} bytes) awaiting completion' if partial_tail
                else f'skipped {new_errors} malformed/non-UTF-8 lines' if new_errors
                else None
            )
            c.execute(
                'INSERT INTO import_cursors(project_id, source_name, source_path, source_inode, '
                'byte_offset, last_sha256, imported_count, error_count, partial_tail_bytes, '
                'status, last_error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, source_name) DO UPDATE SET '
                'source_path=excluded.source_path, source_inode=excluded.source_inode, '
                'byte_offset=excluded.byte_offset, last_sha256=excluded.last_sha256, '
                'imported_count=excluded.imported_count, error_count=excluded.error_count, '
                'partial_tail_bytes=excluded.partial_tail_bytes, status=excluded.status, '
                'last_error=excluded.last_error, updated_at=excluded.updated_at',
                (pid, sname, str(p), st.st_ino, pos, sha256_bytes(raw[:pos]),
                 imported + new_imported, errors + new_errors, partial_tail,
                 status, last_err, now),
            )
            return dict(
                status=status,
                project_id=pid,
                source_name=sname,
                new_imported=new_imported,
                new_errors=new_errors,
                partial_tail_bytes=partial_tail,
                byte_offset=pos,
                rotated_or_truncated=rotated,
                conflicts=conflicts,
            )

        return write_tx(con, op)
    finally:
        con.close()


def import_task_guard(home, project_id, source_path, *, source_name='task_guard'):
    pid = stable_id(project_id, 'project_id')
    sname = stable_id(source_name, 'source_name')
    p = _check_regular(source_path)
    raw = p.read_bytes()
    file_sha = sha256_bytes(raw)
    data = json.loads(raw.decode('utf-8'))
    require(isinstance(data, dict) and isinstance(data.get('tasks'), dict), 'invalid task-guard ledger')
    now = utc_now()
    st = p.stat()

    con = connect(home, readonly=False)
    try:
        def op(c):
            require(c.execute('SELECT project_id FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            tasks_upserted = 0
            for tid, t in data['tasks'].items():
                if not isinstance(t, dict):
                    continue
                t_sha = sha256_bytes(json.dumps(t, sort_keys=True).encode('utf-8'))
                rej = t.get('rejections')
                owner_sess = t.get('owner_session')
                state = 'REPLAN_REQUIRED' if (isinstance(rej, int) and rej >= 3) else (
                    'DELEGATED' if t.get('owner_role') and owner_sess else (
                        'PENDING_RECEIPT' if t.get('owner_role') else 'OBSERVED'
                    )
                )
                c.execute(
                    'INSERT INTO task_projection(project_id, task_id, goal_id, plan_version, '
                    'owner_role, owner_session, delegated_by, state, dispatch_state, rejections, '
                    'total_rejections, source_name, source_version, observed_at, payload_sha256) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, task_id, source_name) DO UPDATE SET '
                    'goal_id=excluded.goal_id, plan_version=excluded.plan_version, '
                    'owner_role=excluded.owner_role, owner_session=excluded.owner_session, '
                    'delegated_by=excluded.delegated_by, state=excluded.state, '
                    'rejections=excluded.rejections, total_rejections=excluded.total_rejections, '
                    'source_version=excluded.source_version, observed_at=excluded.observed_at, '
                    'payload_sha256=excluded.payload_sha256',
                    (pid, str(tid), t.get('goal_id'), t.get('plan_version') or t.get('plan'),
                     t.get('owner_role'), owner_sess, t.get('delegated_by'), state,
                     rej, t.get('total_rejections'), sname, str(data.get('version', 'unknown')),
                     now, t_sha),
                )
                tasks_upserted += 1
            sessions_upserted = 0
            for sid, s in (data.get('sessions') or {}).items():
                if not isinstance(s, dict):
                    continue
                c.execute(
                    'INSERT INTO sessions(project_id, session_id, agent_instance_id, role, '
                    'parent_session_id, task_id, goal_id, status, observed_at, source) '
                    'VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, session_id) DO UPDATE SET '
                    'role=excluded.role, parent_session_id=excluded.parent_session_id, '
                    'task_id=excluded.task_id, goal_id=excluded.goal_id, '
                    'observed_at=excluded.observed_at, source=excluded.source',
                    (pid, str(sid), s.get('agent'), s.get('parent_session_id'),
                     s.get('task_id'), s.get('goal_id'), 'OBSERVED', now, sname),
                )
                sessions_upserted += 1
            c.execute(
                'INSERT INTO import_cursors(project_id, source_name, source_path, source_inode, '
                'byte_offset, last_sha256, imported_count, error_count, partial_tail_bytes, '
                'status, last_error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?) '
                'ON CONFLICT(project_id, source_name) DO UPDATE SET '
                'source_path=excluded.source_path, source_inode=excluded.source_inode, '
                'byte_offset=excluded.byte_offset, last_sha256=excluded.last_sha256, '
                'imported_count=excluded.imported_count, status=excluded.status, '
                'last_error=NULL, updated_at=excluded.updated_at',
                (pid, sname, str(p), st.st_ino, st.st_size, file_sha, tasks_upserted, 'OK', now),
            )
            return dict(status='OK', project_id=pid, source_name=sname,
                        tasks_upserted=tasks_upserted, sessions_upserted=sessions_upserted,
                        source_sha256=file_sha, authority='legacy_read_only')
        return write_tx(con, op)
    finally:
        con.close()


def import_dispatch_ledger(home, project_id, source_path, *, source_name='dispatch_state'):
    pid = stable_id(project_id, 'project_id')
    sname = stable_id(source_name, 'source_name')
    p = _check_regular(source_path)
    raw = p.read_bytes()
    file_sha = sha256_bytes(raw)
    data = json.loads(raw.decode('utf-8'))
    require(isinstance(data, dict) and isinstance(data.get('dispatches'), dict), 'invalid dispatch ledger')
    now = utc_now()
    st = p.stat()

    con = connect(home, readonly=False)
    try:
        def op(c):
            require(c.execute('SELECT project_id FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            count = 0
            for did, d in data['dispatches'].items():
                if not isinstance(d, dict):
                    continue
                tid = str(d.get('task_id') or did)
                d_sha = sha256_bytes(json.dumps(d, sort_keys=True).encode('utf-8'))
                c.execute(
                    'INSERT INTO task_projection(project_id, task_id, goal_id, plan_version, '
                    'owner_role, owner_session, delegated_by, state, dispatch_state, rejections, '
                    'total_rejections, source_name, source_version, observed_at, payload_sha256) '
                    'VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, task_id, source_name) DO UPDATE SET '
                    'goal_id=excluded.goal_id, owner_role=excluded.owner_role, '
                    'owner_session=excluded.owner_session, delegated_by=excluded.delegated_by, '
                    'state=excluded.state, dispatch_state=excluded.dispatch_state, '
                    'source_version=excluded.source_version, observed_at=excluded.observed_at, '
                    'payload_sha256=excluded.payload_sha256',
                    (pid, tid, d.get('goal_id'), d.get('agent'), d.get('child_session_id'),
                     d.get('parent_session_id'), str(d.get('state') or 'UNKNOWN'),
                     str(d.get('state') or 'UNKNOWN'), sname, str(data.get('version', 'unknown')),
                     now, d_sha),
                )
                count += 1
            c.execute(
                'INSERT INTO import_cursors(project_id, source_name, source_path, source_inode, '
                'byte_offset, last_sha256, imported_count, error_count, partial_tail_bytes, '
                'status, last_error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?) '
                'ON CONFLICT(project_id, source_name) DO UPDATE SET '
                'source_path=excluded.source_path, source_inode=excluded.source_inode, '
                'byte_offset=excluded.byte_offset, last_sha256=excluded.last_sha256, '
                'imported_count=excluded.imported_count, status=excluded.status, '
                'last_error=NULL, updated_at=excluded.updated_at',
                (pid, sname, str(p), st.st_ino, st.st_size, file_sha, count, 'OK', now),
            )
            return dict(status='OK', project_id=pid, source_name=sname,
                        dispatches_upserted=count, source_sha256=file_sha, authority='legacy_read_only')
        return write_tx(con, op)
    finally:
        con.close()


def import_build_receipt(home, project_id, receipt_path):
    pid = stable_id(project_id, 'project_id')
    p = _check_regular(receipt_path)
    raw = p.read_bytes()
    r_sha = sha256_bytes(raw)
    data = json.loads(raw.decode('utf-8'))
    require(isinstance(data, dict) and data.get('run_id') and data.get('task'), 'invalid build receipt')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            require(c.execute('SELECT project_id FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            c.execute(
                'INSERT INTO build_receipt_refs(project_id, receipt_id, task_id, commit_sha, '
                'execution_status, candidate_status, evidence_status, acceptance_eligible, '
                'log_sha256, receipt_sha256, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, receipt_id) DO UPDATE SET '
                'observed_at=excluded.observed_at',
                (pid, str(data['run_id']), str(data['task']), data.get('commit'),
                 data.get('execution_status') or data.get('status'),
                 data.get('candidate_status'), data.get('evidence_status'),
                 int(bool(data.get('acceptance_eligible', False))),
                 data.get('log_sha256'), r_sha, now),
            )
            return dict(status='OK', project_id=pid, receipt_id=str(data['run_id']),
                        receipt_sha256=r_sha, authority='projection_only')
        return write_tx(con, op)
    finally:
        con.close()
