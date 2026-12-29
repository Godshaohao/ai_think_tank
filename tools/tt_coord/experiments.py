"""P5: Agent Fork / Experiment candidate isolation, shared budget, and approval gate (§8.1-8.3).

Guarantees:
  - Distinct worktree_id & branch_ref per candidate (UNIQUE constraints prevent cross-candidate overwrites).
  - Unapproved candidates stay in `PROPOSED`/`VERIFIED`/`FAILED` inside `experiment_candidates` and NEVER
    enter formal `decision_refs`.
  - Shared experiment budget (`budget_total`) accounts for all candidate allocations & measured usage.
  - Approval requires independent `verification_ref`, Decision Expert `review_ref`, human `approval_ref`,
    and pre-merge `integration_check_ref` (never selects winner by model vote; never auto-merges).
  - Explicitly labels `fork_kind` (`native_fork` vs `reconstructed_fork`).
"""
from __future__ import annotations

import json
import sqlite3
import uuid

from tt_build.project import require
from .store import SCHEMA_VERSION, _require_schema_v2, connect, stable_id, utc_now, write_tx

FORK_KINDS = ('native_fork', 'reconstructed_fork')
CANDIDATE_STATUSES = ('PROPOSED', 'RUNNING', 'SUBMITTED', 'VERIFIED', 'FAILED', 'ABORTED', 'APPROVED', 'REJECTED')


