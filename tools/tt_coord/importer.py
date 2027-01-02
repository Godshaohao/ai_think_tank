"""Read-only importers from trusted registered sources into SQLite R2.1 projection (schema v2).

Guarantees (P0R-02..P0R-09):
  - Never modifies any source file.
  - Enforces operator-registered sources bound to project_id/worktree_id (P0R-03).
  - Keys projections, cursors, and event uniqueness by source_id (P0R-02).
  - Normalizes real Runtime camelCase + legacy snake_case event fields with alias conflict detection (P0R-04).
  - Tracks Cargo v2 receipt progression and rejects rollbacks / terminal content conflicts (P0R-05).
  - Marks vanished snapshot rows NOT_OBSERVED and preserves prior generation on corrupt snapshots (P0R-07).
  - Detects same-inode same-length JSONL rewrites via out-of-transaction streaming prefix SHA-256 (P0R-08).
  - Streams JSONL outside BEGIN IMMEDIATE in bounded batches with cursor revision CAS & BUSY backoff (P0R-09).
"""
import hashlib
import json
import os
from pathlib import Path
import time

from tt_build.project import require
from .store import (
    _require_schema_v2,
    assert_no_symlink_components,
    connect,
    open_regular_nofollow,
    sha256_bytes,
    stable_id,
    utc_now,
    validate_runtime_source_path,
    write_tx,
)

MAX_SUMMARY_BYTES = 1024
STREAM_CHUNK_BYTES = 65536
EVENT_BATCH_SIZE = 500
MAX_LINE_BYTES = 1024 * 1024  # 1 MiB safety bound per JSONL line

RECEIPT_STATE_RANK = {
    'REGISTERED': 0,
    'UNKNOWN': 0,
    'QUEUED': 1,
    'RUNNING': 2,
    'AVAILABLE': 2,
    'PASS': 3,
    'FAIL': 3,
    'ERROR': 3,
    'TIMEOUT': 3,
    'CANCELLED': 3,
    'BLOCKED': 3,
}


