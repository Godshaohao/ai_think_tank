"""Shared trusted test fixtures using the REAL review_records.py approval API and Verifier receipts (A2/A4)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'tools'))

from goal_loop_v2 import review_records  # noqa: E402


def make_trusted_approval(base_dir: Path, workspace: Path, *, project_id: str,
                          goal_id: str | None = None, decision_id: str = 'DEC-1',
                          decision_text: str = 'Approved decision', version: int = 1,
                          supersedes: str | None = None, review_id: str = 'rev-1',
                          approval_ref: str = 'operator:apr-1',
                          records_dir: Path | None = None, approval_dir: Path | None = None):
    """Create a real operator authorization + saved minutes + approved receipt via review_records.py."""
    base = Path(base_dir).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    ws = Path(workspace).resolve()
    scope = {'project': project_id, 'principal': 'operator-test', 'goal_id': goal_id, 'version': version}
    tag = f'{project_id}_{goal_id or "proj"}_{decision_id}_v{version}'
    rdir = Path(records_dir).resolve() if records_dir else (base / f'rr_records_{tag}')
    adir = Path(approval_dir).resolve() if approval_dir else (base / f'rr_approvals_{tag}')
    rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    adir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(rdir, 0o700)
    os.chmod(adir, 0o700)

    auth = base / f'rr_auth_{tag}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(ws),
        'scope': scope,
        'permissions': ['minutes', 'decision', 'read'],
        'records_dir': str(rdir),
        'approval_dir': str(adir),
        'approvers': ['human-owner'],
    }), encoding='utf-8')
    os.chmod(auth, 0o600)

    minutes = {
        'review_id': review_id,
        'question': f'Approve {decision_id}?',
        'consensus': 'Approved by human owner',
        'next_step': 'Enforce decision',
        'participants': [{'role': 'decision-expert', 'result_ref': f'ref:{review_id}'}],
        'objections': [],
        'rejected_options': [],
        'pending': [],
        'evidence_refs': [f'evidence:{decision_id}'],
    }
    rev_res = review_records.save_review(workspace=str(ws), authorization=str(auth), scope=scope, review=minutes)
    min_rev = rev_res.get('revision', 1)

    receipt = adir / f'receipt_{decision_id}_v{version}.json'
    receipt.write_text(json.dumps({
        'schema_version': 1,
        'approved': True,
        'workspace': str(ws),
        'scope': scope,
        'minutes_revision': min_rev,
        'decision': {
            'decision_id': decision_id,
            'decision': decision_text,
            'review_id': review_id,
            'approver': 'human-owner',
            'approval_ref': approval_ref,
            'rereview': 'on major scope change',
            'goal_ids': [goal_id] if goal_id else [],
            'ac_ids': ['AC-1'],
            'evidence_refs': [f'evidence:{decision_id}'],
            'effective_version': version,
            'supersedes': supersedes,
        },
    }), encoding='utf-8')
    os.chmod(receipt, 0o600)

    app_res = review_records.approve_decision(
        workspace=str(ws), authorization=str(auth), scope=scope, approval=str(receipt),
    )
    assert app_res['status'] == 'SAVED', app_res
    return str(auth), str(receipt), app_res['ref']


def make_verifier_receipt(base_dir: Path, *, project_id: str, task_id: str,
                          goal_id: str | None = None, owner_epoch: int | None = None,
                          candidate_ref: str | None = None, ac_version: int = 1,
                          verifier_session: str = 'ses-independent-verifier',
                          verdict: str = 'PASS'):
    """Write a canonical independent Verifier acceptance JSON receipt."""
    p = Path(base_dir).resolve() / f'verifier_{project_id}_{task_id}_{verdict}.json'
    payload = {
        'receipt_type': 'verifier_acceptance',
        'verdict': verdict,
        'project_id': project_id,
        'task_id': task_id,
        'goal_id': goal_id,
        'verifier_role': 'verifier',
        'verifier_session': verifier_session,
        'owner_epoch': owner_epoch,
        'candidate_ref': candidate_ref,
        'ac_version': ac_version,
    }
    p.write_text(json.dumps(payload), encoding='utf-8')
    os.chmod(p, 0o600)
    return str(p)
