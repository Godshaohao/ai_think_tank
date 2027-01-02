"""Operator-authorized Decision Policy & Delegated Decision Authority (v1.6 AU-02..07, DE-01..08).

Single unified authority bridge on top of `goal_loop_v2.review_records` and SQLite `decision_policies`/`decision_refs`:
  - Three orthogonal variables: `autonomy`, `risk_appetite`, `architecture.priority` (+ `scope_preferences`)
  - Hard floor `HARD_RESERVED_ACTIONS` cannot be delegated even under `autonomy='autonomous'`
  - Decision Expert formal decisions produce `proof_kind='POLICY_AUTHORIZED'` (NEVER `'VERIFIED_HUMAN'`)
  - Enforces verified SQLite caller role (`decision-expert` + `role_status='VERIFIED'`), CAS `expected_revision`,
    zero unresolved BLOCKING objections on target scope, and non-overwrite of reserved `VERIFIED_HUMAN` decisions
  - Human `VERIFIED_HUMAN` revisions always supersede `POLICY_AUTHORIZED` revisions cleanly
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

from tt_build.project import require
from .mailbox import flush_decision_outbox
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    sanitize_untrusted_text,
    stable_id,
    utc_now,
    write_tx,
)


def _parse_utc(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _is_expired(valid_until, now_iso=None):
    if not valid_until:
        return False
    exp = _parse_utc(valid_until)
    if exp is None:
        return True
    now_dt = _parse_utc(now_iso) if now_iso else datetime.datetime.now(datetime.timezone.utc)
    return exp <= now_dt


def activate_decision_policy(home, project_id, policy_file, *, authorization=None, workspace=None, now_iso=None):
    """Verify an operator-authorized Decision Policy file and activate it in `decision_policies` via CAS."""
    from goal_loop_v2.review_records import verify_decision_policy_record

    pid = stable_id(project_id, 'project_id')
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    verified = verify_decision_policy_record(
        policy_file,
        expected_project=pid,
        authorization=authorization,
        workspace=eff_ws,
        now_iso=now_iso,
    )
    pol_id = stable_id(verified['policy_id'], 'policy_id')
    rev = int(verified['policy_revision'])
    now = now_iso or utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            ex = c.execute(
                'SELECT * FROM decision_policies WHERE project_id=? AND policy_id=? AND policy_revision=?',
                (pid, pol_id, rev),
            ).fetchone()
            if ex is not None:
                if ex['policy_digest'] == verified['policy_digest']:
                    return dict(status='IDEMPOTENT_REPLAY', policy=dict(ex), schema_version=SCHEMA_VERSION)
                raise ValueError(
                    f"POLICY_REVISION_CONFLICT: {pol_id}@r{rev} already exists with different digest"
                )
            max_row = c.execute(
                'SELECT MAX(policy_revision) AS mr FROM decision_policies WHERE project_id=? AND policy_id=?',
                (pid, pol_id),
            ).fetchone()
            if max_row and max_row['mr'] is not None and rev < int(max_row['mr']):
                raise ValueError(f"STALE_POLICY_REVISION: incoming r{rev} < current r{max_row['mr']}")
            c.execute(
                "UPDATE decision_policies SET status='SUPERSEDED' "
                "WHERE project_id=? AND policy_id=? AND status='ACTIVE'",
                (pid, pol_id),
            )
            c.execute(
                'INSERT INTO decision_policies(project_id, policy_id, policy_revision, autonomy, risk_appetite, '
                'arch_priority, scope_preferences_json, authority_json, status, policy_digest, authority_path, '
                'approved_by, principal, valid_until, activated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, pol_id, rev, verified['autonomy'], verified['risk_appetite'], verified['arch_priority'],
                 json.dumps(verified['scope_preferences'], ensure_ascii=False, sort_keys=True),
                 json.dumps(verified['authority'], ensure_ascii=False, sort_keys=True),
                 'ACTIVE', verified['policy_digest'], verified['authority_path'],
                 verified['approver'], verified['principal'], verified['valid_until'], now),
            )
            row = dict(c.execute(
                'SELECT * FROM decision_policies WHERE project_id=? AND policy_id=? AND policy_revision=?',
                (pid, pol_id, rev),
            ).fetchone())
            return dict(status='ACTIVATED', policy=row, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def revoke_decision_policy(home, project_id, policy_id, *, reason='operator_revoked',
                           authorization=None, workspace=None, policy_revision=None):
    """Revoke an active Decision Policy (preserves historical records; blocks subsequent delegated actions)."""
    from goal_loop_v2.review_records import AUTHORIZATION_ENV, _assert_scope_authorized, _scope_config
    import os

    pid = stable_id(project_id, 'project_id')
    pol_id = stable_id(policy_id, 'policy_id')
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    require(isinstance(auth_path, str) and auth_path.strip(), 'UNVERIFIED_POLICY_REVOKE: operator authorization required')

    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    _, _, config = _scope_config(eff_ws, auth_path)
    _assert_scope_authorized(config, expected_project=pid, required_actions=('decision', 'policy'),
                             code='UNVERIFIED_POLICY_REVOKE')
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            if policy_revision is not None:
                cur = c.execute(
                    "UPDATE decision_policies SET status='REVOKED', revoked_at=?, revoke_reason=? "
                    "WHERE project_id=? AND policy_id=? AND policy_revision=? AND status='ACTIVE'",
                    (now, sanitize_untrusted_text(reason, 200), pid, pol_id, int(policy_revision)),
                )
            else:
                cur = c.execute(
                    "UPDATE decision_policies SET status='REVOKED', revoked_at=?, revoke_reason=? "
                    "WHERE project_id=? AND policy_id=? AND status='ACTIVE'",
                    (now, sanitize_untrusted_text(reason, 200), pid, pol_id),
                )
            require(cur.rowcount >= 1, f'NO_ACTIVE_POLICY: no active policy found for {pol_id}')
            return dict(status='REVOKED', project_id=pid, policy_id=pol_id, revoked_count=cur.rowcount,
                        revoked_at=now, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def active_decision_policy(home, project_id, *, policy_id=None, now_iso=None):
    """Return active non-expired decision policy (or None) without mutating DB."""
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        if policy_id:
            row = con.execute(
                "SELECT * FROM decision_policies WHERE project_id=? AND policy_id=? AND status='ACTIVE' "
                "ORDER BY policy_revision DESC LIMIT 1",
                (pid, stable_id(policy_id, 'policy_id')),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM decision_policies WHERE project_id=? AND status='ACTIVE' "
                "ORDER BY activated_at DESC, policy_revision DESC LIMIT 1",
                (pid,),
            ).fetchone()
        if row is None:
            return dict(status='NO_ACTIVE_POLICY', project_id=pid, policy=None, schema_version=SCHEMA_VERSION)
        d = dict(row)
        d['scope_preferences'] = json.loads(d.get('scope_preferences_json') or '[]')
        d['authority'] = json.loads(d.get('authority_json') or '{}')
        expired = _is_expired(d.get('valid_until'), now_iso=now_iso)
        return dict(
            status='EXPIRED' if expired else 'ACTIVE',
            project_id=pid,
            policy=d,
            expired=expired,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def evaluate_decision_route(home, project_id, *, operation, scope_level='goal', scope_ref=None,
                            worktree_id=None, caller_session=None, review_depth='L2',
                            policy_id=None, now_iso=None):
    """Deterministic 3-axis policy & authority router (v1.6 AU-02..07).

    Never trusts model self-reported confidence or risk score; checks:
      1) Hard reserved actions -> always RESERVED_HUMAN_REQUIRED
      2) Active non-expired policy presence
      3) Exact scope intersection (goal_ids / worktree_ids; never prefix match!)
      4) Caller verified role from SQLite (if caller_session given)
      5) Effective architecture priority (task/scope preference override without expanding authority)
    """
    from goal_loop_v2.review_records import HARD_RESERVED_ACTIONS

    pid = stable_id(project_id, 'project_id')
    op_s = str(operation or '').strip()
    require(bool(op_s), 'operation required')
    if op_s in HARD_RESERVED_ACTIONS:
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='RESERVED_ACTION_HUMAN_REQUIRED',
            operation=op_s, review_depth=review_depth,
        )

    pol_res = active_decision_policy(home, pid, policy_id=policy_id, now_iso=now_iso)
    if pol_res['status'] != 'ACTIVE' or not pol_res['policy']:
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='POLICY_EXPIRED' if pol_res['status'] == 'EXPIRED' else 'NO_ACTIVE_POLICY',
            operation=op_s, review_depth=review_depth,
        )

    pol = pol_res['policy']
    auth = pol['authority']
    reserved = HARD_RESERVED_ACTIONS | set(auth.get('reserved_actions') or [])
    if op_s in reserved:
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='POLICY_RESERVED_ACTION',
            operation=op_s, policy_id=pol['policy_id'], policy_revision=pol['policy_revision'],
        )
    if op_s not in set(auth.get('delegated_decisions') or []):
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='OPERATION_NOT_DELEGATED',
            operation=op_s, policy_id=pol['policy_id'], policy_revision=pol['policy_revision'],
        )

    allowed_scope = auth.get('allowed_scope') or {}
    goal_allow = allowed_scope.get('goal_ids')
    wt_allow = allowed_scope.get('worktree_ids')
    if goal_allow is not None:
        if scope_level == 'goal' and (not scope_ref or scope_ref not in set(goal_allow)):
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_OUT_OF_POLICY_GOAL',
                operation=op_s, scope_ref=scope_ref, policy_id=pol['policy_id'],
            )
    if wt_allow is not None and worktree_id is not None:
        if worktree_id not in set(wt_allow):
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_OUT_OF_POLICY_WORKTREE',
                operation=op_s, worktree_id=worktree_id, policy_id=pol['policy_id'],
            )

    caller_role = None
    if caller_session:
        con = connect(home, readonly=True)
        try:
            ag = con.execute(
                'SELECT role, role_status FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, stable_id(caller_session, 'caller_session')),
            ).fetchone()
        finally:
            con.close()
        if ag is None or ag['role'] == 'UNKNOWN' or ag['role_status'] != 'VERIFIED':
            return dict(
                allowed=False, decision_authority='BLOCKED',
                reason_code='CALLER_ROLE_UNVERIFIED',
                operation=op_s, caller_session=caller_session,
            )
        caller_role = ag['role']
        if caller_role not in set(auth.get('allowed_roles') or []):
            return dict(
                allowed=False, decision_authority='BLOCKED',
                reason_code='CALLER_ROLE_NOT_AUTHORIZED',
                operation=op_s, caller_role=caller_role,
            )

    # Resolve effective architecture priority via exact scope_preferences match (soft preference only; never expands authority)
    eff_priority = pol['arch_priority']
    for sp in pol['scope_preferences']:
        if sp.get('scope') in (scope_ref, f'{scope_level}:{scope_ref}'):
            eff_priority = sp['priority']
            break

    # Consultative autonomy always asks human before committing formal decisions; delegated/autonomous allow authorized DE execution
    if pol['autonomy'] == 'consultative':
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='CONSULTATIVE_AUTONOMY_REQUIRES_CONFIRMATION',
            autonomy=pol['autonomy'], risk_appetite=pol['risk_appetite'],
            effective_priority=eff_priority,
            policy_id=pol['policy_id'], policy_revision=pol['policy_revision'],
        )

    return dict(
        allowed=True,
        decision_authority='POLICY_AUTHORIZED',
        reason_code='DELEGATED_IN_SCOPE',
        operation=op_s,
        review_depth=review_depth,
        autonomy=pol['autonomy'],
        risk_appetite=pol['risk_appetite'],
        effective_priority=eff_priority,
        caller_role=caller_role,
        policy_id=pol['policy_id'],
        policy_revision=pol['policy_revision'],
        policy_digest=pol['policy_digest'],
    )


def activate_policy_decision(home, project_id, decision_file, *, policy_id=None,
                             authorization=None, workspace=None, expected_revision=None,
                             notify_chiefs=(), now_iso=None):
    """Verify & activate a Decision Expert formal decision under an active operator-authorized policy (DE-01..08).

    Enforces:
      - Verified SQLite caller (`decider_session`) has `role='decision-expert'` and `role_status='VERIFIED'`
      - Zero open BLOCKING objections on target scope
      - CAS on `expected_revision` (prevents racing DE last-write-wins!)
      - Cannot overwrite a `VERIFIED_HUMAN` decision unless policy explicitly enables `allow_supersede_human_technical`
      - Always writes `proof_kind='POLICY_AUTHORIZED'` / `trust_status='POLICY_AUTHORIZED'` (NEVER `'VERIFIED_HUMAN'`)
    """
    from goal_loop_v2.review_records import verify_policy_authorized_decision_record

    pid = stable_id(project_id, 'project_id')
    pol_res = active_decision_policy(home, pid, policy_id=policy_id, now_iso=now_iso)
    require(pol_res['status'] == 'ACTIVE' and pol_res['policy'] is not None,
            f"POLICY_UNAVAILABLE: cannot activate delegated decision ({pol_res['status']})")
    pol = pol_res['policy']
    require(pol['autonomy'] in ('delegated', 'autonomous'),
            f"AUTONOMY_INSUFFICIENT: policy autonomy={pol['autonomy']!r} does not permit autonomous decision activation")

    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    verified = verify_policy_authorized_decision_record(
        decision_file,
        expected_project=pid,
        policy_record=pol,
        authorization=authorization,
        workspace=eff_ws,
        now_iso=now_iso,
    )
    did = stable_id(verified['decision_id'], 'decision_id')
    rev = int(verified['revision'])
    csha = verified['content_sha256']
    eff_scope_level = verified['scope_level']
    eff_scope_ref = verified['scope_ref']
    now = now_iso or utc_now()
    mid = f"pdec-{did}-r{rev}-{csha[:8]}"
    outbox_id = f"out-{did}-r{rev}-{csha[:8]}"

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            # 1. Re-verify policy is still ACTIVE inside the write transaction!
            cur_pol = c.execute(
                "SELECT status, valid_until FROM decision_policies "
                "WHERE project_id=? AND policy_id=? AND policy_revision=?",
                (pid, pol['policy_id'], int(pol['policy_revision'])),
            ).fetchone()
            require(cur_pol is not None and cur_pol['status'] == 'ACTIVE' and not _is_expired(cur_pol['valid_until'], now_iso=now_iso),
                    'POLICY_REVOKED_OR_EXPIRED: active policy changed concurrently')

            # 2. Verify decider_session in SQLite is actually a VERIFIED decision-expert (never trust file claim alone!)
            dec_ag = c.execute(
                'SELECT role, role_status, role_revision FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, verified['decider_session']),
            ).fetchone()
            require(dec_ag is not None and dec_ag['role'] == 'decision-expert' and dec_ag['role_status'] == 'VERIFIED',
                    f"UNVERIFIED_DECIDER_IDENTITY: session {verified['decider_session']!r} is not a VERIFIED decision-expert in SQLite")

            # 3. Block activation if there are unresolved BLOCKING objections matching this scope!
            open_blockers = c.execute(
                "SELECT objection_id, impact_refs_json FROM objections "
                "WHERE project_id=? AND status='OPEN' AND severity='BLOCKING'",
                (pid,),
            ).fetchall()
            target_tokens = {f'{eff_scope_level}:{eff_scope_ref}', eff_scope_ref}
            if verified.get('goal_id'):
                target_tokens.add(f"goal:{verified['goal_id']}")
            for ob in open_blockers:
                impacts = json.loads(ob['impact_refs_json'] or '[]')
                if not impacts or any(str(tok).strip() in target_tokens for tok in impacts):
                    raise ValueError(
                        f"BLOCKING_OBJECTION_UNRESOLVED: cannot activate {did} while blocking objection {ob['objection_id']!r} is OPEN"
                    )

            # 4. Idempotent replay or conflict check on (pid, did, rev)
            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, rev),
            ).fetchone()
            if ex is not None:
                if ex['content_sha256'] == csha and ex['proof_kind'] == 'POLICY_AUTHORIZED':
                    return dict(status='IDEMPOTENT_REPLAY', project_id=pid, decision_id=did, revision=rev,
                                proof_kind='POLICY_AUTHORIZED', targets=[], outbox_id=None)
                return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did, revision=rev,
                            existing_sha256=ex['content_sha256'], incoming_sha256=csha, targets=[], outbox_id=None)

            # 5. CAS check on current max revision & protect VERIFIED_HUMAN from unauthorized machine override (DE-03/DE-05)
            cur_active = c.execute(
                "SELECT revision, trust_status, proof_kind FROM decision_refs "
                "WHERE project_id=? AND decision_id=? AND status='APPROVED' "
                "ORDER BY revision DESC LIMIT 1",
                (pid, did),
            ).fetchone()
            cur_max_rev = int(cur_active['revision']) if cur_active else 0
            if expected_revision is not None:
                require(cur_max_rev == int(expected_revision),
                        f'CAS_REVISION_CONFLICT: expected current revision {expected_revision}, actual {cur_max_rev}')
            require(rev > cur_max_rev, f'STALE_REVISION_REPLAY: incoming r{rev} <= current r{cur_max_rev}')
            if cur_active and cur_active['trust_status'] == 'VERIFIED_HUMAN' and not verified['allow_supersede_human_technical']:
                raise ValueError(
                    f"HUMAN_DECISION_PROTECTED: policy-authorized decision {did}@r{rev} cannot supersede "
                    f"VERIFIED_HUMAN r{cur_max_rev} without explicit allow_supersede_human_technical grant"
                )

            c.execute(
                "UPDATE decision_refs SET status='SUPERSEDED' "
                "WHERE project_id=? AND decision_id=? AND scope_level=? AND scope_ref=? AND revision < ? AND status='APPROVED'",
                (pid, did, eff_scope_level, eff_scope_ref, rev),
            )
            c.execute(
                'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                'status, trust_status, proof_kind, policy_id, policy_revision, policy_digest, '
                'decider_session, decider_role, decider_role_revision, approval_ref, approver, principal, '
                'decision_summary, evidence_refs_json, supersedes, content_sha256, authority_path, observed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, did, eff_scope_level, eff_scope_ref, rev, 'APPROVED',
                 'POLICY_AUTHORIZED', 'POLICY_AUTHORIZED',
                 verified['policy_id'], verified['policy_revision'], verified['policy_digest'],
                 verified['decider_session'], verified['decider_role'], verified['decider_role_revision'],
                 verified['approval_ref'], verified['approver'], verified['principal'],
                 verified['decision_summary'], json.dumps(verified['evidence_refs'], ensure_ascii=False),
                 verified['supersedes'], csha, verified['authority_path'], now),
            )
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
                status='ACTIVATED',
                project_id=pid,
                decision_id=did,
                revision=rev,
                scope_level=eff_scope_level,
                scope_ref=eff_scope_ref,
                proof_kind='POLICY_AUTHORIZED',
                trust_status='POLICY_AUTHORIZED',
                policy_id=verified['policy_id'],
                policy_revision=verified['policy_revision'],
                policy_digest=verified['policy_digest'],
                decider_session=verified['decider_session'],
                decision_summary=verified['decision_summary'],
                content_sha256=csha,
                targets=targets,
                outbox_id=outbox_id if targets else None,
            )
        res = write_tx(con, op)
    finally:
        con.close()

    if res.get('targets') and res['status'] == 'ACTIVATED':
        flushed = flush_decision_outbox(home, pid, outbox_id=outbox_id)
        if flushed['delivered']:
            res['notification'] = flushed['delivered'][0]['message']
    res['schema_version'] = SCHEMA_VERSION
    return res