def _truncate_summary(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    if len(raw.encode('utf-8')) <= MAX_SUMMARY_BYTES:
        return raw
    slim = {
        k: obj[k]
        for k in ('kind', 'at', 'session', 'sessionId', 'parentSessionId', 'childSessionId',
                  'task_id', 'taskId', 'goal_id', 'goalId', 'dispatchId', 'dispatch_id',
                  'code', 'state', 'from', 'to', 'action', 'reason', 'alias_conflicts')
        if k in obj
    }
    encoded = json.dumps(slim, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode('utf-8')) <= MAX_SUMMARY_BYTES:
        return encoded
    # Keep summary guaranteed valid UTF-8 JSON without slicing mid-token.
    minimal = {
        'kind': str(obj.get('kind') or 'unknown')[:64],
        'truncated': True,
        'original_bytes': len(raw.encode('utf-8')),
    }
    return json.dumps(minimal, ensure_ascii=False, sort_keys=True)


def _pick_alias(obj, keys, label, conflicts):
    found = {}
    for k in keys:
        if k in obj and obj[k] is not None and obj[k] != '':
            v = str(obj[k])
            found[k] = v
    if not found:
        return None
    uniq = set(found.values())
    if len(uniq) > 1:
        conflicts.append({'field': label, 'values': found})
        return None
    return next(iter(uniq))


def normalize_runtime_event(obj, *, source_id, source_generation, line_start, payload_sha):
    """Normalize real dispatch.mjs camelCase and legacy snake_case events (P0R-04)."""
    alias_conflicts = []
    task_id = _pick_alias(obj, ('task_id', 'taskId', 'task'), 'task_id', alias_conflicts)
    goal_id = _pick_alias(obj, ('goal_id', 'goalId', 'goal'), 'goal_id', alias_conflicts)
    dispatch_id = _pick_alias(obj, ('dispatch_id', 'dispatchId'), 'dispatch_id', alias_conflicts)
    parent_sid = _pick_alias(obj, ('parent_session_id', 'parentSessionId', 'parentID'), 'parent_session_id', alias_conflicts)
    child_sid = _pick_alias(obj, ('child_session_id', 'childSessionId'), 'child_session_id', alias_conflicts)
    session_id = _pick_alias(obj, ('session', 'session_id', 'sessionID'), 'session_id', alias_conflicts)
    role = _pick_alias(obj, ('agent', 'role'), 'role', alias_conflicts)
    host_id = _pick_alias(obj, ('hostInstanceId', 'host_instance_id', 'hostInstanceID'), 'host_instance_id', alias_conflicts)
    kind = str(obj.get('kind') or obj.get('type') or obj.get('phase') or 'unknown')
    event_at = obj.get('at') or obj.get('timestamp')

    # Never treat generic entity `id` on dispatch/task events as global event_id.
    raw_ev_id = obj.get('event_id')
    if isinstance(raw_ev_id, str) and raw_ev_id:
        ev_id = raw_ev_id
        ev_origin = 'explicit'
    elif (
        isinstance(obj.get('id'), str)
        and obj['id']
        and 'dispatchId' not in obj
        and 'dispatch_id' not in obj
        and 'from' not in obj
        and 'to' not in obj
    ):
        ev_id = obj['id']
        ev_origin = 'explicit'
    else:
        ev_id = f'src:{source_id}:g{source_generation}:o{line_start}:{payload_sha[:16]}'
        ev_origin = 'derived'

    summary_obj = dict(obj)
    if alias_conflicts:
        summary_obj['alias_conflicts'] = alias_conflicts

    return dict(
        event_id=ev_id,
        event_id_origin=ev_origin,
        kind=kind,
        host_instance_id=host_id,
        session_id=session_id,
        parent_session_id=parent_sid,
        child_session_id=child_sid,
        role=role,
        task_id=task_id,
        goal_id=goal_id,
        dispatch_id=dispatch_id,
        event_at=str(event_at) if event_at else None,
        summary_json=_truncate_summary(summary_obj),
        has_alias_conflict=bool(alias_conflicts),
    )


def _resolve_source(con, project_id, source_kind, *, source_id=None, source_path=None):
    _require_schema_v2(con)
    proj = con.execute('SELECT * FROM projects WHERE project_id=?', (project_id,)).fetchone()
    require(proj is not None, 'unknown project_id')

    if source_id:
        sid = stable_id(source_id, 'source_id')
        src = con.execute('SELECT * FROM sources WHERE source_id=?', (sid,)).fetchone()
        require(src is not None, f'unknown source_id: {sid}')
        require(src['project_id'] == project_id, 'SOURCE_PROJECT_MISMATCH: source belongs to a different project')
        require(src['source_kind'] == source_kind,
                f"source_kind mismatch (registered={src['source_kind']}, requested={source_kind})")
        if source_path is not None:
            raw_p = Path(source_path)
            require(raw_p.is_absolute(), 'source path must be absolute')
            require(str(raw_p) == src['canonical_path'], 'source path does not match registered canonical_path')
    else:
        require(source_path is not None, 'require either --source-id or registered --source path')
        raw_p = Path(source_path)
        require(raw_p.is_absolute(), 'source path must be absolute')
        require('..' not in raw_p.parts, 'source path must not contain ..')
        # Check if this path belongs to another project explicitly for clearer error
        other = con.execute(
            'SELECT project_id FROM sources WHERE project_id!=? AND canonical_path=?',
            (project_id, str(raw_p)),
        ).fetchone()
        if other is not None:
            raise ValueError(f"SOURCE_PROJECT_MISMATCH: path registered under project {other['project_id']}")
        src = con.execute(
            'SELECT * FROM sources WHERE project_id=? AND source_kind=? AND canonical_path=?',
            (project_id, source_kind, str(raw_p)),
        ).fetchone()
        require(src is not None,
                'SOURCE_NOT_REGISTERED: register the source via `tt coord register-source` before importing')

    require(src['status'] in ('ACTIVE', 'LEGACY_MIGRATED'),
            f"source status={src['status']} requires operator re-registration/reimport")

    wt = None
    if src['worktree_id']:
        wt = con.execute(
            'SELECT * FROM worktrees WHERE project_id=? AND worktree_id=?',
            (project_id, src['worktree_id']),
        ).fetchone()
        require(wt is not None, 'bound worktree missing from registry')
    return dict(src), (dict(wt) if wt else None)


def _open_bound_file(src, wt, path=None):
    target = Path(path) if path is not None else Path(src['canonical_path'])
    if wt is not None:
        validate_runtime_source_path(wt['canonical_root'], target)
    else:
        require(not target.is_symlink(), f'symlink refused: {target}')
    fd, st = open_regular_nofollow(target)
    return fd, st, target


def _stream_prefix_sha256(fd, end_offset):
    """Stream bytes [0:end_offset] outside any DB transaction to verify prefix integrity (P0R-08)."""
    h = hashlib.sha256()
    anchors = []
    os.lseek(fd, 0, os.SEEK_SET)
    remaining = end_offset
    pos = 0
    while remaining > 0:
        to_read = min(STREAM_CHUNK_BYTES, remaining)
        chunk = os.read(fd, to_read)
        if not chunk:
            break
        h.update(chunk)
        if len(chunk) == STREAM_CHUNK_BYTES or remaining - len(chunk) == 0:
            anchors.append({'offset': pos, 'len': len(chunk), 'sha256': hashlib.sha256(chunk).hexdigest()[:16]})
        pos += len(chunk)
        remaining -= len(chunk)
    # Keep at most 32 evenly spaced anchors plus the tail anchor
    if len(anchors) > 32:
        step = max(1, len(anchors) // 31)
        anchors = anchors[::step][:31] + [anchors[-1]]
    return h.hexdigest(), anchors


def _iter_line_batches(fd, start_offset, batch_size=EVENT_BATCH_SIZE):
    """Yield (line_start, line_bytes, next_offset) in bounded batches, stopping cleanly before any partial tail."""
    os.lseek(fd, start_offset, os.SEEK_SET)
    buf = b''
    pos = start_offset
    batch = []
    while True:
        chunk = os.read(fd, STREAM_CHUNK_BYTES)
        if not chunk:
            break
        buf += chunk
        search_from = 0
        while True:
            nl = buf.find(b'\n', search_from)
            if nl == -1:
                break
            line = buf[search_from:nl]
            line_start = pos
            pos += (nl - search_from) + 1
            search_from = nl + 1
            batch.append((line_start, line, pos))
            if len(batch) >= batch_size:
                yield batch, 0
                batch = []
        buf = buf[search_from:]
        if len(buf) > MAX_LINE_BYTES:
            raise ValueError(f'JSONL line exceeds MAX_LINE_BYTES ({MAX_LINE_BYTES}) at offset {pos}')
    partial_tail = len(buf)
    if batch or partial_tail:
        yield batch, partial_tail


def _record_degraded_cursor(con, pid, sid, sname, spath, dev, ino, err_msg, *, conflict=False):
    now = utc_now()

    def op(c):
        cur = c.execute(
            'SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)
        ).fetchone()
        if cur:
            c.execute(
                'UPDATE import_cursors SET error_count=error_count+1, '
                'conflict_flag=CASE WHEN ? THEN 1 ELSE conflict_flag END, '
                'status=?, last_error=?, updated_at=? WHERE project_id=? AND source_id=?',
                (1 if conflict else 0, 'CONFLICT_REWRITE' if conflict else 'DEGRADED', err_msg, now, pid, sid),
            )
        else:
            c.execute(
                'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                'conflict_flag, status, last_error, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, 1, 0, 1, 0, NULL, NULL, NULL, 0, 1, 0, ?, ?, ?, ?)',
                (pid, sid, sname, str(spath), dev, ino, 1 if conflict else 0,
                 'CONFLICT_REWRITE' if conflict else 'DEGRADED', err_msg, now),
            )
    write_tx(con, op)


def import_events_jsonl(home, project_id, source_path=None, *, source_id=None, source_name=None,
                        batch_size=EVENT_BATCH_SIZE):
    pid = stable_id(project_id, 'project_id')
    t0 = time.monotonic()
    stats = {'busy_retries': 0, 'tx_ms': 0.0, 'batches_committed': 0, 'cas_retries': 0}

    con = connect(home, readonly=False)
    fd = None
    try:
        src, wt = _resolve_source(con, pid, 'events', source_id=source_id, source_path=source_path)
        sid = src['source_id']
        sname = source_name or src['alias'] or 'runtime_events'
        fd, st, target = _open_bound_file(src, wt)

        total_new_imported = 0
        total_new_errors = 0
        total_alias_conflicts = 0
        all_conflicts = []
        partial_tail = 0
        rotated_any = False
        final_pos = 0
        final_gen = src['generation']
        final_conflict_flag = 0

        for cas_round in range(256):
            cur = con.execute(
                'SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)
            ).fetchone()
            cur_rev = cur['cursor_revision'] if cur else 0
            prev_offset = cur['byte_offset'] if cur else 0
            prev_inode = cur['source_inode'] if cur else None
            prev_prefix = cur['prefix_sha256'] if cur else None
            gen = cur['generation'] if cur else src['generation']
            final_conflict_flag = cur['conflict_flag'] if cur else 0

            rotated = False
            if cur is not None and (prev_inode != st.st_ino or st.st_size < prev_offset):
                rotated = True
                rotated_any = True
                gen += 1
                start_offset = 0
                running_sha = hashlib.sha256()
            else:
                start_offset = prev_offset
                # P0R-08: Verify prefix SHA-256 OUTSIDE transaction on same inode!
                if cur is not None and prev_offset > 0 and prev_prefix is not None:
                    actual_prefix, _ = _stream_prefix_sha256(fd, prev_offset)
                    if actual_prefix != prev_prefix:
                        _record_degraded_cursor(
                            con, pid, sid, sname, target, st.st_dev, st.st_ino,
                            f'same-inode rewrite detected before offset {prev_offset} '
                            f'(expected {prev_prefix[:12]}, got {actual_prefix[:12]})',
                            conflict=True,
                        )
                        return dict(
                            status='CONFLICT_REWRITE',
                            project_id=pid,
                            source_id=sid,
                            source_name=sname,
                            new_imported=total_new_imported,
                            new_errors=total_new_errors,
                            byte_offset=prev_offset,
                            conflict_flag=1,
                            stats=stats,
                        )
                running_sha = hashlib.sha256()
                if start_offset > 0:
                    os.lseek(fd, 0, os.SEEK_SET)
                    rem = start_offset
                    while rem > 0:
                        c = os.read(fd, min(STREAM_CHUNK_BYTES, rem))
                        if not c:
                            break
                        running_sha.update(c)
                        rem -= len(c)

            final_pos = start_offset
            final_gen = gen
            cas_missed = False

            for batch, tail in _iter_line_batches(fd, start_offset, batch_size=batch_size):
                partial_tail = tail
                parsed_rows = []
                batch_errors = 0
                batch_alias_conflicts = 0
                batch_end_pos = final_pos

                for line_start, line_bytes, next_pos in batch:
                    running_sha.update(line_bytes + b'\n')
                    batch_end_pos = next_pos
                    if not line_bytes.strip():
                        continue
                    payload_sha = sha256_bytes(line_bytes)
                    try:
                        text = line_bytes.decode('utf-8')
                        obj = json.loads(text)
                        require(isinstance(obj, dict), 'event line must be JSON object')
                    except (UnicodeDecodeError, ValueError):
                        batch_errors += 1
                        continue
                    norm = normalize_runtime_event(
                        obj,
                        source_id=sid,
                        source_generation=gen,
                        line_start=line_start,
                        payload_sha=payload_sha,
                    )
                    if norm['has_alias_conflict']:
                        batch_alias_conflicts += 1
                    parsed_rows.append((line_start, payload_sha, norm))

                prefix_hex = running_sha.hexdigest()
                now = utc_now()

                def commit_batch(c, _parsed=parsed_rows, _end=batch_end_pos, _prefix=prefix_hex,
                                 _berr=batch_errors, _tail=tail, _expected_rev=cur_rev,
                                 _gen=gen, _rotated=rotated, _now=now):
                    # Verify cursor revision CAS inside short transaction (P0R-09).
                    existing_cur = c.execute(
                        'SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)
                    ).fetchone()
                    actual_rev = existing_cur['cursor_revision'] if existing_cur else 0
                    if actual_rev != _expected_rev:
                        return {'cas_miss': True}

                    new_imp = 0
                    conflicts = []
                    for line_start, payload_sha, norm in _parsed:
                        ex = c.execute(
                            'SELECT payload_sha256 FROM event_projection '
                            'WHERE project_id=? AND source_id=? AND event_id=?',
                            (pid, sid, norm['event_id']),
                        ).fetchone()
                        if ex:
                            if ex['payload_sha256'] != payload_sha:
                                conflicts.append({
                                    'event_id': norm['event_id'],
                                    'existing_sha256': ex['payload_sha256'],
                                    'new_sha256': payload_sha,
                                })
                            continue
                        c.execute(
                            'INSERT INTO event_projection(project_id, source_id, event_id, event_id_origin, '
                            'source_name, source_generation, source_offset, kind, host_instance_id, '
                            'session_id, parent_session_id, child_session_id, role, task_id, goal_id, '
                            'dispatch_id, event_at, payload_sha256, summary_json, imported_at) '
                            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                            (pid, sid, norm['event_id'], norm['event_id_origin'], sname, _gen, line_start,
                             norm['kind'], norm['host_instance_id'], norm['session_id'],
                             norm['parent_session_id'], norm['child_session_id'], norm['role'],
                             norm['task_id'], norm['goal_id'], norm['dispatch_id'], norm['event_at'],
                             payload_sha, norm['summary_json'], _now),
                        )
                        new_imp += 1

                    has_conflict = bool(conflicts)
                    prev_cflag = existing_cur['conflict_flag'] if existing_cur else 0
                    next_cflag = 1 if (prev_cflag or has_conflict) else 0
                    status = (
                        'EVENT_ID_CONFLICT' if has_conflict
                        else 'SOURCE_ROTATED_OR_TRUNCATED' if _rotated
                        else 'PARTIAL_TAIL' if _tail
                        else 'DEGRADED' if _berr
                        else 'OK'
                    )
                    last_err = (
                        f'event_id conflicts: {len(conflicts)}' if has_conflict
                        else 'source file rotated or truncated; re-scanned from 0 without deleting history' if _rotated
                        else f'trailing partial line ({_tail} bytes) awaiting completion' if _tail
                        else f'skipped {_berr} malformed/non-UTF-8 lines' if _berr
                        else (existing_cur['last_error'] if (existing_cur and next_cflag) else None)
                    )
                    if existing_cur:
                        c.execute(
                            'UPDATE import_cursors SET source_name=?, source_path=?, source_dev=?, source_inode=?, '
                            'generation=?, cursor_revision=cursor_revision+1, byte_offset=?, last_sha256=?, '
                            'prefix_sha256=?, imported_count=imported_count+?, error_count=error_count+?, '
                            'partial_tail_bytes=?, conflict_flag=?, status=?, last_error=?, updated_at=? '
                            'WHERE project_id=? AND source_id=? AND cursor_revision=?',
                            (sname, str(target), st.st_dev, st.st_ino, _gen, _end, _prefix, _prefix,
                             new_imp, _berr, _tail, next_cflag, status, last_err, _now,
                             pid, sid, _expected_rev),
                        )
                    else:
                        c.execute(
                            'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                            'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                            'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                            'conflict_flag, status, last_error, updated_at) '
                            'VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)',
                            (pid, sid, sname, str(target), st.st_dev, st.st_ino, _gen, _end, _prefix, _prefix,
                             new_imp, _berr, _tail, next_cflag, status, last_err, _now),
                        )
                    if _rotated:
                        c.execute('UPDATE sources SET generation=?, source_dev=?, source_inode=?, updated_at=? WHERE source_id=?',
                                  (_gen, st.st_dev, st.st_ino, _now, sid))
                    return {
                        'cas_miss': False,
                        'new_imported': new_imp,
                        'conflicts': conflicts,
                        'new_rev': _expected_rev + 1,
                        'conflict_flag': next_cflag,
                    }

                res = write_tx(con, commit_batch, stats=stats)
                if res['cas_miss']:
                    stats['cas_retries'] += 1
                    cas_missed = True
                    break
                cur_rev = res['new_rev']
                final_pos = batch_end_pos
                final_conflict_flag = res['conflict_flag']
                total_new_imported += res['new_imported']
                total_new_errors += batch_errors
                total_alias_conflicts += batch_alias_conflicts
                all_conflicts.extend(res['conflicts'])
                stats['batches_committed'] += 1

            if not cas_missed:
                # If file had zero new complete lines and cursor didn't exist yet, initialize cursor cleanly.
                if cur is None and stats['batches_committed'] == 0:
                    now = utc_now()

                    def init_cur(c):
                        if c.execute('SELECT 1 FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)).fetchone():
                            return
                        status = 'PARTIAL_TAIL' if partial_tail else 'OK'
                        c.execute(
                            'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                            'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                            'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                            'conflict_flag, status, last_error, updated_at) '
                            'VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, 0, NULL, NULL, NULL, 0, 0, ?, 0, ?, ?, ?)',
                            (pid, sid, sname, str(target), st.st_dev, st.st_ino, gen, partial_tail,
                             status, f'trailing partial line ({partial_tail} bytes) awaiting completion' if partial_tail else None, now),
                        )
                    write_tx(con, init_cur, stats=stats)
                break
        else:
            raise RuntimeError('import_events_jsonl exceeded CAS retry rounds under extreme contention')

        stats['elapsed_ms'] = round((time.monotonic() - t0) * 1000.0, 2)
        stats['tx_ms'] = round(stats['tx_ms'], 2)
        status = (
            'EVENT_ID_CONFLICT' if all_conflicts
            else 'SOURCE_ROTATED_OR_TRUNCATED' if rotated_any
            else 'PARTIAL_TAIL' if partial_tail
            else 'DEGRADED' if total_new_errors
            else 'OK'
        )
        return dict(
            status=status,
            project_id=pid,
            source_id=sid,
            source_name=sname,
            source_generation=final_gen,
            new_imported=total_new_imported,
            new_errors=total_new_errors,
            alias_conflicts=total_alias_conflicts,
            partial_tail_bytes=partial_tail,
            byte_offset=final_pos,
            rotated_or_truncated=rotated_any,
            conflict_flag=final_conflict_flag,
            conflicts=all_conflicts,
            stats=stats,
        )
    finally:
        if fd is not None:
            os.close(fd)
        con.close()


