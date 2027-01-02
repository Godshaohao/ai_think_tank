#!/usr/bin/env python3
"""v1.6.3 RC2 Hardening Counterexample Suite (P0-1, P0-4, P1-1, Launcher launch_id & WezTerm Executor)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'tools'))

from tt_coord.importer import import_dispatch_ledger
from tt_coord.policy import activate_captured_proposal, activate_decision_policy
from tt_coord.proposals import capture_decision_proposal
from tt_coord.store import connect, init_db, register_agent, register_project, register_source
from tt_coord.tasks import claim_coord_task, register_coord_task, transfer_coord_task_owner
from tt_config.setup import launch_session, setup_bootstrap
from tt_terminal.wezterm_adapter import execute_workbench_layout, plan_workbench_layout

TT = REPO / 'tools' / 'tt'


def _git_init_with_bench(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
    (repo / 'README.md').write_text('v1.6.3 rc2\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'init'], check=True)
    sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    (repo / 'bench.json').write_text(json.dumps({
        'command': 'python3 bench.py --samples 10',
        'exit_code': 0,
        'samples': 10,
        'commit_sha': sha,
        'metrics': {'p99_ms': 1.25},
    }), encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', 'bench.json'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'add bench'], check=True)
    return subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()


def _make_policy_fixture(pdir: Path, repo: Path, *, project_id: str, worktree_id: str,
                         policy_id='pol-rc2', revision=1, autonomy='autonomous',
                         risk_appetite='balanced', arch_priority='performance',
                         allowed_goals=('G1',)):
    pdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(pdir, 0o700)
    auth = pdir / f'auth-{policy_id}-r{revision}.json'
    auth.write_text(json.dumps({
        'schema_version': 1,
        'workspace': str(repo),
        'scope': {'project': project_id, 'principal': 'op', 'goal_id': None, 'version': 1},
        'allow_project_drilldown': True,
        'permissions': ['minutes', 'decision', 'policy', 'read'],
        'records_dir': str(pdir),
        'approval_dir': str(pdir),
        'policy_dir': str(pdir),
        'approvers': ['human-owner'],
    }), encoding='utf-8')
    os.chmod(auth, 0o600)
    pfile = pdir / f'policy-{policy_id}-r{revision}.json'
    pfile.write_text(json.dumps({
        'schema_version': 1,
        'policy_id': policy_id,
        'policy_revision': revision,
        'project_id': project_id,
        'approver': 'human-owner',
        'autonomy': autonomy,
        'risk_appetite': risk_appetite,
        'architecture': {'priority': arch_priority, 'scope_preferences': []},
        'authority': {
            'allowed_roles': ['chief', 'decision-expert'],
            'delegated_decisions': ['in_scope_technical_design', 'selection_between_verified_candidates'],
            'allowed_scope': {'goal_ids': list(allowed_goals), 'worktree_ids': [worktree_id]},
            'reserved_actions': [],
            'valid_until': '2099-01-01T00:00:00Z',
        },
    }), encoding='utf-8')
    os.chmod(pfile, 0o600)
    return str(auth), str(pfile)


def _run_tt(args, *, env):
    proc = subprocess.run(
        [sys.executable, '-B', str(TT), *args],
        env={**os.environ, **env},
        capture_output=True, text=True, check=False, timeout=20,
    )
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = {'raw_stdout': proc.stdout}
    return proc.returncode, payload, proc.stderr


def _proposal_text(decision_id='D-RC2-01', selected='candidate-b', evidence_refs=None):
    obj = {
        'schema_version': 1,
        'kind': 'DECISION_PROPOSAL',
        'decision_id': decision_id,
        'requested_revision': 1,
        'selected': selected,
        'operation': 'in_scope_technical_design',
        'decision_summary': 'Candidate B preserves AC2 mutable semantics with measured benchmark evidence.',
        'evidence_refs': evidence_refs or ['file:bench.json'],
        'alternative': 'candidate-a',
        'crux': 'Mutable DATA invalidates unsafe caching.',
        'flip_conditions': ['DATA becomes immutable'],
        'residual_risks': ['Per-call len guard'],
        'disposition': 'PROPOSED',
    }
    return f'Analysis complete.\n```json\n{json.dumps(obj, ensure_ascii=False, indent=2)}\n```\n'


class TestV163RC2Hardening(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt_v163_rc2_')).resolve()
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        self.repo = self.tmp / 'repo'
        self.commit_sha = _git_init_with_bench(self.repo)
        self.state_home = self.tmp / 'state_home'
        self.state_home.mkdir(mode=0o700)
        os.chmod(self.state_home, 0o700)
        self._old_sh = os.environ.get('TT_STATE_HOME')
        os.environ['TT_STATE_HOME'] = str(self.state_home)

        init_db(self.coord)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-rc2')
        self.wt_id = self.proj['worktree_id']
        for sid, role, rev in [
            ('ses-chief-1', 'chief', 1),
            ('ses-chief-2', 'chief', 1),
            ('ses-de-1', 'decision-expert', 2),
            ('ses-builder-1', 'builder', 1),
            ('ses-challenger-1', 'challenger', 1),
        ]:
            register_agent(self.coord, 'proj-rc2', sid, role, host_instance_id='h1',
                           worktree_id=self.wt_id, role_revision=rev, role_status='VERIFIED')
        register_agent(self.coord, 'proj-rc2', 'ses-monitor-1', 'chief', host_instance_id='h1',
                       worktree_id=self.wt_id, role_revision=1, role_status='VERIFIED', mode='monitor')

    def tearDown(self):
        if self._old_sh is None:
            os.environ.pop('TT_STATE_HOME', None)
        else:
            os.environ['TT_STATE_HOME'] = self._old_sh
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_dispatch_and_review(self, *, dispatch_id, review_id, goal_id='G1',
                                  decider='ses-de-1', parent='ses-chief-1', participants=None):
        dpath = self.state_home / 'dispatch-state.json'
        cur = json.loads(dpath.read_text(encoding='utf-8')) if dpath.exists() else {'version': 2, 'dispatches': {}}
        cur['dispatches'][dispatch_id] = {
            'dispatch_id': dispatch_id, 'task_id': f'T-{dispatch_id}', 'goal_id': goal_id,
            'parent_session_id': parent, 'child_session_id': decider,
            'agent': 'decision-expert', 'state': 'COMPLETED', 'attempts': 1,
        }
        dpath.write_text(json.dumps(cur), encoding='utf-8')
        src = register_source(self.coord, 'proj-rc2', str(dpath), 'dispatch_state', worktree_id=self.wt_id)
        import_dispatch_ledger(self.coord, 'proj-rc2', source_id=src['source']['source_id'])

        con = connect(self.coord, readonly=False)
        try:
            now = '2027-01-02T12:00:00Z'
            parts = participants if participants is not None else [decider]
            con.execute(
                'INSERT OR REPLACE INTO review_requests('
                'review_id, project_id, scope_key, work_key, trigger_type, '
                'evidence_digest, mode, status, claimed_by, child_sessions_json, participants_json, '
                'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (review_id, 'proj-rc2', f'goal:{goal_id}', f'wk-{review_id}', 'MANUAL',
                 f'ed-{review_id}', 'observe', 'COMPLETED', parts[0], json.dumps(parts), json.dumps(parts),
                 now, now),
            )
            con.commit()
        finally:
            con.close()

    def _write_trusted_raw(self, name: str, text: str, *, mode: int = 0o600) -> Path:
        ev_dir = self.state_home / 'proposal-evidence'
        ev_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(ev_dir, 0o700)
        p = ev_dir / name
        p.write_text(text, encoding='utf-8')
        os.chmod(p, mode)
        return p

    # ── P0-1: Proposal provenance & mandatory submitter binding ──────────────

    def test_p01_cli_proposal_capture_requires_trusted_0600_evidence_and_matching_dispatch(self):
        raw_text = _proposal_text('D-P01-01')
        raw_file = self.tmp / 'plain_raw.txt'
        raw_file.write_text(raw_text, encoding='utf-8')
        self._seed_dispatch_and_review(dispatch_id='disp-p01', review_id='rev-p01')
        env = {'TT_COORD_HOME': str(self.coord), 'TT_STATE_HOME': str(self.state_home)}

        # 1. Bare CLI call WITHOUT --raw-evidence-path must be REJECTED
        rc, out, err = _run_tt([
            'coord', 'proposal', 'capture', '--project', 'proj-rc2',
            '--parent-session', 'ses-chief-1', '--decider-session', 'ses-de-1',
            '--dispatch-id', 'disp-p01', '--goal', 'G1',
            '--raw-output-file', str(raw_file),
        ], env=env)
        self.assertNotEqual(rc, 0, f'expected failure without --raw-evidence-path, got out={out} err={err}')
        self.assertIn('PROPOSAL_EVIDENCE_UNTRUSTED', (err or '') + json.dumps(out or {}))

        # 2. World-readable 0644 evidence file inside state_home -> REJECTED
        bad_mode = self._write_trusted_raw('bad_mode.txt', raw_text, mode=0o644)
        rc, out, err = _run_tt([
            'coord', 'proposal', 'capture', '--project', 'proj-rc2',
            '--parent-session', 'ses-chief-1', '--decider-session', 'ses-de-1',
            '--dispatch-id', 'disp-p01', '--goal', 'G1',
            '--raw-output-file', str(raw_file), '--raw-evidence-path', str(bad_mode),
        ], env=env)
        self.assertNotEqual(rc, 0)
        self.assertIn('PROPOSAL_EVIDENCE_UNTRUSTED', (err or '') + json.dumps(out or {}))

        # 3. Tampered digest between raw-output-file and raw-evidence-path -> REJECTED
        tampered = self._write_trusted_raw('tampered.txt', raw_text + '\nTAMPERED', mode=0o600)
        rc, out, err = _run_tt([
            'coord', 'proposal', 'capture', '--project', 'proj-rc2',
            '--parent-session', 'ses-chief-1', '--decider-session', 'ses-de-1',
            '--dispatch-id', 'disp-p01', '--goal', 'G1',
            '--raw-output-file', str(raw_file), '--raw-evidence-path', str(tampered),
        ], env=env)
        self.assertNotEqual(rc, 0)
        self.assertIn('PROPOSAL_EVIDENCE_DIGEST_MISMATCH', (err or '') + json.dumps(out or {}))

        # 4. Mismatched dispatch_attempts parent_session -> REJECTED
        good_ev = self._write_trusted_raw('good.txt', raw_text, mode=0o600)
        rc, out, err = _run_tt([
            'coord', 'proposal', 'capture', '--project', 'proj-rc2',
            '--parent-session', 'ses-chief-2', '--decider-session', 'ses-de-1',
            '--dispatch-id', 'disp-p01', '--goal', 'G1',
            '--raw-output-file', str(raw_file), '--raw-evidence-path', str(good_ev),
        ], env=env)
        self.assertEqual((out or {}).get('status'), 'REJECTED', f'rc={rc} out={out} err={err}')
        self.assertEqual(out.get('code'), 'PROPOSAL_DISPATCH_MISMATCH')

        # 5. Valid 0600 file inside 0700 TT_STATE_HOME + matching dispatch -> CAPTURED
        rc, out, err = _run_tt([
            'coord', 'proposal', 'capture', '--project', 'proj-rc2',
            '--parent-session', 'ses-chief-1', '--decider-session', 'ses-de-1',
            '--dispatch-id', 'disp-p01', '--goal', 'G1',
            '--raw-output-file', str(raw_file), '--raw-evidence-path', str(good_ev),
        ], env=env)
        self.assertEqual(rc, 0, f'rc={rc} out={out} err={err}')
        self.assertEqual(out.get('status'), 'CAPTURED')

    def test_p01_activate_requires_verified_parent_chief_submitter_unless_operator_override(self):
        auth, pfile = _make_policy_fixture(
            self.tmp / 'pol_p01', self.repo, project_id='proj-rc2', worktree_id=self.wt_id,
            policy_id='pol-p01', autonomy='autonomous', risk_appetite='balanced',
            arch_priority='performance', allowed_goals=('G1',),
        )
        activate_decision_policy(self.coord, 'proj-rc2', pfile, authorization=auth, workspace=str(self.repo))
        self._seed_dispatch_and_review(dispatch_id='disp-p01b', review_id='rev-p01b')
        cap = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P01-ACT'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p01b', goal_id='G1', worktree_id=self.wt_id,
        )
        self.assertEqual(cap['status'], 'CAPTURED')
        pid = cap['proposal']['proposal_id']

        # Omitted submitter_session -> SUBMITTER_SESSION_REQUIRED
        with self.assertRaisesRegex(ValueError, 'SUBMITTER_SESSION_REQUIRED'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', pid,
                workspace=str(self.repo), authorization=auth,
            )

        # Another Chief (not parent_session_id) -> SUBMITTER_SESSION_MISMATCH
        with self.assertRaisesRegex(ValueError, 'SUBMITTER_SESSION_MISMATCH'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', pid,
                workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-2',
            )

        # Monitor session -> REJECTED
        with self.assertRaises(ValueError):
            activate_captured_proposal(
                self.coord, 'proj-rc2', pid,
                workspace=str(self.repo), authorization=auth, submitter_session='ses-monitor-1',
            )

        # Matching VERIFIED parent Chief -> ACTIVATED
        r_ok = activate_captured_proposal(
            self.coord, 'proj-rc2', pid,
            workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
        )
        self.assertEqual(r_ok['status'], 'ACTIVATED', f'got {r_ok}')
        self.assertEqual(r_ok['proof_kind'], 'POLICY_AUTHORIZED')

        # Explicit operator_override=True works on a fresh proposal
        self._seed_dispatch_and_review(dispatch_id='disp-p01b-op', review_id='rev-p01b')
        cap2 = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P01-OP'),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p01b-op', goal_id='G1', worktree_id=self.wt_id,
        )
        self.assertEqual(cap2['status'], 'CAPTURED', f'cap2 failed: {cap2}')
        r_op = activate_captured_proposal(
            self.coord, 'proj-rc2', cap2['proposal']['proposal_id'],
            workspace=str(self.repo), authorization=auth, operator_override=True,
        )
        self.assertEqual(r_op['status'], 'ACTIVATED', f'operator_override failed: {r_op}')

    # ── P0-4: Single-transaction atomic owner transfer (zero READY window) ───

    def test_p04_atomic_owner_transfer_without_ready_window(self):
        register_coord_task(
            self.coord, 'proj-rc2', 'T-P04', goal_id='G1',
            worktree_id=self.wt_id, write_paths=['src/lib.rs'],
        )
        pre = claim_coord_task(
            self.coord, 'proj-rc2', 'T-P04',
            owner_agent='chief', owner_session='ses-chief-1',
            worktree_id=self.wt_id, write_paths=['src/lib.rs'],
        )
        self.assertEqual(pre['status'], 'CLAIMED')
        self.assertEqual(pre['owner_epoch'], 1)

        bad_from = transfer_coord_task_owner(
            self.coord, 'proj-rc2', 'T-P04',
            from_session='ses-chief-2', expected_epoch=1,
            to_agent='builder', to_session='ses-builder-1',
        )
        self.assertEqual(bad_from['status'], 'EPOCH_OR_OWNER_MISMATCH')

        bad_ep = transfer_coord_task_owner(
            self.coord, 'proj-rc2', 'T-P04',
            from_session='ses-chief-1', expected_epoch=99,
            to_agent='builder', to_session='ses-builder-1',
        )
        self.assertEqual(bad_ep['status'], 'EPOCH_OR_OWNER_MISMATCH')

        tr = transfer_coord_task_owner(
            self.coord, 'proj-rc2', 'T-P04',
            from_session='ses-chief-1', expected_epoch=1,
            to_agent='builder', to_session='ses-builder-1',
        )
        self.assertEqual(tr['status'], 'TRANSFERRED')
        self.assertEqual(tr['owner_epoch'], 2)
        self.assertEqual(tr['owner_session'], 'ses-builder-1')
        self.assertEqual(tr['owner_agent'], 'builder')
        self.assertEqual(tr['state'], 'CLAIMED')

        con = connect(self.coord, readonly=True)
        try:
            active = con.execute(
                "SELECT owner_session, owner_agent FROM write_intents WHERE project_id=? AND task_id=? AND status='ACTIVE'",
                ('proj-rc2', 'T-P04'),
            ).fetchall()
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]['owner_session'], 'ses-builder-1')
            self.assertEqual(active[0]['owner_agent'], 'builder')
        finally:
            con.close()

        rep = transfer_coord_task_owner(
            self.coord, 'proj-rc2', 'T-P04',
            from_session='ses-chief-1', expected_epoch=1,
            to_agent='builder', to_session='ses-builder-1',
        )
        self.assertEqual(rep['status'], 'IDEMPOTENT_REPLAY')
        self.assertEqual(rep['owner_epoch'], 2)

    # ── P1-1: Structured benchmark JSON & verified independent reviewer ──────

    def test_p11_rejects_prose_benchmark_and_unverified_conservative_review(self):
        (self.repo / 'prose_bench.txt').write_text(
            'p99 latency 0.92us within 10ms budget benchmark ok\n', encoding='utf-8',
        )
        (self.repo / 'bad_sha_bench.json').write_text(json.dumps({
            'command': 'python3 bench.py',
            'exit_code': 0,
            'samples': 5,
            'commit_sha': '0000000000000000000000000000000000000000',
            'metrics': {'p99_ms': 1.2},
        }), encoding='utf-8')
        (self.repo / 'failed_bench.json').write_text(json.dumps({
            'command': 'python3 bench.py',
            'exit_code': 1,
            'samples': 5,
            'commit_sha': self.commit_sha,
            'metrics': {'p99_ms': 1.2},
        }), encoding='utf-8')

        auth, pfile = _make_policy_fixture(
            self.tmp / 'pol_p11', self.repo, project_id='proj-rc2', worktree_id=self.wt_id,
            policy_id='pol-p11', autonomy='autonomous', risk_appetite='conservative',
            arch_priority='performance', allowed_goals=('G1',),
        )
        activate_decision_policy(self.coord, 'proj-rc2', pfile, authorization=auth, workspace=str(self.repo))
        self._seed_dispatch_and_review(dispatch_id='disp-p11', review_id='rev-p11', participants=['ses-de-1'])

        # 1. Free-text prose_bench.txt -> REJECTED
        cap_prose = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P11-PROSE', evidence_refs=['review:rev-p11', 'file:prose_bench.txt']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p11', goal_id='G1', worktree_id=self.wt_id,
        )
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', cap_prose['proposal']['proposal_id'],
                workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
            )

        # 2. JSON with non-existent commit_sha -> REJECTED
        self._seed_dispatch_and_review(dispatch_id='disp-p11-sha', review_id='rev-p11', participants=['ses-de-1'])
        cap_sha = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P11-SHA', evidence_refs=['review:rev-p11', 'file:bad_sha_bench.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p11-sha', goal_id='G1', worktree_id=self.wt_id,
        )
        self.assertEqual(cap_sha['status'], 'CAPTURED', f'cap_sha failed: {cap_sha}')
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', cap_sha['proposal']['proposal_id'],
                workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
            )

        # 3. JSON with exit_code != 0 -> REJECTED
        self._seed_dispatch_and_review(dispatch_id='disp-p11-fail', review_id='rev-p11', participants=['ses-de-1'])
        cap_fail = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P11-FAIL', evidence_refs=['review:rev-p11', 'file:failed_bench.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p11-fail', goal_id='G1', worktree_id=self.wt_id,
        )
        self.assertEqual(cap_fail['status'], 'CAPTURED', f'cap_fail failed: {cap_fail}')
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', cap_fail['proposal']['proposal_id'],
                workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
            )

        # 4. Valid structured bench.json BUT conservative review has NO verified independent reviewer -> REJECTED
        self._seed_dispatch_and_review(dispatch_id='disp-p11-norev', review_id='rev-p11', participants=['ses-de-1'])
        cap_norev = capture_decision_proposal(
            self.coord, 'proj-rc2',
            raw_output=_proposal_text('D-P11-NOREV', evidence_refs=['review:rev-p11', 'file:bench.json']),
            parent_session_id='ses-chief-1', decider_session='ses-de-1',
            dispatch_id='disp-p11-norev', goal_id='G1', worktree_id=self.wt_id,
        )
        self.assertEqual(cap_norev['status'], 'CAPTURED', f'cap_norev failed: {cap_norev}')
        with self.assertRaisesRegex(ValueError, 'POLICY_BEHAVIORAL_EVIDENCE_MISSING'):
            activate_captured_proposal(
                self.coord, 'proj-rc2', cap_norev['proposal']['proposal_id'],
                workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
            )

        # 5. Add VERIFIED independent challenger reviewer to review_requests -> ACTIVATED
        con = connect(self.coord, readonly=False)
        try:
            con.execute(
                "UPDATE review_requests SET participants_json=?, child_sessions_json=?, claimed_by=?, status='COMPLETED' "
                "WHERE project_id=? AND review_id=?",
                (json.dumps(['ses-de-1', 'ses-challenger-1']), json.dumps(['ses-challenger-1']),
                 'ses-challenger-1', 'proj-rc2', 'rev-p11'),
            )
            con.commit()
        finally:
            con.close()
        res_pass = activate_captured_proposal(
            self.coord, 'proj-rc2', cap_norev['proposal']['proposal_id'],
            workspace=str(self.repo), authorization=auth, submitter_session='ses-chief-1',
        )
        self.assertEqual(res_pass['status'], 'ACTIVATED', f'expected ACTIVATED with challenger review, got {res_pass}')

    # ── P1/P2: Launcher TT_LAUNCH_ID isolation & WezTerm Layout Executor ─────

    def test_p12_launcher_ignores_foreign_launch_id_and_matches_own_launch_id(self):
        local_root = self.tmp / 'launch_local'
        local_root.mkdir(mode=0o700)
        setup_bootstrap(str(local_root), workspace=str(self.repo), project_id='proj-launch', apply=True)

        bad_host = self.tmp / 'fake_opencode_wrong_id.py'
        bad_host.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, pathlib, sys\n'
            'st = pathlib.Path(os.environ["TT_STATE_HOME"])\n'
            'with (st / "events.jsonl").open("a", encoding="utf-8") as f:\n'
            '    f.write(json.dumps({"kind": "loaded", "launchId": "wrong-other-chief", "coordEnabled": True}) + "\\n")\n'
            'sys.exit(0)\n',
            encoding='utf-8',
        )
        os.chmod(bad_host, 0o755)
        res_wrong = launch_session(
            str(local_root), workspace=str(self.repo), project_id='proj-launch',
            cli_path=str(bad_host), handshake_timeout=2.0,
        )
        self.assertEqual(res_wrong['status'], 'BLOCKED', f'must reject foreign launchId! got {res_wrong}')
        self.assertEqual(res_wrong['code'], 'HOST_EXITED_BEFORE_HANDSHAKE')
        self.assertTrue(res_wrong['launch_id'].startswith('launch-'))

        good_host = self.tmp / 'fake_opencode_good_id.py'
        good_host.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, pathlib, sys, time\n'
            'st = pathlib.Path(os.environ["TT_STATE_HOME"])\n'
            'with (st / "events.jsonl").open("a", encoding="utf-8") as f:\n'
            '    f.write(json.dumps({"kind": "loaded", "launchId": os.environ["TT_LAUNCH_ID"], "coordEnabled": True}) + "\\n")\n'
            'time.sleep(0.15)\n'
            'sys.exit(0)\n',
            encoding='utf-8',
        )
        os.chmod(good_host, 0o755)
        res_good = launch_session(
            str(local_root), workspace=str(self.repo), project_id='proj-launch',
            cli_path=str(good_host), handshake_timeout=3.0,
        )
        self.assertIn(res_good['status'], ('LAUNCHED', 'EXITED'), f'got {res_good}')
        self.assertTrue(res_good['launched'])
        self.assertTrue(res_good['handshake']['ok'])
        self.assertEqual(res_good['handshake']['launch_id'], res_good['launch_id'])

    def test_p12_wezterm_layout_executor_runs_split_pane_and_falls_back_cleanly(self):
        fake_wez = self.tmp / 'fake-wezterm'
        fake_wez.write_text('#!/bin/sh\necho "wezterm 20260101"\n', encoding='utf-8')
        os.chmod(fake_wez, 0o755)

        plan = plan_workbench_layout(
            'single', project_id='proj-rc2', workspace_cwd=self.repo,
            coord_home=self.coord, tt_path=TT, cli_path=str(fake_wez),
            root_pane_id='0',
        )
        self.assertEqual(plan['status'], 'LAYOUT_PLAN_READY')

        calls = []

        def fake_runner(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout=f'{100 + len(calls)}\n', stderr='')

        ex = execute_workbench_layout(plan, runner=fake_runner)
        self.assertEqual(ex['status'], 'EXECUTED')
        self.assertTrue(ex['executed'])
        self.assertEqual(len(ex['created_panes']), 2)
        self.assertEqual([p['pane_id'] for p in ex['created_panes']], ['101', '102'])
        for argv in calls:
            self.assertNotIn('send-text', argv)
            self.assertIn('--pane-id', argv)

        fb_plan = plan_workbench_layout(
            'single', project_id='proj-rc2', workspace_cwd=self.repo,
            coord_home=self.coord, tt_path=TT, cli_path='/nonexistent/wezterm-missing',
        )
        self.assertEqual(fb_plan['status'], 'FALLBACK_TERMINAL_PLAN')
        ex_fb = execute_workbench_layout(fb_plan, runner=fake_runner)
        self.assertEqual(ex_fb['status'], 'FALLBACK_TERMINAL_PLAN')
        self.assertFalse(ex_fb['executed'])


if __name__ == '__main__':
    unittest.main()
