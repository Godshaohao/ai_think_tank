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
import os
from pathlib import Path
import re
import subprocess
import uuid

from tt_build.project import require
from .mailbox import flush_decision_outbox
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    normalize_agent_status,
    sanitize_untrusted_text,
    sha256_bytes,
    stable_id,
    utc_now,
    write_tx,
)

_HEX_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')


def compute_behavioral_requirements(autonomy, risk_appetite, effective_priority, review_depth='L2'):
    """Convert the 3 orthogonal policy axes into concrete, machine-checkable behavioral rules (v1.6.1 Batch F)."""
    if autonomy == 'consultative':
        auto_rules = {
            'require_human_confirmation': True,
            'allow_policy_activation': False,
            'auto_dispatch_after_decision': False,
            'handoff_mode': 'human_approval_required',
        }
    elif autonomy == 'delegated':
        auto_rules = {
            'require_human_confirmation': False,
            'allow_policy_activation': True,
            'auto_dispatch_after_decision': False,
            'handoff_mode': 'de_formalizes_chief_confirms_plan_dispatch',
        }
    else:  # autonomous
        auto_rules = {
            'require_human_confirmation': False,
            'allow_policy_activation': True,
            'auto_dispatch_after_decision': True,
            'handoff_mode': 'de_formalizes_chief_auto_dispatches_builder',
        }

    if risk_appetite == 'conservative':
        risk_rules = {
            'require_independent_verification': True,
            'require_challenger_or_review_evidence': True,
            'require_rollback_plan': True,
            'allow_parallel_candidate_exploration': False,
            'max_parallel_isolated_candidates': 1,
        }
    elif risk_appetite == 'aggressive':
        risk_rules = {
            'require_independent_verification': (review_depth == 'L3'),
            'require_challenger_or_review_evidence': False,
            'require_rollback_plan': False,
            'allow_parallel_candidate_exploration': True,
            'max_parallel_isolated_candidates': 3,
        }
    else:  # balanced
        risk_rules = {
            'require_independent_verification': True,
            'require_challenger_or_review_evidence': (review_depth == 'L3'),
            'require_rollback_plan': False,
            'allow_parallel_candidate_exploration': True,
            'max_parallel_isolated_candidates': 2,
        }

    if effective_priority == 'performance':
        arch_rules = {
            'required_evidence_kinds': ['benchmark_or_measured_perf'],
            'evidence_gate': 'REQUIRE_BENCHMARK_OR_BUILD_EVIDENCE',
            'candidate_evidence_prefixes': ['receipt:', 'build:', 'experiment:', 'file:'],
        }
    elif effective_priority == 'stability':
        arch_rules = {
            'required_evidence_kinds': ['regression_and_recovery_check'],
            'evidence_gate': 'REQUIRE_REGRESSION_AND_RECOVERY_EVIDENCE',
            'candidate_evidence_prefixes': ['receipt:', 'build:', 'review:', 'objection:', 'file:'],
        }
    elif effective_priority == 'simplicity':
        arch_rules = {
            'required_evidence_kinds': ['complexity_and_boundary_check'],
            'evidence_gate': 'PREFER_MINIMAL_COMPLEXITY',
            'candidate_evidence_prefixes': ['review:', 'file:', 'task:', 'receipt:', 'build:'],
        }
    elif effective_priority == 'evolution':
        arch_rules = {
            'required_evidence_kinds': ['interface_and_extensibility_check'],
            'evidence_gate': 'REQUIRE_INTERFACE_COMPATIBILITY',
            'candidate_evidence_prefixes': ['review:', 'file:', 'decision:', 'receipt:', 'build:'],
        }
    else:  # balanced
        arch_rules = {
            'required_evidence_kinds': ['verified_technical_evidence'],
            'evidence_gate': 'STANDARD_VERIFIED_EVIDENCE',
            'candidate_evidence_prefixes': ['receipt:', 'build:', 'review:', 'objection:', 'file:', 'task:', 'experiment:'],
        }

    return {
        'autonomy': auto_rules,
        'risk': risk_rules,
        'architecture': arch_rules,
    }


