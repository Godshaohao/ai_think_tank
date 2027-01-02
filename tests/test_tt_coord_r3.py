"""Offline multi-process tests for Batch B: R3 task claim/DAG/conflict & G3 decision authority."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TT = REPO_ROOT / 'tools' / 'tt'


class TestCoordR3AndG3(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.coord = self.base / 'coord'
        self.env = dict(
            os.environ,
            TT_COORD_HOME=str(self.coord),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM='1',
        )
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# repo\n', encoding='utf-8')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=self.repo, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=self.repo, env=self.env)
        self.cli('init')
        reg = self.cli('register-project', '--root', str(self.repo), '--project-id', 'proj-r3')
        self.wt1 = reg['worktree_id']

    def cli(self, *args, expect_code=0):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_4_process_atomic_claim_and_receipt_idempotency(self):
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'T1',
                 '--worktree-id', self.wt1, '--write-path', 'src/parser.rs')
        go = self.base / 'claim.go'
        code = (
            "import pathlib, subprocess, sys, time\n"
            "go = pathlib.Path(sys.argv[1])\n"
            "while not go.exists(): time.sleep(0.005)\n"
            "r = subprocess.run([sys.executable, '-B', sys.argv[2], 'coord', *sys.argv[3:]], capture_output=True, text=True)\n"
            "sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, '-B', '-c', code, str(go), str(TT),
                 'coord-task', 'claim', '--project', 'proj-r3', '--task', 'T1',
                 '--owner-agent', 'builder', '--owner-session', f'ses_{i}',
                 '--claim-receipt-id', f'rcpt-{i}'],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for i in range(4)
        ]
        time.sleep(0.15)
        go.write_text('go\n')
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, f'out={out} err={err}')
            outs.append(json.loads(out))

        winners = [o for o in outs if o['status'] == 'CLAIMED']
        losers = [o for o in outs if o['status'] == 'ALREADY_CLAIMED']
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)

        # Idempotent lost-response reuse with same receipt_id and session
        w = winners[0]
        replay = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'T1',
                          '--owner-agent', 'builder', '--owner-session', w['owner_session'],
                          '--claim-receipt-id', w['claim_receipt_id'])
        self.assertEqual(replay['status'], 'ALREADY_CLAIMED_BY_RECEIPT')
        self.assertEqual(replay['owner_epoch'], w['owner_epoch'])

    def test_shared_worktree_conflict_vs_disjoint_and_separate_worktree(self):
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'TA',
                 '--worktree-id', self.wt1, '--write-path', 'src/lib')
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'TB_OVERLAP',
                 '--worktree-id', self.wt1, '--write-path', 'src/lib/parser.rs')
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'TC_DISJOINT',
                 '--worktree-id', self.wt1, '--write-path', 'docs/spec.md')
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'TD_OTHER_WT',
                 '--worktree-id', 'wt-isolated-2', '--write-path', 'src/lib/parser.rs')

        ca = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'TA',
                      '--owner-agent', 'builder', '--owner-session', 'sA')
        self.assertEqual(ca['status'], 'CLAIMED')

        # Overlapping path in SAME worktree -> SHARED_WORKTREE_CONFLICT
        cb = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'TB_OVERLAP',
                      '--owner-agent', 'builder', '--owner-session', 'sB', expect_code=2)
        self.assertEqual(cb['status'], 'SHARED_WORKTREE_CONFLICT')

        # Disjoint path in SAME worktree -> ALLOWED
        cc = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'TC_DISJOINT',
                      '--owner-agent', 'builder', '--owner-session', 'sC')
        self.assertEqual(cc['status'], 'CLAIMED')

        # Same path in DIFFERENT worktree -> ALLOWED
        cd = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'TD_OTHER_WT',
                      '--owner-agent', 'builder', '--owner-session', 'sD')
        self.assertEqual(cd['status'], 'CLAIMED')

        # Advisory write intent detects overlap
        intent = self.cli('coord-task', 'intent', '--project', 'proj-r3', '--task', 'TX_ADV',
                          '--worktree-id', self.wt1, '--owner-agent', 'builder', '--owner-session', 'sX',
                          '--write-path', 'src/lib/mod.rs')
        self.assertEqual(intent['status'], 'CONFLICT_ADVISORY')
        self.assertTrue(intent['conflicts'])

    def test_dag_unlock_verification_ref_and_lease_expiry_no_auto_takeover(self):
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'T1')
        r2 = self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'T2', '--depends-on', 'T1')
        self.assertEqual(r2['state'], 'PROPOSED')
        # Missing dependency rejected
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'T3', '--depends-on', 'NOPE', expect_code=2)
        # Self dependency rejected
        self.cli('coord-task', 'register', '--project', 'proj-r3', '--task', 'T4', '--depends-on', 'T4', expect_code=2)
        # Cannot claim PROPOSED task
        self.assertEqual(
            self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'T2',
                     '--owner-agent', 'builder', '--owner-session', 's2')['status'],
            'NOT_READY',
        )

        c1 = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'T1',
                      '--owner-agent', 'builder', '--owner-session', 's1', '--lease-seconds', '1')
        # Force lease into the past and verify NO automatic takeover
        con = sqlite3.connect(str(self.coord / 'coord.sqlite'))
        con.execute("UPDATE coord_tasks SET lease_expires_at='2020-01-01T00:00:00+00:00' WHERE task_id='T1'")
        con.commit()
        con.close()
        exp = self.cli('coord-task', 'claim', '--project', 'proj-r3', '--task', 'T1',
                       '--owner-agent', 'builder', '--owner-session', 's_steal')
        self.assertEqual(exp['status'], 'RECONCILE_REQUIRED')
        self.assertTrue(exp['lease_expired'])

        ep = c1['owner_epoch']
        self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                 '--next-state', 'WORKING', '--owner-epoch', str(ep), '--owner-session', 's1')
        self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                 '--next-state', 'SUBMITTED', '--owner-epoch', str(ep), '--owner-session', 's1')
        self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                 '--next-state', 'VERIFYING', '--owner-epoch', str(ep), '--owner-session', 's1')
        # DONE without verification_ref or with unbacked fake string rejected
        self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                 '--next-state', 'DONE', '--owner-epoch', str(ep), '--owner-session', 's1', expect_code=2)
        self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                 '--next-state', 'DONE', '--owner-epoch', str(ep), '--owner-session', 's1',
                 '--verification-ref', 'verify:ac-1:pass', expect_code=2)
        from _trusted_fixtures import make_verifier_receipt
        vref, vauth = make_verifier_receipt(
            self.base, workspace=self.repo, project_id='proj-r3', task_id='T1', owner_epoch=ep,
        )
        done = self.cli('coord-task', 'transition', '--project', 'proj-r3', '--task', 'T1',
                        '--next-state', 'DONE', '--owner-epoch', str(ep), '--owner-session', 's1',
                        '--verification-ref', vref, '--authorization', vauth)
        self.assertEqual(done['unlocked_tasks'], ['T2'])

    def test_g3_decision_refs_read_only_projection_and_doc_alignment(self):
        # APPROVED decision without trusted authorization rejected (anti-forgery A2)
        self.cli('decision-ref', 'project', '--project', 'proj-r3', '--decision-id', 'D1',
                 '--scope-level', 'project', '--scope-ref', 'proj-r3', '--revision', '1',
                 '--status', 'APPROVED', '--content-sha256', 'aaa',
                 '--authority-path', '/srv/records/D1.json', expect_code=2)

        from _trusted_fixtures import make_trusted_approval
        auth1, rec1, _ = make_trusted_approval(
            self.base, self.repo, project_id='proj-r3', goal_id=None,
            decision_id='D1', decision_text='Keep SQLite WAL local', version=1,
            approval_ref='operator:op-1',
        )
        ok = self.cli('decision-ref', 'project', '--project', 'proj-r3', '--decision-id', 'D1',
                      '--scope-level', 'project', '--scope-ref', 'proj-r3', '--revision', '1',
                      '--status', 'APPROVED', '--approval-ref', 'operator:op-1',
                      '--content-sha256', 'ignored-verified-from-file', '--authority-path', rec1,
                      '--authorization', auth1)
        self.assertEqual(ok['status'], 'PROJECTED')
        self.assertEqual(ok['trust_status'], 'VERIFIED_HUMAN')
        self.assertEqual(ok['authority'], 'reference_only')

        # Identical replay is UNCHANGED
        rep = self.cli('decision-ref', 'project', '--project', 'proj-r3', '--decision-id', 'D1',
                       '--scope-level', 'project', '--scope-ref', 'proj-r3', '--revision', '1',
                       '--status', 'APPROVED', '--approval-ref', 'operator:op-1',
                       '--content-sha256', 'ignored-verified-from-file', '--authority-path', rec1,
                       '--authorization', auth1)
        self.assertEqual(rep['status'], 'UNCHANGED')

        # Same (decision_id, revision) with different approved receipt content -> DECISION_CONFLICT
        auth_b, rec_b, _ = make_trusted_approval(
            self.base / 'alt', self.repo, project_id='proj-r3', goal_id=None,
            decision_id='D1', decision_text='Different content for rev 1', version=1,
            approval_ref='operator:op-2',
        )
        conf = self.cli('decision-ref', 'project', '--project', 'proj-r3', '--decision-id', 'D1',
                        '--scope-level', 'project', '--scope-ref', 'proj-r3', '--revision', '1',
                        '--status', 'APPROVED', '--approval-ref', 'operator:op-2',
                        '--content-sha256', 'bbb', '--authority-path', rec_b,
                        '--authorization', auth_b, expect_code=2)
        self.assertEqual(conf['status'], 'DECISION_CONFLICT')

        # Verify G3 / v1.6 authority wording alignment across agent/skill/AGENTS docs
        de = (REPO_ROOT / '.opencode/agents/decision-expert.md').read_text(encoding='utf-8')
        ch = (REPO_ROOT / '.opencode/agents/chief.md').read_text(encoding='utf-8')
        ag = (REPO_ROOT / 'AGENTS.md').read_text(encoding='utf-8')
        da = (REPO_ROOT / '.opencode/skills/decision-analysis/SKILL.md').read_text(encoding='utf-8')
        self.assertIn('POLICY_AUTHORIZED', de)
        self.assertIn('不得使用户保留事项生效', de)
        self.assertIn('不得伪造 `VERIFIED_HUMAN`', de)
        self.assertIn('POLICY_AUTHORIZED', ch)
        self.assertIn('保留纠正与最终权威', ch)
        self.assertIn('POLICY_AUTHORIZED', ag)
        self.assertIn('伪造 `VERIFIED_HUMAN`', ag)
        self.assertIn('POLICY_AUTHORIZED', da)
        self.assertIn('不伪造 `VERIFIED_HUMAN`', da)


if __name__ == '__main__':
    unittest.main(verbosity=2)