def _read_all_fd(fd):
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        c = os.read(fd, STREAM_CHUNK_BYTES)
        if not c:
            break
        chunks.append(c)
    return b''.join(chunks)


def import_task_guard(home, project_id, source_path=None, *, source_id=None, source_name=None):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=False)
    fd = None
    try:
        src, wt = _resolve_source(con, pid, 'task_guard', source_id=source_id, source_path=source_path)
        sid = src['source_id']
        sname = source_name or src['alias'] or 'task_guard'
        wt_id = src['worktree_id']
        fd, st, target = _open_bound_file(src, wt)
        raw = _read_all_fd(fd)
        file_sha = sha256_bytes(raw)
        try:
            data = json.loads(raw.decode('utf-8'))
            require(isinstance(data, dict) and isinstance(data.get('tasks'), dict), 'invalid task-guard ledger')
        except (UnicodeDecodeError, ValueError) as exc:
            # P0R-07: Preserve prior generation on corrupt snapshot and mark cursor DEGRADED!
            _record_degraded_cursor(con, pid, sid, sname, target, st.st_dev, st.st_ino, f'corrupt snapshot: {exc}')
            return dict(status='DEGRADED', project_id=pid, source_id=sid, source_name=sname,
                        error=str(exc), prior_generation_preserved=True)
        now = utc_now()

        def op(c):
            cur = c.execute(
                'SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)
            ).fetchone()
            snap_gen = (cur['snapshot_generation'] if cur else 0) + 1
            seen_tasks = set()
            tasks_upserted = 0
            for tid, t in data['tasks'].items():
                if not isinstance(t, dict):
                    continue
                tid_s = str(tid)
                seen_tasks.add(tid_s)
                t_sha = sha256_bytes(json.dumps(t, sort_keys=True).encode('utf-8'))
                rej = t.get('rejections')
                owner_sess = t.get('owner_session')
                state = 'REPLAN_REQUIRED' if (isinstance(rej, int) and rej >= 3) else (
                    'DELEGATED' if t.get('owner_role') and owner_sess else (
                        'PENDING_RECEIPT' if t.get('owner_role') else 'OBSERVED'
                    )
                )
                c.execute(
                    'INSERT INTO task_projection(project_id, source_id, task_id, worktree_id, goal_id, '
                    'plan_version, owner_role, owner_session, delegated_by, state, dispatch_state, '
                    'row_state, snapshot_generation, rejections, total_rejections, source_name, '
                    'source_version, observed_at, payload_sha256) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, source_id, task_id) DO UPDATE SET '
                    'worktree_id=excluded.worktree_id, goal_id=excluded.goal_id, '
                    'plan_version=excluded.plan_version, owner_role=excluded.owner_role, '
                    'owner_session=excluded.owner_session, delegated_by=excluded.delegated_by, '
                    'state=excluded.state, row_state=excluded.row_state, '
                    'snapshot_generation=excluded.snapshot_generation, rejections=excluded.rejections, '
                    'total_rejections=excluded.total_rejections, source_name=excluded.source_name, '
                    'source_version=excluded.source_version, observed_at=excluded.observed_at, '
                    'payload_sha256=excluded.payload_sha256',
                    (pid, sid, tid_s, wt_id, t.get('goal_id'), t.get('plan_version') or t.get('plan'),
                     t.get('owner_role'), owner_sess, t.get('delegated_by'), state,
                     'ACTIVE', snap_gen, rej, t.get('total_rejections'), sname,
                     str(data.get('version', 'unknown')), now, t_sha),
                )
                tasks_upserted += 1

            # P0R-07: Mark tasks from THIS source absent from this full snapshot as NOT_OBSERVED (never DONE!).
            stale_tasks = 0
            for prev_row in c.execute(
                "SELECT task_id FROM task_projection WHERE project_id=? AND source_id=? AND row_state='ACTIVE'",
                (pid, sid),
            ).fetchall():
                if prev_row['task_id'] not in seen_tasks:
                    c.execute(
                        "UPDATE task_projection SET row_state='NOT_OBSERVED' "
                        'WHERE project_id=? AND source_id=? AND task_id=?',
                        (pid, sid, prev_row['task_id']),
                    )
                    stale_tasks += 1

            seen_sessions = set()
            sessions_upserted = 0
            for s_key, s in (data.get('sessions') or {}).items():
                if not isinstance(s, dict):
                    continue
                s_id = str(s_key)
                seen_sessions.add(s_id)
                c.execute(
                    'INSERT INTO sessions(project_id, source_id, session_id, host_instance_id, worktree_id, '
                    'agent_instance_id, role, parent_session_id, task_id, goal_id, status, row_state, '
                    'snapshot_generation, observed_at, source) '
                    'VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, source_id, session_id) DO UPDATE SET '
                    'host_instance_id=excluded.host_instance_id, worktree_id=excluded.worktree_id, '
                    'role=excluded.role, parent_session_id=excluded.parent_session_id, '
                    'task_id=excluded.task_id, goal_id=excluded.goal_id, '
                    'row_state=excluded.row_state, snapshot_generation=excluded.snapshot_generation, '
                    'observed_at=excluded.observed_at, source=excluded.source',
                    (pid, sid, s_id, src['host_instance_id'], wt_id, s.get('agent'),
                     s.get('parent_session_id'), s.get('task_id'), s.get('goal_id'),
                     'OBSERVED', 'ACTIVE', snap_gen, now, sname),
                )
                sessions_upserted += 1
            for prev_s in c.execute(
                "SELECT session_id FROM sessions WHERE project_id=? AND source_id=? AND row_state='ACTIVE'",
                (pid, sid),
            ).fetchall():
                if prev_s['session_id'] not in seen_sessions:
                    c.execute(
                        "UPDATE sessions SET row_state='NOT_OBSERVED' "
                        'WHERE project_id=? AND source_id=? AND session_id=?',
                        (pid, sid, prev_s['session_id']),
                    )

            c.execute(
                'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                'conflict_flag, status, last_error, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?, ?, NULL, ?, 0, 0, 0, ?, NULL, ?) '
                'ON CONFLICT(project_id, source_id) DO UPDATE SET '
                'source_name=excluded.source_name, source_path=excluded.source_path, '
                'source_dev=excluded.source_dev, source_inode=excluded.source_inode, '
                'snapshot_generation=excluded.snapshot_generation, '
                'cursor_revision=import_cursors.cursor_revision+1, '
                'byte_offset=excluded.byte_offset, last_sha256=excluded.last_sha256, '
                'prefix_sha256=excluded.prefix_sha256, imported_count=excluded.imported_count, '
                'status=excluded.status, updated_at=excluded.updated_at',
                (pid, sid, sname, str(target), st.st_dev, st.st_ino, snap_gen,
                 st.st_size, file_sha, file_sha, tasks_upserted, 'OK', now),
            )
            return dict(status='OK', project_id=pid, source_id=sid, source_name=sname,
                        snapshot_generation=snap_gen, tasks_upserted=tasks_upserted,
                        tasks_marked_not_observed=stale_tasks, sessions_upserted=sessions_upserted,
                        source_sha256=file_sha, authority='legacy_read_only')

        return write_tx(con, op)
    finally:
        if fd is not None:
            os.close(fd)
        con.close()