def _derive_trusted_dispatch_and_scope(c, pid, *, dispatch_receipt_id, decider_session,
                                       scope_level, scope_ref,
                                       require_completed=False, expected_attempt_no=None):
    """Verify real SQLite dispatch/review/task receipt for Decision Expert and derive trusted scope (v1.6.1/v1.6.3).

    Never trusts model-declared goal/worktree/candidate when authoritative SQLite records exist.
    When `require_completed=True` (delayed proposal activation), strictly requires COMPLETED state
    on the exact dispatch attempt or review request, rejecting PLANNED/DISPATCHED/RUNNING/UNKNOWN/FAILED.
    """
    trusted = {
        'goal_id': None,
        'worktree_id': None,
        'task_id': None,
        'candidate_ref': None,
        'dispatch_kind': None,
        'dispatch_receipt_id': dispatch_receipt_id,
    }

    # 1. Verify dispatch_receipt_id against real SQLite dispatch / review / task tables!
    rev_row = c.execute(
        'SELECT review_id, scope_key, status, claimed_by, candidate_ref, child_sessions_json '
        'FROM review_requests WHERE project_id=? AND review_id=?',
        (pid, dispatch_receipt_id),
    ).fetchone()
    if expected_attempt_no is not None:
        disp_rows = c.execute(
            'SELECT source_id, dispatch_id, attempt_no, task_id, goal_id, parent_session_id, child_session_id, agent, state '
            'FROM dispatch_attempts WHERE project_id=? AND dispatch_id=? AND attempt_no=?',
            (pid, dispatch_receipt_id, int(expected_attempt_no)),
        ).fetchall()
        if len(disp_rows) > 1:
            uniq_ident = {
                (r['child_session_id'], r['parent_session_id'], r['agent'], r['task_id'], r['goal_id'])
                for r in disp_rows
            }
            require(len(uniq_ident) == 1,
                    f"DISPATCH_CONFLICT_UNRESOLVED: conflicting multi-source dispatch_attempts for {dispatch_receipt_id!r}#{expected_attempt_no}")
        disp_row = disp_rows[0] if disp_rows else None
    else:
        disp_row = c.execute(
            'SELECT source_id, dispatch_id, attempt_no, task_id, goal_id, parent_session_id, child_session_id, agent, state '
            'FROM dispatch_attempts WHERE project_id=? AND dispatch_id=? '
            'ORDER BY attempt_no DESC LIMIT 1',
            (pid, dispatch_receipt_id),
        ).fetchone()
    task_receipt_row = c.execute(
        'SELECT task_id, goal_id, worktree_id, owner_agent, owner_session, candidate_ref, state '
        'FROM coord_tasks WHERE project_id=? AND task_id=?',
        (pid, dispatch_receipt_id),
    ).fetchone()

    if rev_row is not None:
        if require_completed:
            require(rev_row['status'] == 'COMPLETED',
                    f"DISPATCH_NOT_COMPLETED: review {dispatch_receipt_id!r} status={rev_row['status']!r} != 'COMPLETED'")
        else:
            require(rev_row['status'] in ('CREATED', 'DUE', 'DISPATCHED', 'COMPLETED'),
                    f"UNVERIFIED_DISPATCH_RECEIPT: review {dispatch_receipt_id!r} has non-active status {rev_row['status']!r}")
        child_sessions = json.loads(rev_row['child_sessions_json'] or '[]')
        if require_completed:
            require(bool(child_sessions) or bool(rev_row['claimed_by']),
                    f"UNVERIFIED_DISPATCH_RECEIPT: completed review {dispatch_receipt_id!r} lacks child session or claimant binding")
        if child_sessions:
            require(decider_session in child_sessions or rev_row['claimed_by'] == decider_session,
                    f"UNVERIFIED_DISPATCH_RECEIPT: session {decider_session!r} is not bound to review {dispatch_receipt_id!r}")
        elif rev_row['claimed_by']:
            require(rev_row['claimed_by'] == decider_session,
                    f"UNVERIFIED_DISPATCH_RECEIPT: review {dispatch_receipt_id!r} claimed by {rev_row['claimed_by']!r}, not {decider_session!r}")
        trusted['dispatch_kind'] = 'review_request'
        if rev_row['candidate_ref']:
            trusted['candidate_ref'] = rev_row['candidate_ref']
        sk = str(rev_row['scope_key'] or '').strip()
        if sk.startswith('goal:'):
            trusted['goal_id'] = sk[5:].strip()
        elif sk.startswith('task:'):
            trusted['task_id'] = sk[5:].strip()
    elif disp_row is not None:
        if require_completed:
            require(disp_row['state'] == 'COMPLETED',
                    f"DISPATCH_NOT_COMPLETED: dispatch {dispatch_receipt_id!r} state={disp_row['state']!r} != 'COMPLETED'")
        else:
            require(disp_row['state'] not in ('DISPATCH_FAILED', 'CANCELLED'),
                    f"UNVERIFIED_DISPATCH_RECEIPT: dispatch {dispatch_receipt_id!r} state={disp_row['state']!r}")
        require(disp_row['child_session_id'] == decider_session,
                f"UNVERIFIED_DISPATCH_RECEIPT: dispatch {dispatch_receipt_id!r} child_session={disp_row['child_session_id']!r} != {decider_session!r}")
        if disp_row['agent']:
            require(disp_row['agent'] == 'decision-expert',
                    f"UNVERIFIED_DISPATCH_RECEIPT: dispatch {dispatch_receipt_id!r} agent={disp_row['agent']!r} != 'decision-expert'")
        trusted['dispatch_kind'] = 'dispatch_attempt'
        if disp_row['goal_id']:
            trusted['goal_id'] = disp_row['goal_id']
        if disp_row['task_id']:
            trusted['task_id'] = disp_row['task_id']
    elif task_receipt_row is not None:
        if require_completed:
            require(task_receipt_row['state'] in ('DONE', 'COMPLETED', 'VERIFIED'),
                    f"DISPATCH_NOT_COMPLETED: coord task {dispatch_receipt_id!r} state={task_receipt_row['state']!r}")
        require(task_receipt_row['owner_session'] == decider_session and task_receipt_row['owner_agent'] == 'decision-expert',
                f"UNVERIFIED_DISPATCH_RECEIPT: task {dispatch_receipt_id!r} is not owned by decision-expert session {decider_session!r}")
        trusted['dispatch_kind'] = 'coord_task'
        trusted['task_id'] = task_receipt_row['task_id']
        trusted['goal_id'] = task_receipt_row['goal_id']
        trusted['worktree_id'] = task_receipt_row['worktree_id']
        trusted['candidate_ref'] = task_receipt_row['candidate_ref']
    else:
        raise ValueError(
            f"UNVERIFIED_DISPATCH_RECEIPT: dispatch_receipt_id={dispatch_receipt_id!r} does not exist "
            f"in review_requests, dispatch_attempts, or coord_tasks for project {pid!r}"
        )

    # 2. If scope_level == 'task' or trusted task_id exists, derive goal_id & worktree_id from coord_tasks!
    lookup_task_id = scope_ref if scope_level == 'task' else trusted.get('task_id')
    if lookup_task_id:
        trow = c.execute(
            'SELECT task_id, goal_id, worktree_id, candidate_ref FROM coord_tasks WHERE project_id=? AND task_id=?',
            (pid, lookup_task_id),
        ).fetchone()
        if scope_level == 'task':
            require(trow is not None,
                    f"SCOPE_OUT_OF_POLICY: task_id={lookup_task_id!r} not found in coord_tasks for scope derivation")
        if trow is not None:
            trusted['task_id'] = trow['task_id']
            if trow['goal_id']:
                if trusted['goal_id'] and trusted['goal_id'] != trow['goal_id']:
                    raise ValueError(
                        f"SCOPE_MISMATCH: dispatch goal={trusted['goal_id']!r} conflicts with task goal={trow['goal_id']!r}"
                    )
                trusted['goal_id'] = trow['goal_id']
            if trow['worktree_id']:
                trusted['worktree_id'] = trow['worktree_id']
            if trow['candidate_ref'] and not trusted['candidate_ref']:
                trusted['candidate_ref'] = trow['candidate_ref']

    return trusted


_SCRIPT_EXTENSIONS = frozenset({
    '.py', '.sh', '.bash', '.csh', '.tcsh', '.zsh', '.js', '.mjs', '.cjs',
    '.ts', '.rs', '.c', '.cc', '.cpp', '.h', '.hpp', '.go', '.java', '.tcl', '.pl',
})
_INDEPENDENT_REVIEWER_ROLES = frozenset({
    'challenger', 'system-architect', 'verifier', 'math-algorithm', 'data-knowledge', 'philosopher',
})


def _is_structured_measured_benchmark_json(resolved: Path, ws_path: Path, *, expected_candidate_ref=None):
    """P1-1: Verify structured JSON benchmark evidence (rejects free-text prose heuristics).

    Requires:
      - `.json` file (never prose `.txt`/`.md` or scripts)
      - non-empty string `command`, `exit_code == 0`, integer `samples >= 1`
      - non-empty dict `metrics` containing at least one numeric (non-bool) measurement
      - valid `commit_sha` (verified in workspace git repo) and/or matching `candidate_ref`
    """
    if resolved.suffix.lower() != '.json':
        return False
    try:
        doc = json.loads(resolved.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    cmd = doc.get('command')
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    if doc.get('exit_code') != 0 or isinstance(doc.get('exit_code'), bool):
        return False
    samples = doc.get('samples')
    if isinstance(samples, bool) or not isinstance(samples, int) or samples < 1:
        return False
    metrics = doc.get('metrics')
    if not isinstance(metrics, dict) or not metrics:
        return False
    has_numeric = any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in metrics.values())
    if not has_numeric:
        return False
    csha = doc.get('commit_sha')
    cref = doc.get('candidate_ref')
    if not (isinstance(csha, str) and csha.strip()) and not (isinstance(cref, str) and cref.strip()):
        return False
    if isinstance(csha, str) and csha.strip():
        if not _HEX_SHA_RE.match(csha.strip()):
            return False
        chk = subprocess.run(
            ['git', '-C', str(ws_path), 'cat-file', '-e', f'{csha.strip()}^{{commit}}'],
            capture_output=True, text=True, timeout=5,
        )
        if chk.returncode != 0:
            return False
    if expected_candidate_ref:
        cands = {str(x).strip() for x in (csha, cref) if isinstance(x, str) and x.strip()}
        if cands and expected_candidate_ref not in cands:
            raise ValueError(
                f'EVIDENCE_CANDIDATE_MISMATCH: benchmark file {resolved.name!r} candidate={sorted(cands)} != {expected_candidate_ref!r}'
            )
    return True


