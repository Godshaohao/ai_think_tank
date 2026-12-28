"""R3 opt-in task coordination: atomic claim CAS, DAG validation, advisory write_intent,
SHARED_WORKTREE_CONFLICT detection, and read-only decision_refs projection (no dual-write).

IMPORTANT:
  - Does NOT replace legacy task-guard.mjs or Goal V2 automatically.
  - Expired leases only flag RECONCILE_REQUIRED; never auto-reassign or assume writer stopped.
  - `decision_refs` is strictly a read-only projection of review_records.py authoritative records.
"""
import datetime
import json
from pathlib import Path, PurePosixPath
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

TASK_STATES = ('PROPOSED', 'READY', 'CLAIMED', 'WORKING', 'SUBMITTED', 'VERIFYING', 'DONE')
ACTIVE_WRITER_STATES = ('CLAIMED', 'WORKING', 'SUBMITTED', 'VERIFYING')
VALID_TRANSITIONS = {
    'CLAIMED': ('WORKING', 'SUBMITTED', 'READY'),
    'WORKING': ('SUBMITTED', 'READY'),
    'SUBMITTED': ('VERIFYING', 'READY'),
    'VERIFYING': ('DONE', 'READY'),
}


def _norm_rel_path(raw):
    require(isinstance(raw, str) and raw.strip(), 'write_path must be non-empty string')
    p = raw.strip().replace('\\', '/')
    if p.startswith('./'):
        p = p[2:]
    pp = PurePosixPath(p)
    require(not pp.is_absolute() and '..' not in pp.parts, f'write_path must be relative without ..: {raw}')
    return str(pp).rstrip('/')


def paths_overlap(paths_a, paths_b):
    """Return overlapping normalized relative path pairs (empty list means whole-worktree)."""
    if not paths_a or not paths_b:
        return ['*']
    overlaps = []
    for a in paths_a:
        for b in paths_b:
            if a == b or a.startswith(b + '/') or b.startswith(a + '/'):
                overlaps.append(a if len(a) >= len(b) else b)
    return sorted(set(overlaps))


def _check_dag_cycles(all_deps):
    """Raise ValueError(DAG_CYCLE_DETECTED) if dependency graph contains a cycle."""
    visiting = set()
    visited = set()

    def dfs(node):
        if node in visiting:
            raise ValueError(f'DAG_CYCLE_DETECTED: cycle involving {node}')
        if node in visited:
            return
        visiting.add(node)
        for dep in all_deps.get(node, ()):
            dfs(dep)
        visiting.remove(node)
        visited.add(node)

    for n in all_deps:
        dfs(n)