def create_experiment(home, project_id, *, base_commit, budget_total, created_by,
                      goal_id=None, parent_task_id=None, parent_session_id=None,
                      base_context_pack_id=None, baseline_acceptance_ref=None,
                      dataset_digest=None, fork_kind='reconstructed_fork', experiment_id=None):
    pid = stable_id(project_id, 'project_id')
    require(isinstance(base_commit, str) and base_commit.strip(), 'base_commit required')
    require(int(budget_total) > 0, 'budget_total must be > 0')
    require(fork_kind in FORK_KINDS, f'invalid fork_kind: {fork_kind}')
    creator = stable_id(created_by, 'created_by')
    eid = stable_id(experiment_id, 'experiment_id') if experiment_id else f'exp-{uuid.uuid4().hex[:12]}'
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                    'unknown project_id')
            require(c.execute('SELECT 1 FROM experiments WHERE experiment_id=?', (eid,)).fetchone() is None,
                    f'experiment already exists: {eid}')
            c.execute(
                'INSERT INTO experiments(experiment_id, project_id, goal_id, parent_task_id, parent_session_id, '
                'base_commit, base_context_pack_id, baseline_acceptance_ref, dataset_digest, fork_kind, '
                'budget_total, spent_total, created_by, status, winning_candidate_id, approval_ref, '
                'review_ref, integration_check_ref, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, NULL, NULL, NULL, ?, ?)',
                (eid, pid, goal_id, parent_task_id, parent_session_id, base_commit.strip(),
                 base_context_pack_id, baseline_acceptance_ref, dataset_digest, fork_kind,
                 int(budget_total), creator, 'OPEN', now, now),
            )
            return dict(status='CREATED', experiment_id=eid, project_id=pid,
                        base_commit=base_commit.strip(), fork_kind=fork_kind,
                        budget_total=int(budget_total), schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def add_candidate(home, project_id, experiment_id, *, hypothesis, role_model,
                  worktree_id, branch_ref, allocated_budget, session_id=None,
                  task_id=None, candidate_id=None):
    pid = stable_id(project_id, 'project_id')
    eid = stable_id(experiment_id, 'experiment_id')
    wt = stable_id(worktree_id, 'worktree_id')
    require(isinstance(branch_ref, str) and branch_ref.strip(), 'branch_ref required')
    require(isinstance(hypothesis, str) and hypothesis.strip(), 'hypothesis required')
    require(isinstance(role_model, str) and role_model.strip(), 'role_model required')
    alloc = int(allocated_budget)
    require(alloc > 0, 'allocated_budget must be > 0')
    cid = stable_id(candidate_id, 'candidate_id') if candidate_id else f'cand-{uuid.uuid4().hex[:10]}'
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            exp = c.execute(
                'SELECT * FROM experiments WHERE project_id=? AND experiment_id=?', (pid, eid)
            ).fetchone()
            require(exp is not None, f'unknown experiment: {eid}')
            require(exp['status'] == 'OPEN', f"experiment status={exp['status']} is not OPEN")

            used_alloc = c.execute(
                'SELECT COALESCE(SUM(allocated_budget), 0) FROM experiment_candidates WHERE experiment_id=?',
                (eid,),
            ).fetchone()[0]
            require(used_alloc + alloc <= exp['budget_total'],
                    f"BUDGET_EXCEEDED: allocated {used_alloc + alloc} > budget_total {exp['budget_total']}")

            try:
                c.execute(
                    'INSERT INTO experiment_candidates(candidate_id, experiment_id, project_id, hypothesis, '
                    'role_model, session_id, task_id, worktree_id, branch_ref, owner_epoch, '
                    'allocated_budget, measured_usage, artifact_ref, verification_ref, metrics_json, '
                    'status, created_at, updated_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, NULL, NULL, ?, ?, ?, ?)',
                    (cid, eid, pid, hypothesis.strip(), role_model.strip(), session_id, task_id,
                     wt, branch_ref.strip(), alloc, '{}', 'PROPOSED', now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f'CANDIDATE_ISOLATION_CONFLICT: worktree_id or branch_ref already used in {eid}') from exc

            return dict(status='PROPOSED', experiment_id=eid, candidate_id=cid, project_id=pid,
                        worktree_id=wt, branch_ref=branch_ref.strip(), allocated_budget=alloc,
                        isolated_from_formal_decisions=True, schema_version=SCHEMA_VERSION)
        return write_tx(con, op)
    finally:
        con.close()


def record_candidate_result(home, project_id, experiment_id, candidate_id, *,
                            status, measured_usage=0, artifact_ref=None,
                            verification_ref=None, metrics=None):
    pid = stable_id(project_id, 'project_id')
    eid = stable_id(experiment_id, 'experiment_id')
    cid = stable_id(candidate_id, 'candidate_id')
    require(status in ('RUNNING', 'SUBMITTED', 'VERIFIED', 'FAILED', 'ABORTED'),
            f'invalid candidate result status: {status}')
    if status == 'VERIFIED':
        require(isinstance(verification_ref, str) and verification_ref.strip(),
                'VERIFIED candidate requires independent verification_ref')
    usage_val = max(0, int(measured_usage))
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            exp = c.execute(
                'SELECT * FROM experiments WHERE project_id=? AND experiment_id=?', (pid, eid)
            ).fetchone()
            require(exp is not None, f'unknown experiment: {eid}')
            cand = c.execute(
                'SELECT * FROM experiment_candidates WHERE project_id=? AND experiment_id=? AND candidate_id=?',
                (pid, eid, cid),
            ).fetchone()
            require(cand is not None, f'unknown candidate: {cid}')

            new_cand_usage = cand['measured_usage'] + usage_val
            other_spent = c.execute(
                'SELECT COALESCE(SUM(measured_usage), 0) FROM experiment_candidates '
                'WHERE experiment_id=? AND candidate_id!=?', (eid, cid)
            ).fetchone()[0]
            new_total_spent = other_spent + new_cand_usage
            over_budget = new_total_spent > exp['budget_total']

            eff_status = 'ABORTED' if over_budget else status
            c.execute(
                'UPDATE experiment_candidates SET status=?, measured_usage=?, '
                'artifact_ref=COALESCE(?, artifact_ref), verification_ref=COALESCE(?, verification_ref), '
                'metrics_json=?, updated_at=? WHERE candidate_id=?',
                (eff_status, new_cand_usage, artifact_ref, verification_ref,
                 json.dumps(metrics or {}, ensure_ascii=False, sort_keys=True), now, cid),
            )
            c.execute(
                'UPDATE experiments SET spent_total=?, updated_at=? WHERE experiment_id=?',
                (new_total_spent, now, eid),
            )
            return dict(
                status='BUDGET_EXCEEDED' if over_budget else 'RECORDED',
                experiment_id=eid, candidate_id=cid, candidate_status=eff_status,
                measured_usage=new_cand_usage, spent_total=new_total_spent,
                budget_total=exp['budget_total'], schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def approve_candidate(home, project_id, experiment_id, candidate_id, *,
                      approval_ref, review_ref, integration_check_ref):
    """Approve a single VERIFIED candidate with human approval_ref, Decision Expert review_ref, and integration check."""
    pid = stable_id(project_id, 'project_id')
    eid = stable_id(experiment_id, 'experiment_id')
    cid = stable_id(candidate_id, 'candidate_id')
    require(isinstance(approval_ref, str) and approval_ref.strip(), 'human approval_ref required')
    require(isinstance(review_ref, str) and review_ref.strip(), 'Decision Expert review_ref required')
    require(isinstance(integration_check_ref, str) and integration_check_ref.strip(), 'integration_check_ref required')
    now = utc_now()

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            exp = c.execute(
                'SELECT * FROM experiments WHERE project_id=? AND experiment_id=?', (pid, eid)
            ).fetchone()
            require(exp is not None, f'unknown experiment: {eid}')
            cand = c.execute(
                'SELECT * FROM experiment_candidates WHERE project_id=? AND experiment_id=? AND candidate_id=?',
                (pid, eid, cid),
            ).fetchone()
            require(cand is not None, f'unknown candidate: {cid}')
            require(cand['status'] == 'VERIFIED' and cand['verification_ref'],
                    f"UNVERIFIED_CANDIDATE: candidate status={cand['status']} cannot be approved without Verifier evidence")

            c.execute(
                "UPDATE experiment_candidates SET status='APPROVED', updated_at=? WHERE candidate_id=?",
                (now, cid),
            )
            c.execute(
                "UPDATE experiment_candidates SET status='REJECTED', updated_at=? "
                "WHERE experiment_id=? AND candidate_id!=? AND status NOT IN ('FAILED', 'ABORTED')",
                (now, eid, cid),
            )
            c.execute(
                "UPDATE experiments SET status='APPROVED', winning_candidate_id=?, approval_ref=?, "
                'review_ref=?, integration_check_ref=?, updated_at=? WHERE experiment_id=?',
                (cid, approval_ref.strip(), review_ref.strip(), integration_check_ref.strip(), now, eid),
            )
            return dict(
                status='APPROVED',
                experiment_id=eid, winning_candidate_id=cid,
                verification_ref=cand['verification_ref'],
                review_ref=review_ref.strip(), approval_ref=approval_ref.strip(),
                integration_check_ref=integration_check_ref.strip(),
                auto_merged=False,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def compare_experiment(home, project_id, experiment_id):
    pid = stable_id(project_id, 'project_id')
    eid = stable_id(experiment_id, 'experiment_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        exp = c_row = con.execute(
            'SELECT * FROM experiments WHERE project_id=? AND experiment_id=?', (pid, eid)
        ).fetchone()
        require(exp is not None, f'unknown experiment: {eid}')
        cands = [dict(r) for r in con.execute(
            'SELECT * FROM experiment_candidates WHERE experiment_id=? ORDER BY candidate_id', (eid,)
        ).fetchall()]
        for row in cands:
            row['metrics'] = json.loads(row.pop('metrics_json') or '{}')
        return dict(
            status='OK',
            experiment=dict(c_row),
            candidates=cands,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()


def list_experiments(home, project_id):
    pid = stable_id(project_id, 'project_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        rows = [dict(r) for r in con.execute(
            'SELECT * FROM experiments WHERE project_id=? ORDER BY created_at DESC LIMIT 50', (pid,)
        ).fetchall()]
        return dict(status='OK', project_id=pid, experiments=rows, schema_version=SCHEMA_VERSION)
    finally:
        con.close()
