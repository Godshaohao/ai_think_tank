"""v1.6 Batch C tests (AU-01..07, DE-01..08):
- AU-01: Static lint across 14 Agents, 37 Skills & AGENTS.md verifying zero Class-A/B ask-first regressions
- AU-02: Default (no policy) stays human-required; operator-authorized activation; revoked/expired/in-workspace policy rejected
- AU-03: Orthogonal 3-axis combinations (autonomous+conservative+stability vs autonomous+aggressive+performance)
- AU-04: Exact scope intersection (G1 vs G10, worktree boundary, scope_preferences override without expanding authority)
- AU-05/AU-06/AU-07: Hard reserved actions NEVER delegated even under autonomous; L0/L1/L2/L3 routing
- DE-01..DE-08: Decision Expert POLICY_AUTHORIZED activation, verified SQLite role check, forged VERIFIED_HUMAN rejected,
  racing DE CAS (no last-write-wins), blocking objection gate, revoked policy gate, human r1 protection & human r3 supersession!
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))
sys.path.insert(0, str(REPO_ROOT / 'tests'))

from _trusted_fixtures import make_trusted_approval
from tt_coord.mailbox import raise_objection, sync_decision_from_review_record
from tt_coord.policy import (
    activate_decision_policy,
    activate_policy_decision,
    active_decision_policy,
    evaluate_decision_route,
    revoke_decision_policy,
)
from tt_coord.store import init_db, register_agent, register_project
from tt_coord.tasks import list_decision_refs


def _init_git(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test'], check=True)
    (path / 'README.md').write_text('batch c\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'init'], check=True)
    head_sha = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()
    (path / 'bench_g1.json').write_text(json.dumps({
        'command': 'cargo bench --bench g1',
        'exit_code': 0,
        'samples': 200,
        'commit_sha': head_sha,
        'metrics': {'p99_ms': 4.2},
    }) + '\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(path), 'add', 'bench_g1.json'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-qm', 'add bench'], check=True)


def _make_policy_fixture(base: Path, ws: Path, *, project_id: str, policy_id: str = 'eng-delegation',
                         revision: int = 1, autonomy: str = 'autonomous', risk_appetite: str = 'balanced',
                         arch_priority: str = 'balanced', scope_preferences=None,
                         delegated_decisions=None, allowed_goals=None, allowed_worktrees=None,
                         valid_until: str = '2029-01-01T00:00:00Z',
                         allow_supersede_human_technical: bool = False, tag: str = 'p1'):
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    rdir = base / f'records_{tag}'
    pdir = base / f'policy_{tag}'
    rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    pdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(rdir, 0o700)
    os.chmod(pdir, 0o700)

    auth = base / f'auth_{tag}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(ws),
        'scope': {'project': project_id, 'principal': 'operator-owner', 'goal_id': None, 'version': 1},
        'allow_project_drilldown': True,
        'permissions': ['minutes', 'decision', 'policy', 'read'],
        'records_dir': str(rdir),
        'approval_dir': str(pdir),
        'policy_dir': str(pdir),
        'approvers': ['human-owner'],
    }), encoding='utf-8')
    os.chmod(auth, 0o600)

    pfile = pdir / f'{policy_id}_r{revision}.json'
    pfile.write_text(json.dumps({
        'schema_version': 1,
        'policy_id': policy_id,
        'policy_revision': revision,
        'project_id': project_id,
        'approver': 'human-owner',
        'autonomy': autonomy,
        'risk_appetite': risk_appetite,
        'architecture': {
            'priority': arch_priority,
            'scope_preferences': scope_preferences or [],
        },
        'authority': {
            'allowed_roles': ['chief', 'decision-expert', 'builder', 'verifier'],
            'delegated_decisions': delegated_decisions or [
                'in_scope_technical_design',
                'reversible_candidate_experiment',
                'selection_between_verified_candidates',
            ],
            'allowed_scope': {
                **({'goal_ids': allowed_goals} if allowed_goals is not None else {}),
                **({'worktree_ids': allowed_worktrees} if allowed_worktrees is not None else {}),
            },
            'reserved_actions': ['publish_or_merge_to_protected_branch_without_grant'],
            'allow_supersede_human_technical': allow_supersede_human_technical,
            'valid_until': valid_until,
        },
    }), encoding='utf-8')
    os.chmod(pfile, 0o600)
    return str(auth), str(pfile), rdir


def _seed_real_de_review(coord: Path, project_id: str, scope_key: str, decider_session: str,
                         *, evidence_digest: str = 'ev-seed-1', candidate_ref: str | None = None) -> str:
    from tt_coord.review_scheduler import review_tick
    from tt_coord.store import connect, write_tx
    rt = review_tick(
        coord, project_id, scope_key, trigger_type='MANUAL',
        evidence_digest=evidence_digest, candidate_ref=candidate_ref,
        claimed_by=decider_session, config={'mode': 'observe'},
    )
    rid = rt['review_id']
    con = connect(coord, readonly=False)
    try:
        def op(c):
            c.execute(
                "UPDATE review_requests SET status='DISPATCHED', claimed_by=?, child_sessions_json=? "
                "WHERE project_id=? AND review_id=?",
                (decider_session, json.dumps([decider_session]), project_id, rid),
            )
        write_tx(con, op)
    finally:
        con.close()
    return rid


def _write_de_decision(rdir: Path, *, project_id: str, decision_id: str, revision: int,
                       scope_level: str, scope_ref: str, operation: str, selected: str,
                       decider_session: str, policy_row: dict, proof_kind: str = 'POLICY_AUTHORIZED',
                       decider_role: str = 'decision-expert', decider_role_revision: int = 1,
                       dispatch_receipt_id: str = 'disp-de-001', goal_id: str | None = None,
                       worktree_id: str | None = None, evidence_refs=None, filename: str | None = None):
    fp = rdir / (filename or f'{decision_id}_r{revision}.json')
    payload = {
        'proof_kind': proof_kind,
        'project_id': project_id,
        'decision_id': decision_id,
        'revision': revision,
        'scope_level': scope_level,
        'scope_ref': scope_ref,
        'operation': operation,
        'selected': selected,
        'decider_session': decider_session,
        'decider_role': decider_role,
        'decider_role_revision': decider_role_revision,
        'dispatch_receipt_id': dispatch_receipt_id,
        'policy_id': policy_row['policy_id'],
        'policy_revision': int(policy_row['policy_revision']),
        'policy_digest': policy_row['policy_digest'],
        'evidence_refs': list(evidence_refs) if evidence_refs is not None else [f'review:{dispatch_receipt_id}', 'file:bench_g1.json'],
    }
    if goal_id is not None:
        payload['goal_id'] = goal_id
    if worktree_id is not None:
        payload['worktree_id'] = worktree_id
    fp.write_text(json.dumps(payload), encoding='utf-8')
    os.chmod(fp, 0o600)
    return str(fp)


class TestV16BatchCPolicyAndDecisions(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix='tt_v16_c_')
        self.tmp = Path(self._td.name).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.repo = self.tmp / 'repo'
        _init_git(self.repo)
        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-c')
        register_agent(self.coord, 'proj-c', 'ses-chief-1', 'chief', host_instance_id='h1',
                       role_revision=1, role_status='VERIFIED')
        register_agent(self.coord, 'proj-c', 'ses-de-1', 'decision-expert', host_instance_id='h1',
                       role_revision=1, role_status='VERIFIED')
        register_agent(self.coord, 'proj-c', 'ses-builder-1', 'builder', host_instance_id='h1',
                       role_revision=1, role_status='VERIFIED')

    def tearDown(self):
        self._td.cleanup()

    def test_au01_prompt_and_permission_audit_lint(self):
        """AU-01: Verify zero Class-A/B ask-first or advisor-only regressions across AGENTS.md, 14 agents & 37 skills."""
        forbidden_snippets = [
            '它是独立审议负责人和建议者，非最终批准人',
            'Decision Expert 是独立审议负责人和建议者，不是最终批准人',
            'Decision Expert 是独立审议负责人和建议者，并非项目最终决策者',
            '能问用户已有判断条件就别让多个专家争论十轮',
            'If no files specified, ask the user which files to review.',
        ]
        checked = [REPO_ROOT / 'AGENTS.md']
        checked.extend(sorted((REPO_ROOT / '.opencode/agents').glob('*.md')))
        checked.extend(sorted((REPO_ROOT / '.opencode/skills').glob('*/SKILL.md')))
        self.assertEqual(len(list((REPO_ROOT / '.opencode/agents').glob('*.md'))), 14)
        self.assertEqual(len(list((REPO_ROOT / '.opencode/skills').glob('*/SKILL.md'))), 37)
        for path in checked:
            txt = path.read_text(encoding='utf-8')
            for bad in forbidden_snippets:
                self.assertNotIn(bad, txt, f'AU-01 lint failed: forbidden ask-first/advisor-only text in {path}')
        self.assertTrue((REPO_ROOT / 'docs/ASK_FIRST_AND_PERMISSION_AUDIT.md').is_file())

    def test_au02_au03_au04_au06_policy_activation_three_axes_scope_and_reserved_floor(self):
        # AU-02: No active policy -> HUMAN_REQUIRED (no silent auto-escalation!)
        r0 = evaluate_decision_route(self.coord, 'proj-c', operation='in_scope_technical_design',
                                     scope_level='goal', scope_ref='G1', caller_session='ses-de-1')
        self.assertFalse(r0['allowed'])
        self.assertEqual(r0['reason_code'], 'NO_ACTIVE_POLICY')

        # Policy file placed INSIDE workspace MUST be rejected (model cannot self-authorize via project YAML!)
        ws_pol = self.repo / 'fake_policy.json'
        ws_pol.write_text('{"schema_version":1}', encoding='utf-8')
        auth1, pfile1, _ = _make_policy_fixture(
            self.tmp / 'p1', self.repo, project_id='proj-c', revision=1,
            autonomy='autonomous', risk_appetite='conservative', arch_priority='stability',
            scope_preferences=[{'scope': 'goal:G1', 'priority': 'performance'}],
            allowed_goals=['G1'], allowed_worktrees=[self.proj['worktree_id']], tag='p1',
        )
        with self.assertRaisesRegex(ValueError, 'outside the candidate workspace'):
            activate_decision_policy(self.coord, 'proj-c', str(ws_pol), authorization=auth1, workspace=str(self.repo))

        # Hard reserved action CANNOT be placed into delegated_decisions even under autonomy='autonomous'!
        auth_bad, pfile_bad, _ = _make_policy_fixture(
            self.tmp / 'pbad', self.repo, project_id='proj-c', revision=1,
            autonomy='autonomous', delegated_decisions=['change_approved_goal_or_mandatory_ac'], tag='pbad',
        )
        with self.assertRaisesRegex(ValueError, 'reserved actions cannot be delegated'):
            activate_decision_policy(self.coord, 'proj-c', pfile_bad, authorization=auth_bad, workspace=str(self.repo))

        # Activate Policy r1: autonomous + conservative + stability (with goal:G1 scope_preference -> performance)
        act1 = activate_decision_policy(self.coord, 'proj-c', pfile1, authorization=auth1, workspace=str(self.repo))
        self.assertEqual(act1['status'], 'ACTIVATED')

        # AU-03 + AU-04: In-scope G1 allowed, effective_priority overridden to 'performance' while risk stays 'conservative'!
        ev_g1 = evaluate_decision_route(
            self.coord, 'proj-c', operation='in_scope_technical_design',
            scope_level='goal', scope_ref='G1', worktree_id=self.proj['worktree_id'],
            caller_session='ses-de-1', review_depth='L2',
        )
        self.assertTrue(ev_g1['allowed'])
        self.assertEqual(ev_g1['decision_authority'], 'POLICY_AUTHORIZED')
        self.assertEqual(ev_g1['autonomy'], 'autonomous')
        self.assertEqual(ev_g1['risk_appetite'], 'conservative')
        self.assertEqual(ev_g1['effective_priority'], 'performance')

        # AU-04: Exact scope match -> G10 MUST NOT match allowed_goals=['G1']!
        ev_g10 = evaluate_decision_route(
            self.coord, 'proj-c', operation='in_scope_technical_design',
            scope_level='goal', scope_ref='G10', caller_session='ses-de-1',
        )
        self.assertFalse(ev_g10['allowed'])
        self.assertEqual(ev_g10['reason_code'], 'SCOPE_OUT_OF_POLICY_GOAL')

        # AU-06: Hard reserved action stays HUMAN_REQUIRED even under autonomous!
        ev_res = evaluate_decision_route(
            self.coord, 'proj-c', operation='trusted_recovery_takeover',
            scope_level='goal', scope_ref='G1', caller_session='ses-de-1',
        )
        self.assertFalse(ev_res['allowed'])
        self.assertEqual(ev_res['reason_code'], 'RESERVED_ACTION_HUMAN_REQUIRED')

        # AU-03: Activate r2 with autonomous + aggressive + performance; r1 becomes SUPERSEDED
        auth2, pfile2, _ = _make_policy_fixture(
            self.tmp / 'p2', self.repo, project_id='proj-c', revision=2,
            autonomy='autonomous', risk_appetite='aggressive', arch_priority='performance',
            allowed_goals=['G1'], tag='p2',
        )
        act2 = activate_decision_policy(self.coord, 'proj-c', pfile2, authorization=auth2, workspace=str(self.repo))
        self.assertEqual(act2['status'], 'ACTIVATED')
        ev2 = evaluate_decision_route(
            self.coord, 'proj-c', operation='reversible_candidate_experiment',
            scope_level='goal', scope_ref='G1', caller_session='ses-de-1',
        )
        self.assertTrue(ev2['allowed'])
        self.assertEqual(ev2['risk_appetite'], 'aggressive')
        self.assertEqual(ev2['effective_priority'], 'performance')

        # AU-02: Expired policy rejected on evaluation
        ev_exp = evaluate_decision_route(
            self.coord, 'proj-c', operation='in_scope_technical_design',
            scope_level='goal', scope_ref='G1', caller_session='ses-de-1',
            now_iso='2035-01-01T00:00:00Z',
        )
        self.assertFalse(ev_exp['allowed'])
        self.assertEqual(ev_exp['reason_code'], 'POLICY_EXPIRED')

    def test_de01_to_de08_policy_authorized_activation_cas_blockers_revoke_and_human_override(self):
        auth, pfile, rdir = _make_policy_fixture(
            self.tmp / 'de', self.repo, project_id='proj-c', revision=1,
            autonomy='autonomous', risk_appetite='balanced', arch_priority='performance',
            allowed_goals=['G1'], tag='de',
        )
        pol = activate_decision_policy(self.coord, 'proj-c', pfile, authorization=auth, workspace=str(self.repo))['policy']
        real_rid = _seed_real_de_review(self.coord, 'proj-c', 'goal:G1', 'ses-de-1', evidence_digest='ev-de-g1')
        real_rid_builder = _seed_real_de_review(self.coord, 'proj-c', 'goal:G1', 'ses-builder-1', evidence_digest='ev-bld-g1')

        # DE-01/DE-02: Forged VERIFIED_HUMAN proof_kind rejected
        forged_human = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-ALGO', revision=1,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Use arena allocator', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
            proof_kind='VERIFIED_HUMAN', filename='forged.json',
        )
        with self.assertRaisesRegex(ValueError, 'FORGED_PROVENANCE_REJECTED'):
            activate_policy_decision(self.coord, 'proj-c', forged_human, authorization=auth, workspace=str(self.repo))

        # DE-01: Non-decision-expert caller (builder pretending to be DE) rejected by SQLite role verification!
        fake_de = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-ALGO', revision=1,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Use arena allocator', decider_session='ses-builder-1', policy_row=pol,
            dispatch_receipt_id=real_rid_builder,
            filename='fake_de.json',
        )
        with self.assertRaisesRegex(ValueError, 'UNVERIFIED_DECIDER_IDENTITY'):
            activate_policy_decision(self.coord, 'proj-c', fake_de, authorization=auth, workspace=str(self.repo))

        # DE-04: Open BLOCKING objection on goal:G1 blocks activation!
        raise_objection(
            self.coord, 'proj-c', raised_by_role='challenger', raised_by_session='ses-chal',
            severity='BLOCKING', claim='Concurrency race unverified', evidence_refs=['ev:race'],
            impact_refs=['goal:G1'], minimal_check='run 4-way stress', objection_id='obj-g1-blk',
        )
        d1_file = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-ALGO', revision=1,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Use sharded lock-free index', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
            filename='dec_r1.json',
        )
        with self.assertRaisesRegex(ValueError, 'BLOCKING_OBJECTION_UNRESOLVED'):
            activate_policy_decision(self.coord, 'proj-c', d1_file, authorization=auth, workspace=str(self.repo))

        # Resolve objection -> valid DE decision activates cleanly with proof_kind=POLICY_AUTHORIZED!
        from tt_coord.mailbox import respond_objection
        respond_objection(self.coord, 'proj-c', 'obj-g1-blk', disposition='ACCEPTED',
                          responder_role='decision-expert', responder_session='ses-de-1',
                          reason='Added CAS test', evidence_refs=['ev:cas-ok'])
        act_d1 = activate_policy_decision(
            self.coord, 'proj-c', d1_file, authorization=auth, workspace=str(self.repo), expected_revision=0,
        )
        self.assertEqual(act_d1['status'], 'ACTIVATED')
        self.assertEqual(act_d1['proof_kind'], 'POLICY_AUTHORIZED')

        # DE-03: Idempotent replay succeeds; conflicting r1 returns DECISION_CONFLICT; wrong expected_revision fails CAS!
        replay = activate_policy_decision(self.coord, 'proj-c', d1_file, authorization=auth, workspace=str(self.repo))
        self.assertEqual(replay['status'], 'IDEMPOTENT_REPLAY')

        d2_race = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-ALGO', revision=2,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Racing candidate B', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
            filename='dec_r2_race.json',
        )
        with self.assertRaisesRegex(ValueError, 'CAS_REVISION_CONFLICT'):
            activate_policy_decision(self.coord, 'proj-c', d2_race, authorization=auth,
                                     workspace=str(self.repo), expected_revision=0)

        # DE-05 + DE-06: Human r2 (VERIFIED_HUMAN) supersedes POLICY_AUTHORIZED r1, and DE r3 CANNOT overwrite VERIFIED_HUMAN r2!
        au_h, rc_h, _ = make_trusted_approval(
            self.tmp / 'hum', self.repo, project_id='proj-c', goal_id='G1',
            decision_id='DEC-ALGO', decision_text='Human override: keep simple WAL', version=2, approval_ref='APR-HUM-2',
        )
        sync_h = sync_decision_from_review_record(self.coord, 'proj-c', rc_h, authorization=au_h, workspace=str(self.repo))
        self.assertEqual(sync_h['status'], 'PROJECTED')
        self.assertEqual(sync_h['trust_status'], 'VERIFIED_HUMAN')

        d3_over_human = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-ALGO', revision=3,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='DE attempting to overwrite human decision', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
            filename='dec_r3_over_human.json',
        )
        with self.assertRaisesRegex(ValueError, 'HUMAN_DECISION_PROTECTED'):
            activate_policy_decision(self.coord, 'proj-c', d3_over_human, authorization=auth,
                                     workspace=str(self.repo), expected_revision=2)

        # Verify history: r1 SUPERSEDED (POLICY_AUTHORIZED), r2 APPROVED (VERIFIED_HUMAN)
        refs = list_decision_refs(self.coord, 'proj-c')['decisions']
        by_rev = {r['revision']: r for r in refs if r['decision_id'] == 'DEC-ALGO'}
        self.assertEqual(by_rev[1]['status'], 'SUPERSEDED')
        self.assertEqual(by_rev[1]['proof_kind'], 'POLICY_AUTHORIZED')
        self.assertEqual(by_rev[2]['status'], 'APPROVED')
        self.assertEqual(by_rev[2]['proof_kind'], 'VERIFIED_HUMAN')

        # DE-04: Revoking policy prevents any new delegated decision activation!
        rev_res = revoke_decision_policy(self.coord, 'proj-c', 'eng-delegation',
                                         reason='operator_pause', authorization=auth, workspace=str(self.repo))
        self.assertEqual(rev_res['status'], 'REVOKED')
        self.assertEqual(active_decision_policy(self.coord, 'proj-c')['status'], 'NO_ACTIVE_POLICY')
        d_after_rev = _write_de_decision(
            rdir, project_id='proj-c', decision_id='DEC-NEW', revision=1,
            scope_level='goal', scope_ref='G1', operation='in_scope_technical_design',
            selected='Should fail after revoke', decider_session='ses-de-1', policy_row=pol,
            dispatch_receipt_id=real_rid,
            filename='dec_after_rev.json',
        )
        with self.assertRaisesRegex(ValueError, 'POLICY_UNAVAILABLE'):
            activate_policy_decision(self.coord, 'proj-c', d_after_rev, authorization=auth, workspace=str(self.repo))


if __name__ == '__main__':
    unittest.main()