_DISPATCH_STATE_RANK = {
    'UNKNOWN': 0,
    'PLANNED': 10,
    'DISPATCHING': 20,
    'DISPATCHED': 30,
    'RUNNING': 40,
    'DISPATCH_UNKNOWN': 45,
    'DISPATCH_FAILED': 50,
    'COMPLETED': 60,
}


def _dispatch_state_rank(state):
    return _DISPATCH_STATE_RANK.get(str(state or 'UNKNOWN').upper(), 0)


def import_dispatch_ledger(home, project_id, source_path=None, *, source_id=None, source_name=None):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=False)
    fd = None
    try:
        src, wt = _resolve_source(con, pid, 'dispatch_state', source_id=source_id, source_path=source_path)
        sid = src['source_id']
        sname = source_name or src['alias'] or 'dispatch_state'
        wt_id = src['worktree_id']
        fd, st, target = _open_bound_file(src, wt)
        raw = _read_all_fd(fd)
        file_sha = sha256_bytes(raw)
        try:
            data = json.loads(raw.decode('utf-8'))
            require(isinstance(data, dict) and isinstance(data.get('dispatches'), dict), 'invalid dispatch ledger')
        except (UnicodeDecodeError, ValueError) as exc:
            _record_degraded_cursor(con, pid, sid, sname, target, st.st_dev, st.st_ino, f'corrupt snapshot: {exc}')
            return dict(status='DEGRADED', project_id=pid, source_id=sid, source_name=sname,
                        error=str(exc), prior_generation_preserved=True)
        now = utc_now()

        def op(c):
            cur = c.execute(
                'SELECT * FROM import_cursors WHERE project_id=? AND source_id=?', (pid, sid)
            ).fetchone()
            snap_gen = (cur['snapshot_generation'] if cur else 0) + 1
            seen_tasks = set()
            count = 0
            attempts_recorded = 0
            regressed_skipped = 0
            conflicts = []
            for did, d in data['dispatches'].items():
                if not isinstance(d, dict):
                    continue
                did_s = str(did)
                tid = str(d.get('task_id') or did_s)
                seen_tasks.add(tid)
                d_sha = sha256_bytes(json.dumps(d, sort_keys=True).encode('utf-8'))
                st_val = str(d.get('state') or 'UNKNOWN')
                att_no = int(d.get('attempts') or 1) if str(d.get('attempts') or '').isdigit() else 1
                parent_s = d.get('parent_session_id')
                child_s = d.get('child_session_id')
                agent_s = d.get('agent')
                goal_s = d.get('goal_id')

                # DISP-03: Detect cross-source (dispatch_id, attempt_no) identity/state conflict rather than silently merging!
                other_rows = c.execute(
                    'SELECT source_id, task_id, goal_id, parent_session_id, child_session_id, agent, state '
                    'FROM dispatch_attempts WHERE project_id=? AND dispatch_id=? AND attempt_no=? AND source_id<>?',
                    (pid, did_s, att_no, sid),
                ).fetchall()
                cross_conflict = False
                for orow in other_rows:
                    if (
                        (orow['child_session_id'] and child_s and orow['child_session_id'] != child_s)
                        or (orow['parent_session_id'] and parent_s and orow['parent_session_id'] != parent_s)
                        or (orow['agent'] and agent_s and orow['agent'] != agent_s)
                        or (orow['task_id'] and tid and orow['task_id'] != tid)
                        or (orow['goal_id'] and goal_s and orow['goal_id'] != goal_s)
                    ):
                        cross_conflict = True
                        conflicts.append({
                            'code': 'DISPATCH_CROSS_SOURCE_CONFLICT',
                            'dispatch_id': did_s,
                            'attempt_no': att_no,
                            'source_id': sid,
                            'conflicting_source_id': orow['source_id'],
                        })
                        break
                if cross_conflict:
                    continue

                # DISP-02: Enforce monotonic state progression and immutable child_session_id for the same attempt!
                existing = c.execute(
                    'SELECT child_session_id, state, last_error, payload_sha256, parent_session_id, agent, task_id '
                    'FROM dispatch_attempts WHERE project_id=? AND source_id=? AND dispatch_id=? AND attempt_no=?',
                    (pid, sid, did_s, att_no),
                ).fetchone()
                eff_state = st_val
                eff_child = child_s
                eff_err = str(d['last_error'])[:256] if d.get('last_error') else None
                eff_sha = d_sha
                if existing:
                    if existing['child_session_id'] and child_s and existing['child_session_id'] != child_s:
                        conflicts.append({
                            'code': 'DISPATCH_CHILD_SESSION_CONFLICT',
                            'dispatch_id': did_s,
                            'attempt_no': att_no,
                            'existing_child': existing['child_session_id'],
                            'incoming_child': child_s,
                        })
                        continue
                    eff_child = existing['child_session_id'] or child_s
                    if _dispatch_state_rank(st_val) < _dispatch_state_rank(existing['state']):
                        # Refuse to regress terminal/higher-rank state from a stale snapshot!
                        eff_state = existing['state']
                        eff_err = existing['last_error']
                        eff_sha = existing['payload_sha256']
                        regressed_skipped += 1

                # Preserve dispatch attempt history (P0R-02).
                c.execute(
                    'INSERT INTO dispatch_attempts(project_id, source_id, dispatch_id, attempt_no, '
                    'task_id, goal_id, parent_session_id, child_session_id, agent, state, last_error, '
                    'observed_at, payload_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, source_id, dispatch_id, attempt_no) DO UPDATE SET '
                    'child_session_id=COALESCE(dispatch_attempts.child_session_id, excluded.child_session_id), '
                    'state=excluded.state, last_error=excluded.last_error, '
                    'observed_at=excluded.observed_at, payload_sha256=excluded.payload_sha256',
                    (pid, sid, did_s, att_no, tid, goal_s, parent_s,
                     eff_child, agent_s, eff_state, eff_err, now, eff_sha),
                )
                attempts_recorded += 1

                c.execute(
                    'INSERT INTO task_projection(project_id, source_id, task_id, worktree_id, goal_id, '
                    'plan_version, owner_role, owner_session, delegated_by, state, dispatch_state, '
                    'row_state, snapshot_generation, rejections, total_rejections, source_name, '
                    'source_version, observed_at, payload_sha256) '
                    'VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?) '
                    'ON CONFLICT(project_id, source_id, task_id) DO UPDATE SET '
                    'worktree_id=excluded.worktree_id, goal_id=excluded.goal_id, '
                    'owner_role=excluded.owner_role, owner_session=COALESCE(task_projection.owner_session, excluded.owner_session), '
                    'delegated_by=excluded.delegated_by, state=excluded.state, '
                    'dispatch_state=excluded.dispatch_state, row_state=excluded.row_state, '
                    'snapshot_generation=excluded.snapshot_generation, source_name=excluded.source_name, '
                    'source_version=excluded.source_version, observed_at=excluded.observed_at, '
                    'payload_sha256=excluded.payload_sha256',
                    (pid, sid, tid, wt_id, goal_s, agent_s, eff_child,
                     parent_s, eff_state, eff_state, 'ACTIVE', snap_gen,
                     sname, str(data.get('version', 'unknown')), now, eff_sha),
                )
                count += 1

            stale_tasks = 0
            for prev_row in c.execute(
                "SELECT task_id FROM task_projection WHERE project_id=? AND source_id=? AND row_state='ACTIVE'",
                (pid, sid),
            ).fetchall():
                if prev_row['task_id'] not in seen_tasks:
                    c.execute(
                        "UPDATE task_projection SET row_state='NOT_OBSERVED' "
                        'WHERE project_id=? AND source_id=? AND task_id=?',
                        (pid, sid, prev_row['task_id']),
                    )
                    stale_tasks += 1

            cursor_status = 'DEGRADED' if conflicts else 'OK'
            conflict_flag = 1 if conflicts else 0
            last_err = json.dumps(conflicts[:5], sort_keys=True) if conflicts else None
            c.execute(
                'INSERT INTO import_cursors(project_id, source_id, source_name, source_path, source_dev, '
                'source_inode, generation, snapshot_generation, cursor_revision, byte_offset, last_sha256, '
                'prefix_sha256, block_anchors_json, imported_count, error_count, partial_tail_bytes, '
                'conflict_flag, status, last_error, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1, ?, ?, ?, NULL, ?, ?, 0, ?, ?, ?, ?) '
                'ON CONFLICT(project_id, source_id) DO UPDATE SET '
                'source_name=excluded.source_name, source_path=excluded.source_path, '
                'source_dev=excluded.source_dev, source_inode=excluded.source_inode, '
                'snapshot_generation=excluded.snapshot_generation, '
                'cursor_revision=import_cursors.cursor_revision+1, '
                'byte_offset=excluded.byte_offset, last_sha256=excluded.last_sha256, '
                'prefix_sha256=excluded.prefix_sha256, imported_count=excluded.imported_count, '
                'error_count=excluded.error_count, conflict_flag=excluded.conflict_flag, '
                'status=excluded.status, last_error=excluded.last_error, updated_at=excluded.updated_at',
                (pid, sid, sname, str(target), st.st_dev, st.st_ino, snap_gen,
                 st.st_size, file_sha, file_sha, count, len(conflicts), conflict_flag, cursor_status, last_err, now),
            )
            return dict(status=cursor_status, project_id=pid, source_id=sid, source_name=sname,
                        snapshot_generation=snap_gen, dispatches_upserted=count,
                        attempts_recorded=attempts_recorded, regressed_skipped=regressed_skipped,
                        conflicts=conflicts, tasks_marked_not_observed=stale_tasks,
                        source_sha256=file_sha, authority='legacy_read_only')

        return write_tx(con, op)
    finally:
        if fd is not None:
            os.close(fd)
        con.close()