def _verify_evidence_refs_exist(c, pid, evidence_refs, *, workspace_root,
                                decider_session=None, goal_id=None,
                                candidate_ref=None, arch_priority=None,
                                risk_appetite=None):
    """Verify every evidence_ref resolves to substantive real SQLite records or measured workspace artifacts (v1.6.1/v1.6.3 P0-D)."""
    ws_path = Path(workspace_root).resolve() if workspace_root else None
    verified_kinds = []
    for raw in evidence_refs:
        ref = str(raw or '').strip()
        if ref.startswith(('receipt:', 'build:')):
            rid = ref.split(':', 1)[1].strip()
            row = c.execute(
                'SELECT receipt_id, receipt_schema_version, execution_status, candidate_status, '
                'evidence_status, acceptance_eligible, commit_sha, candidate_fingerprint '
                'FROM build_receipt_refs WHERE project_id=? AND receipt_id=?',
                (pid, rid),
            ).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} not found in project {pid!r}")
            require(row['evidence_status'] in (None, 'VERIFIED'),
                    f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} evidence_status={row['evidence_status']!r}")
            if row['receipt_schema_version'] is not None and int(row['receipt_schema_version']) >= 2:
                require(row['execution_status'] == 'PASS',
                        f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} execution_status={row['execution_status']!r} != 'PASS'")
                require(row['candidate_status'] == 'MATCH',
                        f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} candidate_status={row['candidate_status']!r} != 'MATCH'")
                require(int(row['acceptance_eligible'] or 0) == 1,
                        f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} acceptance_eligible != 1")
            elif row['execution_status'] is not None:
                require(row['execution_status'] == 'PASS',
                        f"UNVERIFIED_EVIDENCE_REF: build receipt {rid!r} execution_status={row['execution_status']!r}")
            if candidate_ref and row['candidate_fingerprint'] and row['candidate_fingerprint'] != candidate_ref:
                if not (row['commit_sha'] and row['commit_sha'] == candidate_ref):
                    raise ValueError(
                        f"EVIDENCE_CANDIDATE_MISMATCH: build receipt {rid!r} candidate={row['candidate_fingerprint']!r} != {candidate_ref!r}"
                    )
            verified_kinds.append('receipt')
        elif ref.startswith('review:'):
            rid = ref.split(':', 1)[1].strip()
            row = c.execute(
                'SELECT review_id, scope_key, status, claimed_by, candidate_ref, child_sessions_json, participants_json '
                'FROM review_requests WHERE project_id=? AND review_id=?',
                (pid, rid),
            ).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: review {rid!r} not found in project {pid!r}")
            if candidate_ref and row['candidate_ref'] and row['candidate_ref'] != candidate_ref:
                raise ValueError(
                    f"EVIDENCE_CANDIDATE_MISMATCH: review {rid!r} candidate={row['candidate_ref']!r} != {candidate_ref!r}"
                )
            if goal_id and row['scope_key'] and str(row['scope_key']).startswith('goal:'):
                rv_goal = str(row['scope_key'])[5:].strip()
                if rv_goal and rv_goal != goal_id:
                    raise ValueError(
                        f"EVIDENCE_SCOPE_MISMATCH: review {rid!r} goal={rv_goal!r} != {goal_id!r}"
                    )
            # Substantive check for conservative risk_appetite (EVID-01/EVID-02/P1-1):
            # Must be COMPLETED and include at least one registered VERIFIED independent specialist session
            # distinct from decider_session and any task author_session in this goal!
            participants = json.loads(row['participants_json'] or '[]')
            children = json.loads(row['child_sessions_json'] or '[]')
            all_reviewers = {str(x).strip() for x in (participants + children + ([row['claimed_by']] if row['claimed_by'] else [])) if str(x).strip()}
            author_sessions = set()
            if goal_id:
                for arow in c.execute(
                    'SELECT DISTINCT COALESCE(author_session, owner_session) AS asess FROM coord_tasks '
                    'WHERE project_id=? AND goal_id=? AND COALESCE(author_session, owner_session) IS NOT NULL',
                    (pid, goal_id),
                ).fetchall():
                    if arow['asess']:
                        author_sessions.add(str(arow['asess']).strip())
            has_verified_independent = False
            for rev_sid in all_reviewers:
                if decider_session and rev_sid == decider_session:
                    continue
                if rev_sid in author_sessions:
                    continue
                rag = c.execute(
                    'SELECT role, role_status FROM agents WHERE project_id=? AND agent_instance_id=?',
                    (pid, rev_sid),
                ).fetchone()
                if rag is not None and rag['role_status'] == 'VERIFIED' and rag['role'] in _INDEPENDENT_REVIEWER_ROLES:
                    has_verified_independent = True
                    break
            if row['status'] == 'COMPLETED' and has_verified_independent:
                verified_kinds.append('review_completed_independent')
            else:
                verified_kinds.append('review')
        elif ref.startswith('objection:'):
            oid = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT objection_id, status, severity FROM objections WHERE project_id=? AND objection_id=?', (pid, oid)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: objection {oid!r} not found in project {pid!r}")
            verified_kinds.append('objection')
        elif ref.startswith(('message:', 'mail:')):
            mid = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT message_id FROM mailbox_messages WHERE project_id=? AND message_id=?', (pid, mid)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: mailbox message {mid!r} not found in project {pid!r}")
            verified_kinds.append('message')
        elif ref.startswith('task:'):
            tid = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT task_id FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, tid)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: coord task {tid!r} not found in project {pid!r}")
            verified_kinds.append('task')
        elif ref.startswith('dispatch:'):
            did = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT dispatch_id FROM dispatch_attempts WHERE project_id=? AND dispatch_id=?', (pid, did)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: dispatch {did!r} not found in project {pid!r}")
            verified_kinds.append('dispatch')
        elif ref.startswith('decision:'):
            did = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT decision_id FROM decision_refs WHERE project_id=? AND decision_id=?', (pid, did)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: decision {did!r} not found in project {pid!r}")
            verified_kinds.append('decision')
        elif ref.startswith('experiment:'):
            eid = ref.split(':', 1)[1].strip()
            row = c.execute('SELECT experiment_id, goal_id, status FROM experiments WHERE project_id=? AND experiment_id=?', (pid, eid)).fetchone()
            require(row is not None, f"UNVERIFIED_EVIDENCE_REF: experiment {eid!r} not found in project {pid!r}")
            if goal_id and row['goal_id'] and row['goal_id'] != goal_id:
                raise ValueError(f"EVIDENCE_SCOPE_MISMATCH: experiment {eid!r} goal={row['goal_id']!r} != {goal_id!r}")
            cands = c.execute(
                'SELECT candidate_id, status, metrics_json FROM experiment_candidates WHERE project_id=? AND experiment_id=?',
                (pid, eid),
            ).fetchall()
            has_measured = False
            for cd in cands:
                try:
                    mobj = json.loads(cd['metrics_json'] or '{}')
                except ValueError:
                    mobj = {}
                if cd['status'] in ('COMPLETED', 'VERIFIED', 'APPROVED', 'PASS') and isinstance(mobj, dict) and len(mobj) > 0:
                    has_measured = True
                    break
            if has_measured:
                verified_kinds.append('experiment')
            else:
                verified_kinds.append('experiment_unmeasured')
        elif ref.startswith('file:'):
            rel = ref.split(':', 1)[1].strip()
            require(ws_path is not None and bool(rel) and not Path(rel).is_absolute() and '..' not in Path(rel).parts,
                    f"UNVERIFIED_EVIDENCE_REF: invalid relative file evidence {ref!r}")
            raw_target = ws_path / rel
            require(not raw_target.is_symlink(), f"UNVERIFIED_EVIDENCE_REF: symlink file evidence refused: {rel!r}")
            resolved = raw_target.resolve()
            require(resolved.is_relative_to(ws_path) and resolved.is_file(),
                    f"UNVERIFIED_EVIDENCE_REF: file evidence {rel!r} does not exist inside workspace")
            st = resolved.stat()
            require(st.st_size > 0, f"UNVERIFIED_EVIDENCE_REF: file evidence {rel!r} is empty (0 bytes)")
            ext = resolved.suffix.lower()
            if ext not in _SCRIPT_EXTENSIONS and _is_structured_measured_benchmark_json(
                resolved, ws_path, expected_candidate_ref=candidate_ref
            ):
                verified_kinds.append('file_measured')
            else:
                verified_kinds.append('file')
        elif ref.startswith('commit:'):
            sha = ref.split(':', 1)[1].strip()
            require(ws_path is not None and bool(_HEX_SHA_RE.match(sha)),
                    f"UNVERIFIED_EVIDENCE_REF: invalid commit ref {ref!r}")
            chk = subprocess.run(
                ['git', '-C', str(ws_path), 'cat-file', '-e', f'{sha}^{{commit}}'],
                capture_output=True, text=True, timeout=5,
            )
            require(chk.returncode == 0, f"UNVERIFIED_EVIDENCE_REF: commit {sha!r} not found in workspace git repo")
            verified_kinds.append('commit')
        else:
            raise ValueError(f"UNVERIFIED_EVIDENCE_REF: unsupported evidence reference {ref!r}")
    return verified_kinds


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
    """Deterministic 3-axis policy & authority router (v1.6.1 Batch A + F).

    Never trusts model self-reported confidence or risk score; checks:
      1) Hard reserved actions -> always RESERVED_HUMAN_REQUIRED
      2) Active non-expired policy presence
      3) Exact scope derivation & intersection (rejects project escalation under goal-restricted policy,
         derives task goal/worktree from SQLite coord_tasks, requires worktree_id when restricted)
      4) Caller verified role & live non-EXITED status from SQLite (if caller_session given)
      5) Effective architecture priority + concrete 3-axis `behavioral_requirements`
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

    # Derive trusted task goal/worktree from SQLite when scope_level == 'task'
    derived_goal = scope_ref if scope_level == 'goal' else None
    eff_worktree = worktree_id
    if scope_level == 'task' and scope_ref:
        con_t = connect(home, readonly=True)
        try:
            trow = con_t.execute(
                'SELECT goal_id, worktree_id FROM coord_tasks WHERE project_id=? AND task_id=?',
                (pid, str(scope_ref)),
            ).fetchone()
        finally:
            con_t.close()
        if trow is not None:
            derived_goal = trow['goal_id']
            if eff_worktree is None:
                eff_worktree = trow['worktree_id']

    allowed_scope = auth.get('allowed_scope') or {}
    goal_allow = allowed_scope.get('goal_ids')
    wt_allow = allowed_scope.get('worktree_ids')
    if goal_allow is not None:
        if scope_level == 'project':
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_OUT_OF_POLICY_PROJECT_ESCALATION',
                operation=op_s, scope_ref=scope_ref, policy_id=pol['policy_id'],
            )
        if not derived_goal or derived_goal not in set(goal_allow):
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_OUT_OF_POLICY_GOAL',
                operation=op_s, scope_ref=scope_ref, derived_goal=derived_goal, policy_id=pol['policy_id'],
            )
    if wt_allow is not None:
        if not eff_worktree:
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_WORKTREE_REQUIRED',
                operation=op_s, policy_id=pol['policy_id'],
            )
        if eff_worktree not in set(wt_allow):
            return dict(
                allowed=False, decision_authority='HUMAN_REQUIRED',
                reason_code='SCOPE_OUT_OF_POLICY_WORKTREE',
                operation=op_s, worktree_id=eff_worktree, policy_id=pol['policy_id'],
            )

    caller_role = None
    if caller_session:
        con = connect(home, readonly=True)
        try:
            ag = con.execute(
                'SELECT role, role_status, status, heartbeat_at, last_seen FROM agents WHERE project_id=? AND agent_instance_id=?',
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
        norm = normalize_agent_status(ag['status'], heartbeat_at=ag['heartbeat_at'], last_seen=ag['last_seen'])
        if norm['display_status'] == 'EXITED':
            return dict(
                allowed=False, decision_authority='BLOCKED',
                reason_code='CALLER_SESSION_EXITED',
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
        if sp.get('scope') in (scope_ref, f'{scope_level}:{scope_ref}', f'goal:{derived_goal}' if derived_goal else None):
            eff_priority = sp['priority']
            break

    behavioral = compute_behavioral_requirements(
        pol['autonomy'], pol['risk_appetite'], eff_priority, review_depth=review_depth,
    )

    if pol['autonomy'] == 'consultative':
        return dict(
            allowed=False, decision_authority='HUMAN_REQUIRED',
            reason_code='CONSULTATIVE_AUTONOMY_REQUIRES_CONFIRMATION',
            autonomy=pol['autonomy'], risk_appetite=pol['risk_appetite'],
            effective_priority=eff_priority,
            behavioral_requirements=behavioral,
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
        behavioral_requirements=behavioral,
        caller_role=caller_role,
        derived_goal=derived_goal,
        worktree_id=eff_worktree,
        policy_id=pol['policy_id'],
        policy_revision=pol['policy_revision'],
        policy_digest=pol['policy_digest'],
    )


def activate_policy_decision(home, project_id, decision_file, *, policy_id=None,
                             authorization=None, workspace=None, expected_revision=None,
                             caller_session=None, notify_chiefs=(), now_iso=None,
                             delayed_proposal=False, proposal_record=None, _fault_hook=None):
    """Verify & activate a Decision Expert formal decision under an active operator-authorized policy (v1.6.1/v1.6.3).

    Separates:
      - Online direct submission (`delayed_proposal=False`): requires live non-EXITED VERIFIED DE + exact role_revision/epoch.
      - Delayed activation of runtime-captured immutable Proposal (`delayed_proposal=True`): permits normal EXITED DE
        after verified COMPLETED dispatch receipt while strictly validating immutable capture-time role_revision/epoch,
        non-failed/non-blocked DE state, current active policy, scope/candidate consistency, and substantive evidence.
    """
    from goal_loop_v2.review_records import (
        _MAX_ITEM,
        _protected_json_and_digest,
        _protected_path,
        verify_policy_authorized_decision_record,
    )

    pid = stable_id(project_id, 'project_id')
    pol_res = active_decision_policy(home, pid, policy_id=policy_id, now_iso=now_iso)
    require(pol_res['status'] == 'ACTIVE' and pol_res['policy'] is not None,
            f"POLICY_UNAVAILABLE: cannot activate delegated decision ({pol_res['status']})")
    pol = pol_res['policy']
    require(pol['autonomy'] in ('delegated', 'autonomous'),
            f"AUTONOMY_INSUFFICIENT: policy autonomy={pol['autonomy']!r} does not permit autonomous decision activation")

    # Pre-read workspace root and safely load protected decision JSON (never reads inside candidate workspace!).
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
    finally:
        con_ro.close()

    safe_target = _protected_path(decision_file, Path(eff_ws).resolve())
    raw_doc, _ = _protected_json_and_digest(safe_target, _MAX_ITEM)
    raw_dispatch = str(raw_doc.get('dispatch_receipt_id') or '').strip()
    raw_decider = str(raw_doc.get('decider_session') or '').strip()
    raw_scope_level = raw_doc.get('scope_level')
    raw_scope_ref = str(raw_doc.get('scope_ref') or '').strip()

    # Reject obvious forged proof_kind / unauthorized role / missing fields BEFORE SQLite lookup if needed
    require(raw_doc.get('proof_kind', 'POLICY_AUTHORIZED') == 'POLICY_AUTHORIZED',
            'FORGED_PROVENANCE_REJECTED: delegated decision cannot claim proof_kind other than POLICY_AUTHORIZED')
    require(raw_doc.get('decider_role') == 'decision-expert',
            f"UNAUTHORIZED_DECIDER_ROLE: delegated formal decision requires decision-expert, got {raw_doc.get('decider_role')!r}")
    if caller_session is not None and not delayed_proposal:
        require(stable_id(caller_session, 'caller_session') == raw_decider,
                f"CALLER_DECIDER_MISMATCH: caller_session={caller_session!r} != decider_session={raw_decider!r}")

    prop_id = proposal_record.get('proposal_id') if isinstance(proposal_record, dict) else None
    expected_attempt = int(proposal_record['attempt_no']) if (delayed_proposal and isinstance(proposal_record, dict) and proposal_record.get('attempt_no')) else None

    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            # 1. Re-verify policy is still ACTIVE inside the write transaction!
            cur_pol = c.execute(
                "SELECT status, valid_until, policy_digest FROM decision_policies "
                "WHERE project_id=? AND policy_id=? AND policy_revision=?",
                (pid, pol['policy_id'], int(pol['policy_revision'])),
            ).fetchone()
            require(cur_pol is not None and cur_pol['status'] == 'ACTIVE' and not _is_expired(cur_pol['valid_until'], now_iso=now_iso),
                    'POLICY_REVOKED_OR_EXPIRED: active policy changed concurrently')
            if delayed_proposal and isinstance(proposal_record, dict) and proposal_record.get('policy_digest'):
                require(cur_pol['policy_digest'] == proposal_record['policy_digest']
                        and pol['policy_id'] == proposal_record.get('policy_id')
                        and int(pol['policy_revision']) == int(proposal_record.get('policy_revision') or 0),
                        'POLICY_CHANGED_SINCE_PROPOSAL: active policy changed/rotated since proposal capture; re-deliberation required')

            # 2. Verify trusted dispatch/review/task receipt & derive authoritative scope from SQLite!
            trusted_scope = _derive_trusted_dispatch_and_scope(
                c, pid,
                dispatch_receipt_id=raw_dispatch,
                decider_session=raw_decider,
                scope_level=raw_scope_level,
                scope_ref=raw_scope_ref,
                require_completed=bool(delayed_proposal),
                expected_attempt_no=expected_attempt,
            )

            # 3. Run full protected-file & scope verification using SQLite-derived trusted_scope!
            verified = verify_policy_authorized_decision_record(
                decision_file,
                expected_project=pid,
                policy_record=pol,
                authorization=authorization,
                workspace=eff_ws,
                now_iso=now_iso,
                trusted_scope=trusted_scope,
            )
            did = stable_id(verified['decision_id'], 'decision_id')
            rev = int(verified['revision'])
            csha = verified['content_sha256']
            eff_scope_level = verified['scope_level']
            eff_scope_ref = verified['scope_ref']
            now = now_iso or utc_now()
            mid = f"pdec-{did}-r{rev}-{csha[:8]}"
            outbox_id = f"out-{did}-r{rev}-{csha[:8]}"

            # 4. Verify decider_session in SQLite (online direct vs delayed completed-DE provenance)!
            dec_ag = c.execute(
                'SELECT role, role_status, role_revision, activation_epoch, status, heartbeat_at, last_seen, worktree_id '
                'FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, verified['decider_session']),
            ).fetchone()
            require(dec_ag is not None and dec_ag['role'] == 'decision-expert' and dec_ag['role_status'] == 'VERIFIED',
                    f"UNVERIFIED_DECIDER_IDENTITY: session {verified['decider_session']!r} is not a VERIFIED decision-expert in SQLite")
            dec_norm = normalize_agent_status(dec_ag['status'], heartbeat_at=dec_ag['heartbeat_at'], last_seen=dec_ag['last_seen'])
            if delayed_proposal:
                # Delayed activation permits normal EXITED DE after COMPLETED dispatch,
                # but STILL rejects failed/blocked/timed-out/conflict sessions!
                require(str(dec_ag['status'] or '').upper() not in ('BLOCKED', 'FAILED', 'TIMEOUT', 'CONFLICT', 'KILLED'),
                        f"DE_ABNORMAL_TERMINATION: decider session {verified['decider_session']!r} ended in status={dec_ag['status']!r}")
            else:
                require(dec_norm['display_status'] != 'EXITED',
                        f"EXITED_DECIDER_SESSION: session {verified['decider_session']!r} has already EXITED")
            require(int(dec_ag['role_revision'] or 0) == int(verified['decider_role_revision']),
                    f"DECIDER_ROLE_REVISION_MISMATCH: decision claims role_revision={verified['decider_role_revision']}, "
                    f"SQLite active role_revision={int(dec_ag['role_revision'] or 0)}")
            if verified.get('decider_activation_epoch') is not None:
                require(int(dec_ag['activation_epoch'] or 1) == int(verified['decider_activation_epoch']),
                        f"DECIDER_ACTIVATION_EPOCH_MISMATCH: decision claims epoch={verified['decider_activation_epoch']}, "
                        f"SQLite active epoch={int(dec_ag['activation_epoch'] or 1)}")

            # 5. Block activation first if there are unresolved BLOCKING objections matching this scope (EVID-03)!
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

            # 6. Verify every evidence_ref resolves to substantive real SQLite records or measured workspace artifacts!
            ev_kinds = _verify_evidence_refs_exist(
                c, pid, verified['evidence_refs'],
                workspace_root=eff_ws,
                decider_session=verified['decider_session'],
                goal_id=verified.get('goal_id'),
                candidate_ref=verified.get('candidate_ref'),
                arch_priority=pol['arch_priority'],
                risk_appetite=pol['risk_appetite'],
            )

            # 7. Apply 3-axis behavioral requirements (Batch F + v1.6.3 P0-D)!
            eff_priority = pol['arch_priority']
            for sp in pol['scope_preferences']:
                if sp.get('scope') in (eff_scope_ref, f'{eff_scope_level}:{eff_scope_ref}',
                                       f"goal:{verified['goal_id']}" if verified.get('goal_id') else None):
                    eff_priority = sp['priority']
                    break
            behavioral = compute_behavioral_requirements(pol['autonomy'], pol['risk_appetite'], eff_priority)
            if behavioral['risk']['require_challenger_or_review_evidence']:
                require(any(k in ('review_completed_independent', 'receipt', 'objection') for k in ev_kinds),
                        'POLICY_BEHAVIORAL_EVIDENCE_MISSING: conservative risk_appetite requires completed independent review, verified build receipt, or objection evidence (CREATED/DUE or self-only review insufficient)')
            if eff_priority == 'performance' and verified['operation'] in ('selection_between_verified_candidates', 'in_scope_technical_design'):
                require(any(k in ('receipt', 'experiment', 'file_measured') for k in ev_kinds),
                        'POLICY_BEHAVIORAL_EVIDENCE_MISSING: performance priority decision requires verified build receipt, completed experiment, or measured benchmark result evidence (bare script/empty file insufficient)')

            # 8. Idempotent replay or conflict check on (pid, did, rev)
            ex = c.execute(
                'SELECT * FROM decision_refs WHERE project_id=? AND decision_id=? AND revision=?',
                (pid, did, rev),
            ).fetchone()
            if ex is not None:
                if ex['content_sha256'] == csha and ex['proof_kind'] == 'POLICY_AUTHORIZED':
                    if prop_id:
                        c.execute(
                            "UPDATE decision_proposals SET status='ACTIVATED', activated_decision_rev=?, "
                            "activated_approval_ref=?, updated_at=? WHERE project_id=? AND proposal_id=?",
                            (rev, ex['approval_ref'], now, pid, prop_id),
                        )
                    return dict(
                        status='IDEMPOTENT_REPLAY', project_id=pid, decision_id=did, revision=rev,
                        proof_kind='POLICY_AUTHORIZED', content_sha256=ex['content_sha256'],
                        authority_path=ex['authority_path'], approval_ref=ex['approval_ref'],
                        proposal_id=prop_id or ex['proposal_id'], targets=[], outbox_id=None,
                    )
                return dict(status='DECISION_CONFLICT', project_id=pid, decision_id=did, revision=rev,
                            existing_sha256=ex['content_sha256'], incoming_sha256=csha,
                            existing_authority_path=ex['authority_path'], targets=[], outbox_id=None)

            # 9. CAS check on current max revision & protect VERIFIED_HUMAN from unauthorized machine override (DE-03/DE-05)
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

            if _fault_hook:
                _fault_hook('before_db_commit')

            c.execute(
                "UPDATE decision_refs SET status='SUPERSEDED' "
                "WHERE project_id=? AND decision_id=? AND scope_level=? AND scope_ref=? AND revision < ? AND status='APPROVED'",
                (pid, did, eff_scope_level, eff_scope_ref, rev),
            )
            c.execute(
                'INSERT INTO decision_refs(project_id, decision_id, scope_level, scope_ref, revision, '
                'status, trust_status, proof_kind, policy_id, policy_revision, policy_digest, '
                'decider_session, decider_role, decider_role_revision, proposal_id, approval_ref, approver, principal, '
                'decision_summary, evidence_refs_json, supersedes, content_sha256, authority_path, observed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pid, did, eff_scope_level, eff_scope_ref, rev, 'APPROVED',
                 'POLICY_AUTHORIZED', 'POLICY_AUTHORIZED',
                 verified['policy_id'], verified['policy_revision'], verified['policy_digest'],
                 verified['decider_session'], verified['decider_role'], verified['decider_role_revision'],
                 prop_id, verified['approval_ref'], verified['approver'], verified['principal'],
                 verified['decision_summary'], json.dumps(verified['evidence_refs'], ensure_ascii=False),
                 verified['supersedes'], csha, verified['authority_path'], now),
            )
            if prop_id:
                c.execute(
                    "UPDATE decision_proposals SET status='ACTIVATED', activated_decision_rev=?, "
                    "activated_approval_ref=?, updated_at=? WHERE project_id=? AND proposal_id=?",
                    (rev, verified['approval_ref'], now, pid, prop_id),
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
                goal_id=verified['goal_id'],
                worktree_id=verified['worktree_id'],
                proof_kind='POLICY_AUTHORIZED',
                trust_status='POLICY_AUTHORIZED',
                policy_id=verified['policy_id'],
                policy_revision=verified['policy_revision'],
                policy_digest=verified['policy_digest'],
                decider_session=verified['decider_session'],
                decider_role_revision=verified['decider_role_revision'],
                proposal_id=prop_id,
                dispatch_receipt_id=verified['dispatch_receipt_id'],
                dispatch_kind=trusted_scope['dispatch_kind'],
                verified_evidence_kinds=ev_kinds,
                behavioral_requirements=behavioral,
                effective_priority=eff_priority,
                decision_summary=verified['decision_summary'],
                approval_ref=verified['approval_ref'],
                authority_path=verified['authority_path'],
                content_sha256=csha,
                targets=targets,
                outbox_id=outbox_id if targets else None,
            )
        res = write_tx(con, op)
    finally:
        con.close()

    if _fault_hook:
        _fault_hook('after_db_commit')

    if res.get('targets') and res['status'] == 'ACTIVATED':
        flushed = flush_decision_outbox(home, pid, outbox_id=res['outbox_id'])
        if flushed['delivered']:
            res['notification'] = flushed['delivered'][0]['message']
    res['schema_version'] = SCHEMA_VERSION
    return res


def _install_content_addressed_decision_file(rec_dir: Path, did: str, rev: int, payload: dict):
    """Write canonical policy decision JSON to an immutable content-addressed path (v1.6.3 P0-C §6.1).

    NEVER overwrites or deletes an existing approved decision file for (did, rev).
    Returns (target_path, content_sha256, created_new_bool).
    """
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    raw_bytes = raw.encode('utf-8')
    content_sha = sha256_bytes(raw_bytes)
    target = rec_dir / f'policy-decision-{did}-r{rev}-{content_sha[:12]}.json'
    require(not target.is_symlink(), f'symlink refused for decision target: {target}')
    if target.exists():
        existing_sha = sha256_bytes(target.read_bytes())
        require(existing_sha == content_sha,
                f'IMMUTABLE_DECISION_FILE_MISMATCH: existing {target.name} sha mismatch')
        return target, content_sha, False

    tmp_path = rec_dir / f'.policy-decision-{did}-r{rev}-{content_sha[:12]}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp'
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, raw_bytes)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, target)
    return target, content_sha, True


def _cleanup_unreferenced_decision_file(home, pid: str, target: Path, *, created_new: bool):
    """Only remove a newly created temp/rejected file if NO APPROVED decision_refs row references it!"""
    if not created_new or not target.exists():
        return
    try:
        con = connect(home, readonly=True)
        try:
            ref_row = con.execute(
                "SELECT 1 FROM decision_refs WHERE project_id=? AND authority_path=? AND status='APPROVED'",
                (pid, str(target)),
            ).fetchone()
            if ref_row is not None:
                return
        finally:
            con.close()
    except Exception:
        # Fail safe: never delete a file if we cannot confirm it is unreferenced!
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def submit_policy_decision(home, project_id, *, decider_session, decision_id, revision,
                           scope_level, scope_ref, operation, selected,
                           dispatch_receipt_id, evidence_refs,
                           worktree_id=None, candidate_ref=None, supersedes=None,
                           expected_revision=None, policy_id=None,
                           authorization=None, workspace=None, notify_chiefs=(), now_iso=None,
                           _fault_hook=None):
    """Controlled shell-free submission channel for online VERIFIED Decision Expert (v1.6.1/v1.6.3).

    Uses content-addressed immutable filenames so concurrent/conflicting attempts NEVER overwrite
    or unlink an already-approved decision record (§6.1).
    """
    from goal_loop_v2.review_records import AUTHORIZATION_ENV, _protected_path, _scope_config

    pid = stable_id(project_id, 'project_id')
    dsess = stable_id(decider_session, 'decider_session')
    did = stable_id(decision_id, 'decision_id')
    rev = int(revision)
    require(rev >= 1, 'revision must be >= 1')

    pol_res = active_decision_policy(home, pid, policy_id=policy_id, now_iso=now_iso)
    require(pol_res['status'] == 'ACTIVE' and pol_res['policy'] is not None,
            f"POLICY_UNAVAILABLE: cannot submit delegated decision ({pol_res['status']})")
    pol = pol_res['policy']

    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']
        ag = con_ro.execute(
            'SELECT role, role_status, role_revision, activation_epoch FROM agents WHERE project_id=? AND agent_instance_id=?',
            (pid, dsess),
        ).fetchone()
        require(ag is not None and ag['role'] == 'decision-expert' and ag['role_status'] == 'VERIFIED',
                f'UNVERIFIED_DECIDER_IDENTITY: caller {dsess!r} is not a VERIFIED decision-expert')
        live_role_rev = int(ag['role_revision'] or 0)
        live_act_epoch = int(ag['activation_epoch'] or 1)
    finally:
        con_ro.close()

    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    require(bool(auth_path), 'UNVERIFIED_POLICY_DECISION: operator authorization path required (TT_REVIEW_AUTHORIZATION)')
    ws_path, _, config = _scope_config(eff_ws, auth_path)
    rec_dir_raw = config.get('records_dir') or config.get('approval_dir')
    require(bool(rec_dir_raw), 'UNVERIFIED_POLICY_DECISION: authorization missing records_dir')
    rec_dir = _protected_path(rec_dir_raw, ws_path)

    payload = {
        'proof_kind': 'POLICY_AUTHORIZED',
        'project_id': pid,
        'decision_id': did,
        'revision': rev,
        'scope_level': scope_level,
        'scope_ref': str(scope_ref).strip(),
        'operation': str(operation).strip(),
        'selected': str(selected).strip(),
        'decider_session': dsess,
        'decider_role': 'decision-expert',
        'decider_role_revision': live_role_rev,
        'decider_activation_epoch': live_act_epoch,
        'dispatch_receipt_id': str(dispatch_receipt_id).strip(),
        'policy_id': pol['policy_id'],
        'policy_revision': int(pol['policy_revision']),
        'policy_digest': pol['policy_digest'],
        'evidence_refs': list(evidence_refs or []),
    }
    if scope_level == 'goal':
        payload['goal_id'] = str(scope_ref).strip()
    if worktree_id is not None:
        payload['worktree_id'] = str(worktree_id).strip()
    if candidate_ref is not None:
        payload['candidate_ref'] = str(candidate_ref).strip()
    if supersedes is not None:
        payload['supersedes'] = str(supersedes).strip()

    target, _, created_new = _install_content_addressed_decision_file(rec_dir, did, rev, payload)
    if _fault_hook:
        _fault_hook('after_file_write')

    try:
        res = activate_policy_decision(
            home, pid, str(target),
            policy_id=pol['policy_id'],
            authorization=auth_path,
            workspace=eff_ws,
            expected_revision=expected_revision,
            caller_session=dsess,
            notify_chiefs=notify_chiefs,
            now_iso=now_iso,
            _fault_hook=_fault_hook,
        )
        if res.get('status') not in ('ACTIVATED', 'IDEMPOTENT_REPLAY'):
            _cleanup_unreferenced_decision_file(home, pid, target, created_new=created_new)
        return res
    except BaseException:
        _cleanup_unreferenced_decision_file(home, pid, target, created_new=created_new)
        raise


def activate_captured_proposal(
    home,
    project_id,
    proposal_id,
    *,
    expected_revision=None,
    idempotency_key=None,
    submitter_session=None,
    operator_override=False,
    policy_id=None,
    authorization=None,
    workspace=None,
    notify_chiefs=(),
    now_iso=None,
    _fault_hook=None,
):
    """Controlled activation of an immutable runtime-captured Decision Proposal (v1.6.3 P0-C).

    Callers pass ONLY `proposal_id` (plus optional CAS `expected_revision` / `submitter_session`).
    ALL decision content (`selected`, `operation`, `evidence_refs`, `decision_summary`),
    `decider_session`, capture-time `decider_role_revision` & `decider_activation_epoch`,
    scope, and `dispatch_id` are loaded strictly from the immutable SQLite `decision_proposals` row.
    """
    from goal_loop_v2.review_records import AUTHORIZATION_ENV, _protected_path, _scope_config
    from .proposals import _canonical_bytes, get_decision_proposal

    pid = stable_id(project_id, 'project_id')
    prid = stable_id(proposal_id, 'proposal_id')

    got = get_decision_proposal(home, pid, prid)
    require(got.get('status') == 'OK' and got.get('proposal') is not None,
            f'PROPOSAL_NOT_FOUND: proposal {prid!r} does not exist in project {pid!r}')
    prop = got['proposal']

    # Verify stored proposal_json matches immutable payload_digest
    stored_obj = prop.get('proposal') or {}
    recomputed_digest = sha256_bytes(_canonical_bytes(stored_obj))
    require(recomputed_digest == prop['payload_digest'],
            f'PROPOSAL_CONTENT_MISMATCH: stored proposal {prid!r} digest mismatch')
    require(prop['completion_status'] == 'COMPLETED',
            f"DE_NOT_COMPLETED: proposal {prid!r} completion_status={prop['completion_status']!r}")
    require(prop['decider_role'] == 'decision-expert',
            f"UNAUTHORIZED_DECIDER_ROLE: proposal {prid!r} decider_role={prop['decider_role']!r}")
    require(prop['decider_session'] != prop['parent_session_id'],
            'PROPOSAL_SELF_DECIDER_FORBIDDEN: decider_session cannot equal parent_session_id')

    # P0-1: Mandatory submitter_session binding unless explicit operator_override is supplied!
    if not operator_override:
        require(submitter_session is not None and str(submitter_session).strip(),
                'SUBMITTER_SESSION_REQUIRED: controlled proposal activation requires verified Chief submitter_session matching parent_session_id')

    # Verify submitter_session against SQLite agents (must be registered VERIFIED non-monitor chief matching parent_session_id!)
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        prow = con_ro.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
        require(prow is not None, f'unknown project_id: {pid}')
        eff_ws = str(Path(workspace).resolve()) if workspace else prow['canonical_root']

        if submitter_session is not None:
            sub_sid = stable_id(submitter_session, 'submitter_session')
            require(sub_sid == prop['parent_session_id'],
                    f"SUBMITTER_SESSION_MISMATCH: submitter {sub_sid!r} != proposal parent_session_id {prop['parent_session_id']!r}")
            sub_ag = con_ro.execute(
                'SELECT role, role_status, COALESCE(read_only, 0) AS ro FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, sub_sid),
            ).fetchone()
            require(
                sub_ag is not None and sub_ag['role'] == 'chief' and sub_ag['role_status'] == 'VERIFIED' and int(sub_ag['ro']) == 0,
                f'UNAUTHORIZED_SUBMITTER: submitter {sub_sid!r} must be a registered VERIFIED non-monitor chief',
            )

        # Resolve dispatch receipt: prefer captured dispatch_id; fallback ONLY to completed review ref bound to decider_session
        dispatch_receipt_id = prop.get('dispatch_id')
        if not dispatch_receipt_id:
            for evr in (prop.get('evidence_refs') or []):
                if isinstance(evr, str) and evr.startswith('review:'):
                    rv_id = evr.split(':', 1)[1].strip()
                    rv_row = con_ro.execute(
                        "SELECT review_id FROM review_requests WHERE project_id=? AND review_id=? AND status='COMPLETED'",
                        (pid, rv_id),
                    ).fetchone()
                    if rv_row is not None:
                        dispatch_receipt_id = rv_id
                        break
        require(bool(dispatch_receipt_id),
                f"DISPATCH_RECEIPT_REQUIRED: proposal {prid!r} has no synced dispatch_id or completed review receipt (reason={prop.get('reason_code')})")
    finally:
        con_ro.close()

    pol_res = active_decision_policy(home, pid, policy_id=policy_id or prop.get('policy_id'), now_iso=now_iso)
    require(pol_res['status'] == 'ACTIVE' and pol_res['policy'] is not None,
            f"POLICY_UNAVAILABLE: cannot activate proposal {prid!r} ({pol_res['status']})")
    pol = pol_res['policy']
    require(pol['autonomy'] in ('delegated', 'autonomous'),
            f"AUTONOMY_INSUFFICIENT: policy autonomy={pol['autonomy']!r} does not permit autonomous decision activation")

    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    require(bool(auth_path), 'UNVERIFIED_POLICY_DECISION: operator authorization path required (TT_REVIEW_AUTHORIZATION)')
    ws_path, _, config = _scope_config(eff_ws, auth_path)
    rec_dir_raw = config.get('records_dir') or config.get('approval_dir')
    require(bool(rec_dir_raw), 'UNVERIFIED_POLICY_DECISION: authorization missing records_dir')
    rec_dir = _protected_path(rec_dir_raw, ws_path)

    did = stable_id(prop['decision_id'], 'decision_id')
    rev = int(prop['requested_revision'])
    payload = {
        'proof_kind': 'POLICY_AUTHORIZED',
        'project_id': pid,
        'proposal_id': prid,
        'proposal_payload_digest': prop['payload_digest'],
        'decision_id': did,
        'revision': rev,
        'scope_level': prop['scope_level'],
        'scope_ref': prop['scope_ref'],
        'operation': prop['operation'],
        'selected': prop['selected'],
        'decision_summary': prop['decision_summary'],
        'decider_session': prop['decider_session'],
        'decider_role': 'decision-expert',
        'decider_role_revision': int(prop['decider_role_revision']),
        'decider_activation_epoch': int(prop['decider_activation_epoch']),
        'dispatch_receipt_id': str(dispatch_receipt_id).strip(),
        'policy_id': pol['policy_id'],
        'policy_revision': int(pol['policy_revision']),
        'policy_digest': pol['policy_digest'],
        'evidence_refs': list(prop.get('evidence_refs') or []),
    }
    if prop.get('goal_id'):
        payload['goal_id'] = prop['goal_id']
    if prop.get('worktree_id'):
        payload['worktree_id'] = prop['worktree_id']
    if prop.get('candidate_ref'):
        payload['candidate_ref'] = prop['candidate_ref']
    if prop.get('alternative'):
        payload['alternative'] = prop['alternative']
    if prop.get('crux'):
        payload['crux'] = prop['crux']
    if idempotency_key:
        payload['idempotency_key'] = str(idempotency_key)

    target, _, created_new = _install_content_addressed_decision_file(rec_dir, did, rev, payload)
    if _fault_hook:
        _fault_hook('after_file_write')

    try:
        res = activate_policy_decision(
            home, pid, str(target),
            policy_id=pol['policy_id'],
            authorization=auth_path,
            workspace=eff_ws,
            expected_revision=expected_revision,
            caller_session=None,
            notify_chiefs=notify_chiefs,
            now_iso=now_iso,
            delayed_proposal=True,
            proposal_record=prop,
            _fault_hook=_fault_hook,
        )
        if res.get('status') not in ('ACTIVATED', 'IDEMPOTENT_REPLAY'):
            _cleanup_unreferenced_decision_file(home, pid, target, created_new=created_new)
        return res
    except BaseException:
        _cleanup_unreferenced_decision_file(home, pid, target, created_new=created_new)
        raise