def register_coord_task(home, project_id, task_id, *, goal_id=None, plan_version=1,
                        depends_on=(), write_paths=(), worktree_id=None):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    deps = [stable_id(d, 'depends_on') for d in depends_on]
    require(tid not in deps, f'DAG_CYCLE_DETECTED: {tid} depends on itself')
    wpaths = [_norm_rel_path(p) for p in write_paths]
    wt = stable_id(worktree_id, 'worktree_id') if worktree_id else None
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            existing = c.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            require(existing is None, f'coord task already exists: {tid}')

            dep_rows = {
                r['task_id']: json.loads(r['depends_on_json'])
                for r in c.execute('SELECT task_id, depends_on_json FROM coord_tasks WHERE project_id=?', (pid,)).fetchall()
            }
            state_map = {
                r['task_id']: r['state']
                for r in c.execute('SELECT task_id, state FROM coord_tasks WHERE project_id=?', (pid,)).fetchall()
            }
            for d in deps:
                require(d in state_map, f'MISSING_DEPENDENCY: unknown task {d}')
            dep_rows[tid] = deps
            _check_dag_cycles(dep_rows)

            init_state = 'READY' if all(state_map[d] == 'DONE' for d in deps) else 'PROPOSED'
            c.execute(
                'INSERT INTO coord_tasks(project_id, task_id, goal_id, plan_version, state, '
                'owner_agent, owner_session, owner_epoch, attempt_no, worktree_id, '
                'depends_on_json, write_paths_json, lease_expires_at, claim_receipt_id, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, NULL, NULL, 0, 0, ?, ?, ?, NULL, NULL, ?, ?)',
                (pid, tid, goal_id, int(plan_version), init_state, wt,
                 json.dumps(deps), json.dumps(wpaths), now, now),
            )
            return dict(status='CREATED', project_id=pid, task_id=tid, state=init_state,
                        depends_on=deps, write_paths=wpaths, worktree_id=wt,
                        schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def claim_coord_task(home, project_id, task_id, *, owner_agent, owner_session,
                     worktree_id=None, write_paths=None, lease_seconds=600, claim_receipt_id=None):
    """Atomically claim a READY coord task with CAS and SHARED_WORKTREE_CONFLICT check."""
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    agent = stable_id(owner_agent, 'owner_agent')
    sess = stable_id(owner_session, 'owner_session')
    receipt_id = stable_id(claim_receipt_id, 'claim_receipt_id') if claim_receipt_id else f'clm-{uuid.uuid4().hex[:12]}'
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now = now_dt.isoformat()
    lease_exp = (now_dt + datetime.timedelta(seconds=max(1, int(lease_seconds)))).isoformat()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            require(row is not None, f'unknown coord task: {tid}')

            # Idempotent lost-response reuse by claim_receipt_id
            if row['claim_receipt_id'] == receipt_id and row['owner_session'] == sess:
                return dict(
                    status='ALREADY_CLAIMED_BY_RECEIPT',
                    project_id=pid, task_id=tid, state=row['state'],
                    owner_agent=row['owner_agent'], owner_session=row['owner_session'],
                    owner_epoch=row['owner_epoch'], attempt_no=row['attempt_no'],
                    claim_receipt_id=receipt_id, worktree_id=row['worktree_id'],
                    schema_version=SCHEMA_VERSION,
                )

            if row['state'] in ACTIVE_WRITER_STATES:
                # Expired lease ONLY signals RECONCILE_REQUIRED; NEVER auto-takeover!
                expired = bool(row['lease_expires_at'] and row['lease_expires_at'] < now)
                return dict(
                    status='RECONCILE_REQUIRED' if expired else 'ALREADY_CLAIMED',
                    project_id=pid, task_id=tid, state=row['state'],
                    owner_agent=row['owner_agent'], owner_session=row['owner_session'],
                    owner_epoch=row['owner_epoch'], lease_expired=expired,
                    note='lease expiry never authorizes forced takeover; verify original writer stopped first',
                )

            if row['state'] != 'READY':
                return dict(
                    status='NOT_READY',
                    project_id=pid, task_id=tid, state=row['state'],
                    depends_on=json.loads(row['depends_on_json']),
                )

            eff_wt = stable_id(worktree_id, 'worktree_id') if worktree_id else row['worktree_id']
            eff_paths = [_norm_rel_path(p) for p in write_paths] if write_paths is not None else json.loads(row['write_paths_json'])

            # Check SHARED_WORKTREE_CONFLICT strictly against active writers on the SAME worktree_id.
            # Different worktrees (or disjoint write_paths) proceed in parallel! No global Chief lock.
            if eff_wt:
                placeholders = ','.join('?' for _ in ACTIVE_WRITER_STATES)
                actives = c.execute(
                    f'SELECT task_id, owner_agent, owner_session, write_paths_json FROM coord_tasks '
                    f'WHERE project_id=? AND worktree_id=? AND task_id!=? AND state IN ({placeholders})',
                    (pid, eff_wt, tid, *ACTIVE_WRITER_STATES),
                ).fetchall()
                for act in actives:
                    ov = paths_overlap(eff_paths, json.loads(act['write_paths_json']))
                    if ov:
                        return dict(
                            status='SHARED_WORKTREE_CONFLICT',
                            project_id=pid, task_id=tid, worktree_id=eff_wt,
                            conflict_task_id=act['task_id'],
                            conflict_owner_session=act['owner_session'],
                            overlapping_paths=ov,
                        )

            new_epoch = row['owner_epoch'] + 1
            new_attempt = row['attempt_no'] + 1
            updated = c.execute(
                "UPDATE coord_tasks SET state='CLAIMED', owner_agent=?, owner_session=?, "
                'owner_epoch=?, attempt_no=?, worktree_id=?, write_paths_json=?, '
                'lease_expires_at=?, claim_receipt_id=?, updated_at=? '
                "WHERE project_id=? AND task_id=? AND state='READY' AND owner_epoch=?",
                (agent, sess, new_epoch, new_attempt, eff_wt, json.dumps(eff_paths),
                 lease_exp, receipt_id, now, pid, tid, row['owner_epoch']),
            )
            if updated.rowcount != 1:
                return dict(status='CLAIM_RACE_LOST', project_id=pid, task_id=tid)

            if eff_paths:
                c.execute(
                    'INSERT INTO write_intents(project_id, intent_id, task_id, worktree_id, '
                    'owner_agent, owner_session, paths_json, status, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, f'wi-{tid}-{new_epoch}', tid, eff_wt, agent, sess,
                     json.dumps(eff_paths), 'ACTIVE', now, now),
                )
            return dict(
                status='CLAIMED',
                project_id=pid, task_id=tid, state='CLAIMED',
                owner_agent=agent, owner_session=sess,
                owner_epoch=new_epoch, attempt_no=new_attempt,
                worktree_id=eff_wt, write_paths=eff_paths,
                lease_expires_at=lease_exp, claim_receipt_id=receipt_id,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def transition_coord_task(home, project_id, task_id, next_state, *,
                          owner_epoch, owner_session, verification_ref=None):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    sess = stable_id(owner_session, 'owner_session')
    require(next_state in TASK_STATES, f'invalid task state: {next_state}')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            require(row is not None, f'unknown coord task: {tid}')
            require(row['owner_epoch'] == int(owner_epoch) and row['owner_session'] == sess,
                    'OWNER_EPOCH_MISMATCH: only current owner epoch/session may transition task')
            allowed = VALID_TRANSITIONS.get(row['state'], ())
            require(next_state in allowed, f"illegal transition {row['state']} -> {next_state}")
            if next_state == 'DONE':
                require(isinstance(verification_ref, str) and verification_ref.strip(),
                        'DONE requires explicit independent verification_ref')

            c.execute(
                'UPDATE coord_tasks SET state=?, updated_at=? '
                'WHERE project_id=? AND task_id=? AND owner_epoch=?',
                (next_state, now, pid, tid, int(owner_epoch)),
            )
            if next_state in ('DONE', 'READY'):
                c.execute(
                    "UPDATE write_intents SET status='RELEASED', updated_at=? "
                    "WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                    (now, pid, tid),
                )

            unlocked = []
            if next_state == 'DONE':
                all_rows = c.execute('SELECT task_id, state, depends_on_json FROM coord_tasks WHERE project_id=?',
                                     (pid,)).fetchall()
                states = {r['task_id']: r['state'] for r in all_rows}
                for r in all_rows:
                    if r['state'] == 'PROPOSED':
                        deps = json.loads(r['depends_on_json'])
                        if deps and all(states.get(d) == 'DONE' for d in deps):
                            c.execute(
                                "UPDATE coord_tasks SET state='READY', updated_at=? "
                                "WHERE project_id=? AND task_id=? AND state='PROPOSED'",
                                (now, pid, r['task_id']),
                            )
                            unlocked.append(r['task_id'])
            return dict(status='OK', project_id=pid, task_id=tid, from_state=row['state'],
                        state=next_state, owner_epoch=int(owner_epoch), unlocked_tasks=unlocked,
                        schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def declare_write_intent(home, project_id, task_id, *, worktree_id, owner_agent, owner_session, paths):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    wt = stable_id(worktree_id, 'worktree_id')
    agent = stable_id(owner_agent, 'owner_agent')
    sess = stable_id(owner_session, 'owner_session')
    norm_paths = [_norm_rel_path(p) for p in paths]
    now = utc_now()
    intent_id = f'wi-{uuid.uuid4().hex[:12]}'

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            overlaps = []
            for act in c.execute(
                "SELECT intent_id, task_id, owner_agent, owner_session, paths_json FROM write_intents "
                "WHERE project_id=? AND worktree_id=? AND status='ACTIVE' AND task_id!=?",
                (pid, wt, tid),
            ).fetchall():
                ov = paths_overlap(norm_paths, json.loads(act['paths_json']))
                if ov:
                    overlaps.append(dict(
                        intent_id=act['intent_id'], task_id=act['task_id'],
                        owner_agent=act['owner_agent'], owner_session=act['owner_session'],
                        overlapping_paths=ov,
                    ))
            c.execute(
                'INSERT INTO write_intents(project_id, intent_id, task_id, worktree_id, '
                'owner_agent, owner_session, paths_json, status, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, intent_id, tid, wt, agent, sess, json.dumps(norm_paths), 'ACTIVE', now, now),
            )
            return dict(
                status='CONFLICT_ADVISORY' if overlaps else 'REGISTERED',
                project_id=pid, intent_id=intent_id, task_id=tid,
                worktree_id=wt, paths=norm_paths, conflicts=overlaps,
                advisory=True, schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def project_decision_ref(home, project_id, *, decision_id, scope_level, scope_ref,
                         revision, status, approval_ref, supersedes, content_sha256, authority_path):
    """Store a read-only reference to an authoritative review_records.py decision (G3, no dual-write)."""
    pid = stable_id(project_id, 'project_id')
    did = stable_id(decision_id, 'decision_id')
    require(scope_level in ('goal', 'project', 'task'), f'invalid scope_level: {scope_level}')
    require(status in ('DRAFT', 'APPROVED', 'SUPERSEDED', 'REVOKED'), f'invalid decision status: {status}')
    if status == 'APPROVED':
        require(isinstance(approval_ref, str) and approval_ref.strip(),
                'APPROVED decision_ref requires non-empty authoritative approval_ref')
    auth_p = Path(authority_path)
    require(auth_p.is_absolute(), 'authority_path must be absolute')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, int(revision)),
            ).fetchone()
            if ex is not None:
                if ex['content_sha256'] == content_sha256:
                    return dict(status='UNCHANGED', project_id=pid, decision_id=did,
                                revision=int(revision), authority='reference_only')
                return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did,
                            revision=int(revision), existing_sha256=ex['content_sha256'],
                            incoming_sha256=content_sha256, authority='reference_only')
            c.execute(
                'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                'status, approval_ref, supersedes, content_sha256, authority_path, observed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, did, scope_level, str(scope_ref), int(revision), status,
                 approval_ref, supersedes, content_sha256, str(auth_p), now),
            )
            return dict(status='PROJECTED', project_id=pid, decision_id=did,
                        scope_level=scope_level, scope_ref=str(scope_ref),
                        revision=int(revision), decision_status=status,
                        authority='reference_only', schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def list_decision_refs(home, project_id, *, scope_ref=None):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if scope_ref:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND scope_ref=? '
                'ORDER BY decision_id, revision DESC', (pid, str(scope_ref))
            ).fetchall()]
        else:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM decision_refs WHERE project_id=? ORDER BY decision_id, revision DESC', (pid,)
            ).fetchall()]
        return dict(status='OK', project_id=pid, decisions=rows,
                    authority='reference_only', schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def dag_status(home, project_id):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        rows = [dict(r) for r in con.execute(
            'SELECT * FROM coord_tasks WHERE project_id=? ORDER BY task_id', (pid,)
        ).fetchall()]
        for r in rows:
            r['depends_on'] = json.loads(r.pop('depends_on_json'))
            r['write_paths'] = json.loads(r.pop('write_paths_json'))
        return dict(status='OK', project_id=pid, tasks=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()