def import_build_receipt(home, project_id, receipt_path, *, source_id=None):
    """Import a Cargo build receipt from a registered build_receipt_root (P0R-05)."""
    pid = stable_id(project_id, 'project_id')
    rpath = Path(receipt_path)
    require(rpath.is_absolute() and '..' not in rpath.parts, 'receipt path must be canonical absolute')

    con = connect(home, readonly=False)
    fd = None
    try:
        root_hint = str(rpath.parent)
        src, _ = _resolve_source(con, pid, 'build_receipt_root', source_id=source_id,
                                 source_path=None if source_id else root_hint)
        sid = src['source_id']
        assert_no_symlink_components(src['canonical_path'], rpath)
        fd, st = open_regular_nofollow(rpath)
        raw = _read_all_fd(fd)
        r_sha = sha256_bytes(raw)
        data = json.loads(raw.decode('utf-8'))
        require(isinstance(data, dict) and data.get('run_id') and data.get('task'), 'invalid build receipt')

        schema_ver = int(data.get('schema_version') or 1)
        exec_status = str(data.get('execution_status') or data.get('status') or 'UNKNOWN')
        rank = RECEIPT_STATE_RANK.get(exec_status, 0)
        cand_status = data.get('candidate_status')
        ev_status = data.get('evidence_status')
        cand_fp = data.get('candidate_fingerprint') or data.get('build_inputs_sha256') or data.get('commit')

        if schema_ver >= 2:
            raw_elig = data.get('acceptance_eligible')
            require(isinstance(raw_elig, bool),
                    'v2 build receipt acceptance_eligible must be a JSON boolean')
            eligible = raw_elig and (
                exec_status == 'PASS' and cand_status == 'MATCH' and ev_status == 'VERIFIED'
            )
            # If producer claimed true without meeting v2 criteria, reject as tampered/invalid.
            require(not (raw_elig is True and not eligible),
                    'v2 build receipt claims acceptance_eligible=true without PASS/MATCH/VERIFIED')
        else:
            eligible = False

        now = utc_now()

        def op(c):
            rid = str(data['run_id'])
            existing = c.execute(
                'SELECT * FROM build_receipt_refs WHERE project_id=? AND source_id=? AND receipt_id=?',
                (pid, sid, rid),
            ).fetchone()
            if existing is None:
                c.execute(
                    'INSERT INTO build_receipt_refs(project_id, source_id, receipt_id, task_id, commit_sha, '
                    'candidate_fingerprint, receipt_schema_version, revision, state_rank, execution_status, '
                    'candidate_status, evidence_status, acceptance_eligible, conflict_status, conflict_detail, '
                    'log_sha256, receipt_sha256, observed_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)',
                    (pid, sid, rid, str(data['task']), data.get('commit'),
                     str(cand_fp) if cand_fp else None, schema_ver, rank, exec_status,
                     cand_status, ev_status, int(eligible), data.get('log_sha256'), r_sha, now, now),
                )
                return dict(status='OK', project_id=pid, source_id=sid, receipt_id=rid,
                            execution_status=exec_status, acceptance_eligible=eligible,
                            receipt_schema_version=schema_ver, revision=1, receipt_sha256=r_sha,
                            authority='projection_only')

            # Identical content: idempotent, do NOT bump observed_at or updated_at.
            if existing['receipt_sha256'] == r_sha:
                return dict(status='UNCHANGED', project_id=pid, source_id=sid, receipt_id=rid,
                            execution_status=existing['execution_status'],
                            acceptance_eligible=bool(existing['acceptance_eligible']),
                            receipt_schema_version=existing['receipt_schema_version'],
                            revision=existing['revision'], receipt_sha256=r_sha,
                            authority='projection_only')

            old_rank = existing['state_rank']
            # Reject task rebinding on same run_id.
            if existing['task_id'] != str(data['task']):
                c.execute(
                    'UPDATE build_receipt_refs SET conflict_status=?, conflict_detail=?, updated_at=? '
                    'WHERE project_id=? AND source_id=? AND receipt_id=?',
                    ('TASK_MISMATCH', f"existing={existing['task_id']} incoming={data['task']}", now, pid, sid, rid),
                )
                return dict(status='RECEIPT_CONFLICT', project_id=pid, source_id=sid, receipt_id=rid,
                            conflict='TASK_MISMATCH', existing_receipt_sha256=existing['receipt_sha256'],
                            incoming_receipt_sha256=r_sha, authority='projection_only')

            # Backward rollback from terminal or newer state -> stale, do NOT overwrite!
            if rank < old_rank:
                return dict(status='STALE_RECEIPT_IGNORED', project_id=pid, source_id=sid, receipt_id=rid,
                            existing_status=existing['execution_status'], incoming_status=exec_status,
                            existing_rank=old_rank, incoming_rank=rank, authority='projection_only')

            # Terminal state same run_id with different content -> RECEIPT_CONFLICT (P0R-05)!
            if old_rank >= 3 and rank >= 3:
                c.execute(
                    'UPDATE build_receipt_refs SET conflict_status=?, conflict_detail=?, updated_at=? '
                    'WHERE project_id=? AND source_id=? AND receipt_id=?',
                    ('CONTENT_CONFLICT',
                     f"existing_status={existing['execution_status']}:{existing['receipt_sha256'][:12]} "
                     f"incoming_status={exec_status}:{r_sha[:12]}",
                     now, pid, sid, rid),
                )
                return dict(status='RECEIPT_CONFLICT', project_id=pid, source_id=sid, receipt_id=rid,
                            conflict='CONTENT_CONFLICT', existing_status=existing['execution_status'],
                            incoming_status=exec_status, existing_receipt_sha256=existing['receipt_sha256'],
                            incoming_receipt_sha256=r_sha, authority='projection_only')

            # Valid non-terminal -> non-terminal/terminal progression!
            new_rev = existing['revision'] + 1
            c.execute(
                'UPDATE build_receipt_refs SET commit_sha=?, candidate_fingerprint=?, '
                'receipt_schema_version=?, revision=?, state_rank=?, execution_status=?, '
                'candidate_status=?, evidence_status=?, acceptance_eligible=?, '
                'log_sha256=?, receipt_sha256=?, updated_at=? '
                'WHERE project_id=? AND source_id=? AND receipt_id=?',
                (data.get('commit'), str(cand_fp) if cand_fp else None, schema_ver, new_rev,
                 rank, exec_status, cand_status, ev_status, int(eligible),
                 data.get('log_sha256'), r_sha, now, pid, sid, rid),
            )
            return dict(status='UPDATED', project_id=pid, source_id=sid, receipt_id=rid,
                        execution_status=exec_status, acceptance_eligible=eligible,
                        receipt_schema_version=schema_ver, revision=new_rev, receipt_sha256=r_sha,
                        authority='projection_only')

        return write_tx(con, op)
    finally:
        if fd is not None:
            os.close(fd)
        con.close()
