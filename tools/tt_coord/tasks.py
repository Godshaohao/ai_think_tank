"""R3 opt-in task coordination: atomic claim CAS, DAG validation, advisory write_intent,
SHARED_WORKTREE_CONFLICT detection, and read-only decision_refs projection (no dual-write).

IMPORTANT:
  - Does NOT replace legacy task-guard.mjs or Goal V2 automatically.
  - Expired leases only flag RECONCILE_REQUIRED; never auto-reassign or assume writer stopped.
  - `decision_refs` is strictly a read-only projection of review_records.py authoritative records.
"""
import datetime
import json
import os
from pathlib import Path, PurePosixPath
import uuid

from tt_build.project import require
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    open_regular_nofollow,
    sha256_bytes,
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
    if p == '*':
        return '*'
    if p.startswith('./'):
        p = p[2:]
    pp = PurePosixPath(p)
    require(not pp.is_absolute() and '..' not in pp.parts, f'write_path must be relative without ..: {raw}')
    return str(pp).rstrip('/')


def paths_overlap(paths_a, paths_b):
    """Return overlapping normalized relative path pairs (empty list or '*' means whole-worktree)."""
    if not paths_a or not paths_b or '*' in paths_a or '*' in paths_b:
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
            owner_ag = c.execute(
                'SELECT member_id FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, sess),
            ).fetchone()
            author_mem = owner_ag['member_id'] if owner_ag else None
            updated = c.execute(
                "UPDATE coord_tasks SET state='CLAIMED', owner_agent=?, owner_session=?, "
                'owner_epoch=?, attempt_no=?, worktree_id=?, write_paths_json=?, '
                'lease_expires_at=?, claim_receipt_id=?, '
                'author_session=COALESCE(author_session, ?), '
                'author_member_id=COALESCE(author_member_id, ?), updated_at=? '
                "WHERE project_id=? AND task_id=? AND state='READY' AND owner_epoch=?",
                (agent, sess, new_epoch, new_attempt, eff_wt, json.dumps(eff_paths),
                 lease_exp, receipt_id, sess, author_mem, now, pid, tid, row['owner_epoch']),
            )
            if updated.rowcount != 1:
                return dict(status='CLAIM_RACE_LOST', project_id=pid, task_id=tid)

            # V15R-06: ALWAYS insert an atomic ACTIVE write_intents row for claimed writer tasks on a worktree!
            # Empty write_paths means whole-worktree (`['*']`) so runtime conflict guards NEVER see empty intents.
            intent_paths = eff_paths if eff_paths else ['*']
            if eff_wt:
                c.execute(
                    "UPDATE write_intents SET status='RELEASED', updated_at=? "
                    "WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                    (now, pid, tid),
                )
                c.execute(
                    'INSERT INTO write_intents(project_id, intent_id, task_id, worktree_id, '
                    'owner_agent, owner_session, paths_json, status, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, f'wi-{tid}-{new_epoch}', tid, eff_wt, agent, sess,
                     json.dumps(intent_paths), 'ACTIVE', now, now),
                )
            return dict(
                status='CLAIMED',
                project_id=pid, task_id=tid, state='CLAIMED',
                owner_agent=agent, owner_session=sess,
                owner_epoch=new_epoch, attempt_no=new_attempt,
                worktree_id=eff_wt, write_paths=eff_paths,
                effective_intent_paths=intent_paths if eff_wt else [],
                lease_expires_at=lease_exp, claim_receipt_id=receipt_id,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def transfer_coord_task_owner(
    home,
    project_id,
    task_id,
    *,
    from_session,
    expected_epoch,
    to_agent,
    to_session,
    write_paths=None,
):
    """P0-4: Single-transaction atomic ownership transfer from pre-claiming Chief to spawned Builder.

    NEVER transitions through READY, eliminating the TOCTOU hijack window between release and re-claim.
    Atomically updates both `coord_tasks` and active `write_intents` with CAS on `(from_session, expected_epoch)`.
    """
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    src_sess = stable_id(from_session, 'from_session')
    dst_agent = stable_id(to_agent, 'to_agent')
    dst_sess = stable_id(to_session, 'to_session')
    exp_ep = int(expected_epoch)
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            if row is None:
                return dict(status='UNKNOWN_TASK', project_id=pid, task_id=tid, schema_version=SCHEMA_VERSION)
            if row['owner_session'] == dst_sess and row['owner_agent'] == dst_agent and row['state'] in ACTIVE_WRITER_STATES:
                return dict(
                    status='IDEMPOTENT_REPLAY', project_id=pid, task_id=tid,
                    owner_agent=row['owner_agent'], owner_session=row['owner_session'],
                    owner_epoch=row['owner_epoch'], worktree_id=row['worktree_id'],
                    schema_version=SCHEMA_VERSION,
                )
            if row['state'] not in ACTIVE_WRITER_STATES or row['owner_session'] != src_sess or int(row['owner_epoch']) != exp_ep:
                return dict(
                    status='EPOCH_OR_OWNER_MISMATCH', project_id=pid, task_id=tid,
                    state=row['state'], owner_session=row['owner_session'],
                    owner_epoch=row['owner_epoch'], expected_from_session=src_sess,
                    expected_epoch=exp_ep, schema_version=SCHEMA_VERSION,
                )

            new_epoch = exp_ep + 1
            eff_paths = [_norm_rel_path(p) for p in write_paths] if write_paths is not None else json.loads(row['write_paths_json'])
            dst_ag = c.execute(
                'SELECT member_id FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, dst_sess),
            ).fetchone()
            dst_mem = dst_ag['member_id'] if dst_ag else None
            upd = c.execute(
                'UPDATE coord_tasks SET owner_agent=?, owner_session=?, owner_epoch=?, '
                'write_paths_json=?, author_session=?, author_member_id=COALESCE(?, author_member_id), updated_at=? '
                'WHERE project_id=? AND task_id=? AND owner_session=? AND owner_epoch=?',
                (dst_agent, dst_sess, new_epoch, json.dumps(eff_paths), dst_sess, dst_mem, now,
                 pid, tid, src_sess, exp_ep),
            )
            if upd.rowcount != 1:
                return dict(status='TRANSFER_RACE_LOST', project_id=pid, task_id=tid, schema_version=SCHEMA_VERSION)

            eff_wt = row['worktree_id']
            intent_paths = eff_paths if eff_paths else ['*']
            if eff_wt:
                c.execute(
                    "UPDATE write_intents SET status='RELEASED', updated_at=? "
                    "WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                    (now, pid, tid),
                )
                c.execute(
                    'INSERT INTO write_intents(project_id, intent_id, task_id, worktree_id, '
                    'owner_agent, owner_session, paths_json, status, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, f'wi-{tid}-{new_epoch}', tid, eff_wt, dst_agent, dst_sess,
                     json.dumps(intent_paths), 'ACTIVE', now, now),
                )
            return dict(
                status='TRANSFERRED', project_id=pid, task_id=tid, state=row['state'],
                from_session=src_sess, owner_agent=dst_agent, owner_session=dst_sess,
                owner_epoch=new_epoch, worktree_id=eff_wt, write_paths=eff_paths,
                schema_version=SCHEMA_VERSION,
            )

        return write_tx(con, op)
    finally:
        con.close()


