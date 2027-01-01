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


def make_verifier_receipt(base_dir: Path, *, workspace: Path, project_id: str, task_id: str,
                          goal_id: str | None = None, owner_epoch: int = 1,
                          candidate_ref: str = 'cand-verified-1', ac_version: int = 1,
                          verifier_session: str = 'ses-independent-verifier',
                          host_scope: str = 'test-verifier-host',
                          evidence_digest: str | None = None,
                          verdict: str = 'PASS'):
    """Create a trusted operator authorization + protected Verifier acceptance receipt outside workspace (H1)."""
    base = Path(base_dir).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    ws = Path(workspace).resolve()
    tag = f'ver_{project_id}_{task_id}_{owner_epoch}_{verdict}'
    rdir = base / f'vr_records_{tag}'
    vdir = base / f'vr_verifier_{tag}'
    rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    vdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(rdir, 0o700)
    os.chmod(vdir, 0o700)

    auth = base / f'vr_auth_{tag}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(ws),
        'scope': {'project': project_id, 'principal': 'operator-test', 'goal_id': goal_id, 'version': ac_version},
        'permissions': ['minutes', 'decision', 'read'],
        'records_dir': str(rdir),
        'approval_dir': str(vdir),
        'verifier_dir': str(vdir),
        'approvers': ['human-owner'],
        'verifiers': [verifier_session],
        'host_scope': host_scope,
    }), encoding='utf-8')
    os.chmod(auth, 0o600)

    p = vdir / f'verifier_{project_id}_{task_id}_{verdict}.json'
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
        'host_scope': host_scope,
        'evidence_digest': evidence_digest or f'ev-sha256-{project_id}-{task_id}-{candidate_ref}',
    }
    p.write_text(json.dumps(payload), encoding='utf-8')
    os.chmod(p, 0o600)
    return str(p), str(auth)


def make_recovery_receipts(base_dir: Path, *, workspace: Path, project_id: str, recovery_id: str,
                           old_session_id: str, owner_epoch: int, task_id: str | None = None,
                           goal_id: str | None = None, strategy: str = 'new_session_inherit_task',
                           approver: str = 'human-owner', approval_ref: str = 'APR-REC-1',
                           new_session_id: str = 'ses-recovered-1', new_owner_epoch: int | None = None,
                           old_writer_stopped: bool = True, fencing_enforced: bool = True,
                           bridge_verified: bool = True, host_receipt_id: str = 'host-rec-001',
                           tag: str = 'rec'):
    """Create operator-authorized recovery approval & bridge execution receipts outside workspace (H2)."""
    base = Path(base_dir).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    ws = Path(workspace).resolve()
    rdir = base / f'rec_records_{tag}'
    adir = base / f'rec_approvals_{tag}'
    rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    adir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(rdir, 0o700)
    os.chmod(adir, 0o700)

    auth = base / f'rec_auth_{tag}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(ws),
        'scope': {'project': project_id, 'principal': 'operator-test', 'goal_id': goal_id, 'version': 1},
        'permissions': ['minutes', 'decision', 'read'],
        'records_dir': str(rdir),
        'approval_dir': str(adir),
        'recovery_dir': str(adir),
        'approvers': ['human-owner'],
    }), encoding='utf-8')
    os.chmod(auth, 0o600)

    approval_file = adir / f'recovery_approval_{recovery_id}.json'
    approval_file.write_text(json.dumps({
        'schema_version': 1,
        'receipt_type': 'recovery_approval',
        'approved': True,
        'workspace': str(ws),
        'project_id': project_id,
        'recovery_id': recovery_id,
        'session_id': old_session_id,
        'owner_epoch': owner_epoch,
        'task_id': task_id,
        'goal_id': goal_id,
        'strategy': strategy,
        'approver': approver,
        'approval_ref': approval_ref,
    }), encoding='utf-8')
    os.chmod(approval_file, 0o600)

    exec_file = adir / f'recovery_exec_{recovery_id}.json'
    exec_file.write_text(json.dumps({
        'schema_version': 1,
        'receipt_type': 'recovery_bridge_execution',
        'project_id': project_id,
        'recovery_id': recovery_id,
        'task_id': task_id,
        'goal_id': goal_id,
        'approval_ref': approval_ref,
        'strategy': strategy,
        'old_session_id': old_session_id,
        'old_owner_epoch': owner_epoch,
        'new_session_id': new_session_id,
        'new_owner_epoch': new_owner_epoch if new_owner_epoch is not None else (owner_epoch + 1),
        'old_writer_stopped': old_writer_stopped,
        'fencing_enforced': fencing_enforced,
        'bridge_verified': bridge_verified,
        'host_receipt_id': host_receipt_id,
    }), encoding='utf-8')
    os.chmod(exec_file, 0o600)
    return str(auth), str(approval_file), str(exec_file)