def _verify_completion_evidence(con, pid, task_row, verification_ref, *,
                                expected_candidate_ref=None, expected_ac_version=None,
                                authorization=None, workspace=None):
    """Validate an authoritative Cargo v2 build receipt or operator-authorized Verifier receipt (A4 / H1 / CL-02).

    Never accepts arbitrary/unbacked free strings or plain untrusted JSON files on disk.
    Forbids caller from replacing an already-pinned candidate_ref, and forbids receipt replay
    across distinct tasks or candidates.
    """
    from goal_loop_v2.review_records import verify_verifier_acceptance_receipt

    require(isinstance(verification_ref, str) and verification_ref.strip(),
            'UNVERIFIED_COMPLETION_EVIDENCE: DONE requires explicit verified evidence reference')
    ref = verification_ref.strip()
    tid = task_row['task_id']
    owner_sess = task_row['owner_session']
    owner_epoch = int(task_row['owner_epoch'])
    stored_cand = task_row['candidate_ref']
    if stored_cand and expected_candidate_ref and expected_candidate_ref != stored_cand:
        raise ValueError(
            f'UNVERIFIED_COMPLETION_EVIDENCE: caller cannot replace pinned candidate_ref '
            f'({stored_cand!r} != {expected_candidate_ref!r})'
        )
    pinned_cand = stored_cand or expected_candidate_ref
    exp_ac = int(expected_ac_version) if expected_ac_version is not None else int(task_row['plan_version'] or 1)

    def _assert_no_receipt_reuse(digest, bound_cand):
        dup = con.execute(
            'SELECT task_id, candidate_ref FROM coord_tasks '
            'WHERE project_id=? AND verification_digest=? AND (task_id!=? OR COALESCE(candidate_ref, "")!=COALESCE(?, ""))',
            (pid, digest, tid, bound_cand or ''),
        ).fetchone()
        if dup is not None:
            raise ValueError(
                f"UNVERIFIED_COMPLETION_EVIDENCE: receipt digest already bound to task={dup['task_id']!r} "
                f"candidate={dup['candidate_ref']!r}"
            )

    # Source 1: Cargo v2 build receipt already ingested into `build_receipt_refs` for this project & task
    if ref.startswith('build_receipt:'):
        rid = ref.split(':', 1)[1].strip()
        require(rid, 'UNVERIFIED_COMPLETION_EVIDENCE: empty build_receipt id')
        rec = con.execute(
            'SELECT * FROM build_receipt_refs WHERE project_id=? AND task_id=? AND receipt_id=?',
            (pid, tid, rid),
        ).fetchone()
        require(rec is not None, f'UNVERIFIED_COMPLETION_EVIDENCE: build receipt {rid!r} not found for {pid}/{tid}')
        require(int(rec['receipt_schema_version'] or 0) >= 2,
                f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} is schema v{rec["receipt_schema_version"]} (requires v2)')
        require(rec['execution_status'] == 'PASS',
                f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} execution_status={rec["execution_status"]!r}')
        require(rec['candidate_status'] == 'MATCH',
                f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} candidate_status={rec["candidate_status"]!r}')
        require(rec['evidence_status'] == 'VERIFIED',
                f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} evidence_status={rec["evidence_status"]!r}')
        require(int(rec['acceptance_eligible'] or 0) == 1,
                f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} acceptance_eligible is false')
        if rec['conflict_status'] not in (None, '', 'NONE', 'OK'):
            raise ValueError(f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} has conflict_status={rec["conflict_status"]!r}')
        rec_cands = [c for c in (rec['commit_sha'], rec['candidate_fingerprint']) if c]
        require(rec_cands, f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} missing candidate fingerprint/commit')
        if pinned_cand:
            require(pinned_cand in rec_cands,
                    f'UNVERIFIED_COMPLETION_EVIDENCE: receipt {rid!r} candidate does not match {pinned_cand!r}')
            bound_cand = pinned_cand
        else:
            bound_cand = rec['candidate_fingerprint'] or rec['commit_sha']
        _assert_no_receipt_reuse(rec['receipt_sha256'], bound_cand)
        return dict(
            kind='cargo_v2_receipt',
            ref=ref,
            digest=rec['receipt_sha256'],
            candidate_ref=bound_cand,
            owner_epoch=owner_epoch,
            ac_version=exp_ac,
            verified_by=f'build_receipt:{rid}',
        )

    # Source 2: Operator-authorized independent Verifier / Goal V2 acceptance JSON receipt outside workspace
    file_path_str = ref[len('file:'):] if ref.startswith('file:') else (ref if ref.startswith('/') else None)
    if file_path_str:
        prow = con.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
        verified = verify_verifier_acceptance_receipt(
            receipt_file=file_path_str,
            expected_project=pid,
            expected_task=tid,
            expected_goal=task_row['goal_id'],
            expected_epoch=owner_epoch,
            expected_candidate=pinned_cand,
            expected_ac_version=exp_ac,
            owner_session=owner_sess,
            authorization=authorization,
            workspace=eff_ws,
        )
        # ID-09: Independent Verifier verification —
        #   1) Verifier session cannot equal task owner_session or original author_session.
        #   2) Registered verifier MUST have verified role='verifier' (never CONFLICT or builder/chief).
        #   3) If both author/owner and verifier are explicitly bound to a Member, they MUST NOT share member_id!
        author_sess = task_row['author_session'] or owner_sess
        require(verified['verifier_session'] != author_sess,
                f"VERIFIER_INDEPENDENCE_VIOLATION: verifier_session {verified['verifier_session']!r} matches task author_session")
        ag_row = con.execute(
            'SELECT role, role_status, member_id FROM agents WHERE project_id=? AND agent_instance_id=?',
            (pid, verified['verifier_session']),
        ).fetchone()
        if ag_row is not None:
            require(ag_row['role'] == 'verifier',
                    f"UNVERIFIED_COMPLETION_EVIDENCE: registered session {verified['verifier_session']!r} has role={ag_row['role']!r} != 'verifier'")
            require((ag_row['role_status'] or 'VERIFIED') != 'CONFLICT',
                    f"VERIFIER_INDEPENDENCE_VIOLATION: verifier session {verified['verifier_session']!r} is in role CONFLICT")
            author_mem = task_row['author_member_id']
            if not author_mem and author_sess:
                o_ag = con.execute(
                    'SELECT member_id FROM agents WHERE project_id=? AND agent_instance_id=?',
                    (pid, author_sess),
                ).fetchone()
                author_mem = o_ag['member_id'] if o_ag else None
            if author_mem and ag_row['member_id'] and ag_row['member_id'] == author_mem:
                raise ValueError(
                    f"VERIFIER_INDEPENDENCE_VIOLATION: verifier {verified['verifier_session']!r} shares bound "
                    f"member_id={author_mem!r} with task author {author_sess!r}"
                )
        _assert_no_receipt_reuse(verified['digest'], verified['candidate_ref'])
        return dict(
            kind=verified['kind'],
            ref=verified['ref'],
            digest=verified['digest'],
            evidence_digest=verified['evidence_digest'],
            candidate_ref=verified['candidate_ref'],
            owner_epoch=verified['owner_epoch'],
            ac_version=verified['ac_version'],
            verified_by=verified['verified_by'],
        )

    raise ValueError(
        f"UNVERIFIED_COMPLETION_EVIDENCE: unbacked verification_ref {ref!r}; "
        "DONE requires a verified `build_receipt:<id>` in build_receipt_refs or an operator-authorized Verifier receipt"
    )


def transition_coord_task(home, project_id, task_id, next_state, *,
                          owner_epoch, owner_session, verification_ref=None,
                          candidate_ref=None, expected_ac_version=None,
                          authorization=None, workspace=None):
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    sess = stable_id(owner_session, 'owner_session')
    require(next_state in TASK_STATES, f'invalid task state: {next_state}')
    now = utc_now()

    # Pre-read & verify external evidence BEFORE acquiring SQLite write lock (short-tx discipline).
    verified_ev = None
    if next_state == 'DONE':
        con_ro = connect(home, readonly=True)
        try:
            _require_schema_v2(con_ro)
            pre_row = con_ro.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            require(pre_row is not None, f'unknown coord task: {tid}')
            verified_ev = _verify_completion_evidence(
                con_ro, pid, pre_row, verification_ref,
                expected_candidate_ref=candidate_ref, expected_ac_version=expected_ac_version,
                authorization=authorization, workspace=workspace,
            )
            if pre_row['state'] == 'DONE' and pre_row['verification_digest'] == verified_ev['digest']:
                return dict(
                    status='ALREADY_DONE_IDEMPOTENT', project_id=pid, task_id=tid,
                    from_state='DONE', state='DONE', owner_epoch=pre_row['owner_epoch'],
                    verification=verified_ev, unlocked_tasks=[],
                    authority='coord_projection_opt_in', schema_version=SCHEMA_VERSION,
                )
        finally:
            con_ro.close()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute(
                'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)
            ).fetchone()
            require(row is not None, f'unknown coord task: {tid}')
            if next_state == 'DONE' and row['state'] == 'DONE' and verified_ev and row['verification_digest'] == verified_ev['digest']:
                return dict(
                    status='ALREADY_DONE_IDEMPOTENT', project_id=pid, task_id=tid,
                    from_state='DONE', state='DONE', owner_epoch=row['owner_epoch'],
                    verification=verified_ev, unlocked_tasks=[],
                    authority='coord_projection_opt_in', schema_version=SCHEMA_VERSION,
                )
            require(row['owner_epoch'] == int(owner_epoch) and row['owner_session'] == sess,
                    'OWNER_EPOCH_MISMATCH: only current owner epoch/session may transition task')
            allowed = VALID_TRANSITIONS.get(row['state'], ())
            require(next_state in allowed, f"illegal transition {row['state']} -> {next_state}")

            if row['candidate_ref'] and candidate_ref and row['candidate_ref'] != candidate_ref and next_state == 'DONE':
                raise ValueError('UNVERIFIED_COMPLETION_EVIDENCE: caller cannot replace pinned candidate_ref')
            eff_cand = row['candidate_ref'] or (verified_ev.get('candidate_ref') if verified_ev else candidate_ref)
            if next_state != 'DONE' and candidate_ref is not None:
                eff_cand = candidate_ref
            if next_state == 'DONE':
                # Re-verify pinned candidate/epoch/plan_version/receipt reuse INSIDE the short CAS transaction!
                require(verified_ev is not None, 'UNVERIFIED_COMPLETION_EVIDENCE: missing verified receipt')
                if row['candidate_ref'] and verified_ev.get('candidate_ref') and row['candidate_ref'] != verified_ev['candidate_ref']:
                    raise ValueError('UNVERIFIED_COMPLETION_EVIDENCE: candidate changed during verification')
                if int(row['owner_epoch']) != int(verified_ev['owner_epoch']):
                    raise ValueError('UNVERIFIED_COMPLETION_EVIDENCE: owner_epoch changed during verification')
                if row['plan_version'] is not None and int(row['plan_version']) != int(verified_ev['ac_version']):
                    raise ValueError('UNVERIFIED_COMPLETION_EVIDENCE: plan_version changed during verification')
                dup_in_tx = c.execute(
                    'SELECT task_id FROM coord_tasks WHERE project_id=? AND verification_digest=? '
                    'AND (task_id!=? OR COALESCE(candidate_ref, "")!=COALESCE(?, ""))',
                    (pid, verified_ev['digest'], tid, eff_cand or ''),
                ).fetchone()
                if dup_in_tx is not None:
                    raise ValueError('UNVERIFIED_COMPLETION_EVIDENCE: receipt already bound to another task/candidate')
                cur = c.execute(
                    'UPDATE coord_tasks SET state=?, candidate_ref=?, verification_ref=?, '
                    'verification_kind=?, verification_digest=?, verified_by=?, updated_at=? '
                    'WHERE project_id=? AND task_id=? AND owner_epoch=? AND state=? AND COALESCE(candidate_ref, "")=COALESCE(?, "")',
                    (next_state, eff_cand, verified_ev['ref'], verified_ev['kind'],
                     verified_ev['digest'], verified_ev['verified_by'], now,
                     pid, tid, int(owner_epoch), row['state'], row['candidate_ref'] or ''),
                )
            else:
                cur = c.execute(
                    'UPDATE coord_tasks SET state=?, candidate_ref=?, updated_at=? '
                    'WHERE project_id=? AND task_id=? AND owner_epoch=? AND state=?',
                    (next_state, eff_cand, now, pid, tid, int(owner_epoch), row['state']),
                )
            require(cur.rowcount == 1, 'CAS_CONFLICT: task state or owner_epoch changed concurrently')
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
            return dict(
                status='OK', project_id=pid, task_id=tid, from_state=row['state'],
                state=next_state, owner_epoch=int(owner_epoch),
                candidate_ref=eff_cand, verification=verified_ev,
                unlocked_tasks=unlocked, authority='coord_projection_opt_in',
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def update_task_scope(home, project_id, task_id, *, owner_epoch, owner_session, write_paths):
    """Explicit CAS adjustment of a claimed task's declared write_paths with conflict check (A5)."""
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id')
    sess = stable_id(owner_session, 'owner_session')
    norm_paths = [_norm_rel_path(p) for p in write_paths]
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            row = c.execute('SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)).fetchone()
            require(row is not None, f'unknown coord task: {tid}')
            require(row['owner_epoch'] == int(owner_epoch) and row['owner_session'] == sess,
                    'OWNER_EPOCH_MISMATCH: only current owner epoch/session may adjust scope')
            require(row['state'] in ACTIVE_WRITER_STATES, f"cannot adjust scope in state={row['state']}")
            eff_wt = row['worktree_id']
            if eff_wt:
                placeholders = ','.join('?' for _ in ACTIVE_WRITER_STATES)
                actives = c.execute(
                    f'SELECT task_id, owner_agent, owner_session, attempt_no, write_paths_json FROM coord_tasks '
                    f'WHERE project_id=? AND worktree_id=? AND task_id!=? AND state IN ({placeholders})',
                    (pid, eff_wt, tid, *ACTIVE_WRITER_STATES),
                ).fetchall()
                for act in actives:
                    ov = paths_overlap(norm_paths, json.loads(act['write_paths_json']))
                    if ov:
                        return dict(
                            status='SHARED_WORKTREE_CONFLICT',
                            project_id=pid, task_id=tid, worktree_id=eff_wt,
                            conflict_task_id=act['task_id'],
                            conflict_owner_agent=act['owner_agent'],
                            conflict_owner_session=act['owner_session'],
                            conflict_attempt=act['attempt_no'],
                            overlapping_paths=ov,
                            resolution_options=['wait_for_completion', 'negotiate_scope', 'use_separate_worktree', 'merge_later'],
                        )
            cur = c.execute(
                'UPDATE coord_tasks SET write_paths_json=?, updated_at=? '
                'WHERE project_id=? AND task_id=? AND owner_epoch=?',
                (json.dumps(norm_paths), now, pid, tid, int(owner_epoch)),
            )
            require(cur.rowcount == 1, 'CAS_CONFLICT')
            intent_paths = norm_paths if norm_paths else ['*']
            wi_upd = c.execute(
                "UPDATE write_intents SET paths_json=?, updated_at=? "
                "WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                (json.dumps(intent_paths), now, pid, tid),
            )
            # V15R-06: Upsert missing ACTIVE intent row (e.g. legacy whole-worktree claims) inside same CAS tx!
            if wi_upd.rowcount == 0 and eff_wt:
                c.execute(
                    'INSERT INTO write_intents(project_id, intent_id, task_id, worktree_id, '
                    'owner_agent, owner_session, paths_json, status, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (pid, f'wi-{tid}-{int(owner_epoch)}-s', tid, eff_wt, row['owner_agent'],
                     row['owner_session'], json.dumps(intent_paths), 'ACTIVE', now, now),
                )
            return dict(
                status='SCOPE_UPDATED', project_id=pid, task_id=tid,
                owner_epoch=int(owner_epoch), worktree_id=eff_wt, write_paths=norm_paths,
                effective_intent_paths=intent_paths if eff_wt else [],
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def check_write_conflicts(home, project_id):
    """Read-only report of active write intents and same-worktree overlaps for Monitor/Runtime UI (A5 / V15R-06).

    Also synthesizes active intents for any claimed `coord_tasks` row lacking an explicit `write_intents` row
    so missing intent rows NEVER masquerade as "no conflict".
    """
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        intents = [dict(r) for r in con.execute(
            "SELECT intent_id, task_id, worktree_id, owner_agent, owner_session, paths_json, status, created_at, updated_at "
            "FROM write_intents WHERE project_id=? AND status='ACTIVE' ORDER BY worktree_id, task_id",
            (pid,),
        ).fetchall()]
        seen_tasks = set()
        for it in intents:
            it['paths'] = json.loads(it.pop('paths_json')) or ['*']
            seen_tasks.add(it['task_id'])
        ph = ','.join('?' for _ in ACTIVE_WRITER_STATES)
        active_tasks = [dict(r) for r in con.execute(
            f'SELECT task_id, state, owner_agent, owner_session, owner_epoch, worktree_id, write_paths_json, created_at, updated_at '
            f'FROM coord_tasks WHERE project_id=? AND state IN ({ph}) ORDER BY worktree_id, task_id',
            (pid, *ACTIVE_WRITER_STATES),
        ).fetchall()]
        for t in active_tasks:
            t_paths = json.loads(t['write_paths_json']) or ['*']
            if t['worktree_id'] and t['task_id'] not in seen_tasks:
                intents.append(dict(
                    intent_id=f"synth-{t['task_id']}-{t['owner_epoch']}",
                    task_id=t['task_id'],
                    worktree_id=t['worktree_id'],
                    owner_agent=t['owner_agent'],
                    owner_session=t['owner_session'],
                    paths=t_paths,
                    status='ACTIVE',
                    synthesized_from_active_task=True,
                    created_at=t['created_at'],
                    updated_at=t['updated_at'],
                ))
        conflicts = []
        for i in range(len(intents)):
            for j in range(i + 1, len(intents)):
                a, b = intents[i], intents[j]
                if a['worktree_id'] and a['worktree_id'] == b['worktree_id'] and a['task_id'] != b['task_id']:
                    ov = paths_overlap(a['paths'], b['paths'])
                    if ov:
                        conflicts.append(dict(
                            worktree_id=a['worktree_id'],
                            conflict_type='same_worktree_path_overlap',
                            overlapping_paths=ov,
                            party_a={'task_id': a['task_id'], 'owner_agent': a['owner_agent'], 'owner_session': a['owner_session']},
                            party_b={'task_id': b['task_id'], 'owner_agent': b['owner_agent'], 'owner_session': b['owner_session']},
                            resolution_options=['wait_for_completion', 'negotiate_scope', 'use_separate_worktree', 'merge_later'],
                        ))
        return dict(
            status='OK', project_id=pid, active_intents=intents,
            conflicts=conflicts, conflict_count=len(conflicts),
            schema_version=SCHEMA_VERSION,
        )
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
                         revision, status, approval_ref, supersedes, content_sha256, authority_path,
                         authorization=None, workspace=None):
    """Store a read-only reference to an authoritative review_records.py decision (A2 / G3 / V15R-05).

    Thin wrapper unified with `sync_decision_from_review_record`:
      - For `status == 'APPROVED'`, delegates strictly to `sync_decision_from_review_record` so BOTH
        entry points share a SINGLE atomic revision/supersede/outbox transaction!
      - Unverified `DRAFT`/`PROPOSAL` rows NEVER overwrite or supersede an existing `VERIFIED_HUMAN` decision.
    """
    from .mailbox import sync_decision_from_review_record

    pid = stable_id(project_id, 'project_id')
    did = stable_id(decision_id, 'decision_id')
    require(scope_level in ('goal', 'project', 'task'), f'invalid scope_level: {scope_level}')
    require(status in ('DRAFT', 'PROPOSAL', 'APPROVED', 'SUPERSEDED', 'REVOKED'), f'invalid decision status: {status}')
    auth_p = Path(authority_path)
    require(auth_p.is_absolute() and '..' not in auth_p.parts, 'authority_path must be canonical absolute')

    if status == 'APPROVED':
        res = sync_decision_from_review_record(
            home, pid, str(auth_p),
            authorization=authorization,
            workspace=workspace,
            decision_id=did,
            scope_level=scope_level,
        )
        res['authority'] = 'reference_only'
        res.setdefault('decision_status', 'APPROVED')
        return res

    now = utc_now()
    eff_rev = int(revision)
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, eff_rev),
            ).fetchone()
            if ex is not None:
                if ex['trust_status'] == 'VERIFIED_HUMAN' and status in ('DRAFT', 'PROPOSAL'):
                    raise ValueError(
                        f"UNVERIFIED_PROPOSAL_CANNOT_OVERWRITE_APPROVED: {did}@r{eff_rev} is VERIFIED_HUMAN"
                    )
                if status in ('SUPERSEDED', 'REVOKED') and ex['status'] != status:
                    c.execute(
                        'UPDATE decision_refs SET status=?, observed_at=? '
                        'WHERE project_id=? AND decision_id=? AND revision=?',
                        (status, now, pid, did, eff_rev),
                    )
                    return dict(status='UPDATED', project_id=pid, decision_id=did, revision=eff_rev,
                                decision_status=status, trust_status=ex['trust_status'],
                                authority='reference_only', schema_version=SCHEMA_VERSION)
                if ex['content_sha256'] == content_sha256:
                    return dict(status='UNCHANGED', project_id=pid, decision_id=did,
                                revision=eff_rev, trust_status=ex['trust_status'], authority='reference_only')
                return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did,
                            revision=eff_rev, existing_sha256=ex['content_sha256'],
                            incoming_sha256=content_sha256, authority='reference_only')
            c.execute(
                'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                'status, trust_status, approval_ref, approver, principal, decision_summary, '
                'evidence_refs_json, supersedes, content_sha256, authority_path, observed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, did, scope_level, str(scope_ref), eff_rev, status, 'UNVERIFIED_PROPOSAL',
                 approval_ref, None, None, None, '[]',
                 supersedes, content_sha256, str(auth_p), now),
            )
            return dict(status='PROJECTED', project_id=pid, decision_id=did,
                        scope_level=scope_level, scope_ref=str(scope_ref),
                        revision=eff_rev, decision_status=status, trust_status='UNVERIFIED_PROPOSAL',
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