def make_real_review_bridge_fixture(base_dir: Path, workspace: Path, *,
                                    host_scope: str = 'test-readonly-host',
                                    tag: str = 'default'):
    """Create a REAL ReviewBridge manifest + isolated executable script outside workspace (G01–G03).

    State & behavior of the fixture executable are driven by a JSON control file (`state_file`)
    and every START/RECONCILE/QUIESCENCE invocation is appended to `log_file` so tests can
    exercise the UNMODIFIED `goal_loop_v2.review_bridge.ReviewBridge` end-to-end across processes.
    """
    base = Path(base_dir).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    ws = Path(workspace).resolve()
    bdir = base / f'review_bridge_{tag}'
    bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(bdir, 0o700)

    state_file = bdir / 'bridge_state.json'
    log_file = bdir / 'bridge_calls.jsonl'
    state_file.write_text(json.dumps({
        'start_mode': 'COMPLETED',
        'reconcile_mode': 'PENDING',
        'quiescent': True,
        'delay_ms': 0,
        'override_candidate': None,
        'override_host_scope': None,
        'include_objection': False,
        'omit_role': None,
    }), encoding='utf-8')
    os.chmod(state_file, 0o600)

    exe = bdir / 'review_host_fixture.py'
    exe_src = f'''#!/usr/bin/env python3
import fcntl, json, sys, time
from pathlib import Path

STATE = Path({str(state_file)!r})
LOG = Path({str(log_file)!r})
LOCK = Path({str(bdir / 'bridge.lock')!r})

req = json.loads(sys.stdin.read())
op = req.get('operation')
with LOCK.open('a+') as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    cfg = json.loads(STATE.read_text(encoding='utf-8'))
    with LOG.open('a', encoding='utf-8') as logf:
        logf.write(json.dumps({{'operation': op, 'review_id': req.get('review_id'), 'candidate': req.get('candidate'), 'scope': req.get('scope')}}) + '\\n')

delay_ms = int(cfg.get('delay_ms') or 0)
if delay_ms > 0:
    time.sleep(delay_ms / 1000.0)

binding = {{
    'version': 2,
    'isolated_read_only': True,
    'workspace': req['workspace'],
    'review_id': req['review_id'],
    'candidate': cfg.get('override_candidate') or req['candidate'],
    'scope': req['scope'],
    'host_scope': cfg.get('override_host_scope') or req['host_scope'],
}}

def make_completed():
    roles = ['chief', 'decision-expert', 'challenger']
    omit = cfg.get('omit_role')
    if omit:
        roles = [r for r in roles if r != omit]
    rid = req['review_id']
    participants = [
        {{'role': r, 'session_id': f'ses-{{rid}}-{{r}}', 'status': 'COMPLETED',
          'result_ref': f'res:{{rid}}:{{r}}', 'evidence_ref': f'ev:{{rid}}:{{r}}'}}
        for r in roles
    ]
    sessions = [
        {{'session_id': f'ses-{{rid}}-{{r}}', 'role': r, 'recorded_input': 120}}
        for r in roles
    ]
    objections = []
    chief_resp = {{}}
    if cfg.get('include_objection'):
        objections.append({{'id': 'obj1', 'material': True, 'detail': 'Need stronger verification', 'evidence_ref': 'ev:obj1'}})
        chief_resp['obj1'] = {{'disposition': 'ACCEPTED', 'reason': 'Will strengthen verification'}}
    return {{
        **binding,
        'status': 'COMPLETED',
        'sessions': sessions,
        'participants': participants,
        'objections': objections,
        'chief_response': chief_resp,
        'chief_session_id': f'ses-{{rid}}-chief',
        'chief_evidence_ref': f'ev:{{rid}}:chief',
        'quiescent': bool(cfg.get('quiescent', True)),
        'disposition': 'CONTINUE',
        'recommendation': 'Proceed with bounded verified step',
    }}

if op == 'START':
    mode = cfg.get('start_mode', 'COMPLETED')
    if mode == 'CRASH':
        sys.exit(2)
    if mode == 'PENDING':
        out = {{**binding, 'status': 'PENDING', 'sessions': [{{'session_id': f"ses-{{req['review_id']}}-chief", 'role': 'chief', 'recorded_input': 50}}]}}
    else:
        out = make_completed()
elif op == 'RECONCILE':
    mode = cfg.get('reconcile_mode', 'PENDING')
    if mode == 'CRASH':
        sys.exit(2)
    if mode == 'NOT_CREATED':
        out = {{**binding, 'status': 'NOT_CREATED', 'sessions': []}}
    elif mode == 'COMPLETED':
        out = make_completed()
    else:
        out = {{**binding, 'status': 'PENDING', 'sessions': [{{'session_id': f"ses-{{req['review_id']}}-chief", 'role': 'chief', 'recorded_input': 50}}]}}
elif op == 'QUIESCENCE':
    out = {{**binding, 'quiescent': bool(cfg.get('quiescent', True)), 'session_ids': req.get('session_ids', [])}}
else:
    sys.exit(3)

sys.stdout.write(json.dumps(out))
'''
    exe.write_text(exe_src, encoding='utf-8')
    os.chmod(exe, 0o700)

    manifest = bdir / 'bridge_manifest.json'
    manifest.write_text(json.dumps({
        'version': 2,
        'workspace': str(ws),
        'read_only_verified': True,
        'host_scope': host_scope,
        'executable': str(exe),
    }), encoding='utf-8')
    os.chmod(manifest, 0o600)
    return str(manifest), state_file, log_file
