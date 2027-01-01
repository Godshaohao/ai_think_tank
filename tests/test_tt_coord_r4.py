"""Offline multi-process tests for Batch D: R4 SQLite Mailbox, MCP stdio server, G2 objections, G4 decision sync."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'


class TestCoordR4MailboxMcp(unittest.TestCase):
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
        self.repo_a = self._make_repo('repo-a')
        self.repo_b = self._make_repo('repo-b')
        self.cli('init')
        self.cli('register-project', '--root', str(self.repo_a), '--project-id', 'proj-a')
        self.cli('register-project', '--root', str(self.repo_b), '--project-id', 'proj-b')
        for cid in ('chief_a', 'chief_b', 'chief_c', 'chief_d'):
            self.cli('agent', 'register', '--project', 'proj-a', '--instance-id', cid, '--role', 'chief')
        self.cli('agent', 'register', '--project', 'proj-a', '--instance-id', 'arch_1', '--role', 'system-architect')
        self.cli('agent', 'register', '--project', 'proj-b', '--instance-id', 'chief_other', '--role', 'chief')

    def _make_repo(self, name):
        r = self.base / name
        r.mkdir()
        (r / 'README.md').write_text(f'# {name}\n', encoding='utf-8')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=r, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=r, env=self.env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=r, env=self.env)
        return r

    def cli(self, *args, expect_code=0):
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', *args],
            cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(p.returncode, expect_code, f'cmd={args}\nstdout={p.stdout}\nstderr={p.stderr}')
        return json.loads(p.stdout)

    def test_mailbox_targeted_idempotent_ack_and_anti_spoof(self):
        s1 = self.cli(
            'mail', 'send', '--project', 'proj-a', '--sender', 'chief_a', '--sender-role', 'chief',
            '--to', 'chief_b', '--kind', 'TASK_REQUEST', '--subject', 'Review parser contract',
            '--body', json.dumps({'spec': 'docs/P1.md'}), '--message-id', 'm-1',
        )
        self.assertEqual(s1['status'], 'SENT')

        # Idempotent replay returns IDEMPOTENT_REPLAY
        s_rep = self.cli(
            'mail', 'send', '--project', 'proj-a', '--sender', 'chief_a', '--sender-role', 'chief',
            '--to', 'chief_b', '--kind', 'TASK_REQUEST', '--subject', 'Review parser contract',
            '--body', json.dumps({'spec': 'docs/P1.md'}), '--message-id', 'm-1',
        )
        self.assertEqual(s_rep['status'], 'IDEMPOTENT_REPLAY')

        # Same message_id with mutated payload -> MESSAGE_ID_CONFLICT (immutable)
        s_conf = self.cli(
            'mail', 'send', '--project', 'proj-a', '--sender', 'chief_a', '--sender-role', 'chief',
            '--to', 'chief_b', '--kind', 'TASK_REQUEST', '--subject', 'TAMPERED',
            '--body', json.dumps({'spec': 'docs/P2.md'}), '--message-id', 'm-1',
        )
        self.assertEqual(s_conf['status'], 'MESSAGE_ID_CONFLICT')

        # Targeted only: chief_c and proj-b chief_other receive NOTHING
        self.assertEqual(self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_c')['messages'], [])
        self.assertEqual(self.cli('mail', 'inbox', '--project', 'proj-b', '--recipient', 'chief_other')['messages'], [])

        # chief_b receives and ACKs idempotently
        ib = self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_b', '--pending-only')
        self.assertEqual(len(ib['messages']), 1)
        self.assertEqual(self.cli('mail', 'ack', '--project', 'proj-a', '--message-id', 'm-1', '--recipient', 'chief_b')['status'], 'ACKED')
        self.assertEqual(self.cli('mail', 'ack', '--project', 'proj-a', '--message-id', 'm-1', '--recipient', 'chief_b')['status'], 'ALREADY_ACKED')
        self.assertEqual(self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_b', '--pending-only')['messages'], [])

        # Normal agent CANNOT forge DECISION_UPDATE via mail send
        forged = self.cli(
            'mail', 'send', '--project', 'proj-a', '--sender', 'chief_a', '--sender-role', 'chief',
            '--to', 'chief_b', '--kind', 'DECISION_UPDATE', '--subject', 'Fake decision',
            '--body', 'approved by me', expect_code=2,
        )
        self.assertIn('FORGED_DECISION_UPDATE', forged['error'])

    def test_g2_objections_user_visible_even_when_deferred(self):
        ob = self.cli(
            'objection', 'raise', '--project', 'proj-a', '--objection-id', 'obj-1',
            '--role', 'system-architect', '--session', 'arch_1',
            '--severity', 'MATERIAL', '--claim', 'Shared worktree overwrite risk',
            '--evidence-ref', 'test:p0r02', '--impact-ref', 'task:T1',
            '--minimal-check', 'Run 2 linked worktree imports concurrently',
            '--notify', 'chief_a',
        )
        self.assertEqual(ob['status'], 'OPEN')
        self.assertEqual(ob['notification_message_id'], 'msg-obj-1')

        # Chief A receives OBJECTION notification
        ib = self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_a', '--kind', 'OBJECTION')
        self.assertEqual(len(ib['messages']), 1)

        # Chief defers objection with reason -> MUST still appear under `review issues --open`
        self.cli(
            'objection', 'respond', '--project', 'proj-a', '--objection-id', 'obj-1',
            '--disposition', 'DEFERRED', '--role', 'chief', '--session', 'chief_a',
            '--reason', 'Waiting for R3 worktree isolation test', '--evidence-ref', 'plan:v2',
        )
        issues = self.cli('review', 'issues', '--project', 'proj-a', '--open')
        self.assertEqual(len(issues['objections']), 1)
        self.assertEqual(issues['objections'][0]['status'], 'DEFERRED')
        self.assertEqual(issues['objections'][0]['claim'], 'Shared worktree overwrite risk')

        # Once ACCEPTED, no longer in --open
        self.cli(
            'objection', 'respond', '--project', 'proj-a', '--objection-id', 'obj-1',
            '--disposition', 'ACCEPTED', '--role', 'chief', '--session', 'chief_a',
            '--reason', 'Fixed in schema v2',
        )
        self.assertEqual(self.cli('review', 'issues', '--project', 'proj-a', '--open')['objections'], [])

    def test_g4_human_correction_sync_across_chiefs_and_supersedes(self):
        from tests._trusted_fixtures import make_trusted_approval
        rdir = self.base / 'rr_records_proj_a'
        adir = self.base / 'rr_approvals_proj_a'
        auth1, d1, _ = make_trusted_approval(
            self.base, self.repo_a, project_id='proj-a', goal_id=None,
            decision_id='D-mem-v1', decision_text='Legacy memory note',
            version=1, review_id='R-1', approval_ref='operator:apr-1',
            records_dir=rdir, approval_dir=adir,
        )
        # Approve D-mem-v2 superseding D-mem-v1 in the same project scope (via real review_records API)
        auth2, d2, _ = make_trusted_approval(
            self.base, self.repo_a, project_id='proj-a', goal_id=None,
            decision_id='D-mem-v2', decision_text='Do NOT enforce memory admission quotas',
            version=1, supersedes='D-mem-v1', review_id='R-2', approval_ref='operator:apr-2',
            records_dir=rdir, approval_dir=adir,
        )

        r1 = self.cli('decision-ref', 'sync', '--project', 'proj-a', '--scope-level', 'project',
                      '--approval-file', str(d1), '--authorization', auth1)
        self.assertEqual(r1['status'], 'PROJECTED')
        r2 = self.cli('decision-ref', 'sync', '--project', 'proj-a', '--scope-level', 'project',
                      '--approval-file', str(d2), '--authorization', auth2)
        self.assertEqual(r2['status'], 'PROJECTED')

        # Replay is idempotent (no duplicate messages)
        r2_rep = self.cli('decision-ref', 'sync', '--project', 'proj-a', '--scope-level', 'project',
                          '--approval-file', str(d2), '--authorization', auth2)
        self.assertEqual(r2_rep['status'], 'UNCHANGED')
        self.assertEqual(len(self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_c',
                                      '--kind', 'DECISION_UPDATE')['messages']), 2)

        # D-mem-v1 is now SUPERSEDED, D-mem-v2 is APPROVED
        decs = {d['decision_id']: d['status'] for d in self.cli('decision-ref', 'list', '--project', 'proj-a')['decisions']}
        self.assertEqual(decs['D-mem-v1'], 'SUPERSEDED')
        self.assertEqual(decs['D-mem-v2'], 'APPROVED')

        # Offline Chief C catches up on BOTH DECISION_UPDATEs; proj-b stays isolated
        ib_c = self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_c', '--kind', 'DECISION_UPDATE')
        self.assertEqual(len(ib_c['messages']), 2)
        self.assertEqual(ib_c['messages'][-1]['authority_origin'], 'trusted_human')
        self.assertEqual(self.cli('mail', 'inbox', '--project', 'proj-b', '--recipient', 'chief_other')['messages'], [])

        # Unapproved draft rejected
        draft = adir / 'draft.json'
        draft.write_text(json.dumps({'approved': False, 'decision': {'decision_id': 'D-bad'}}))
        self.cli('decision-ref', 'sync', '--project', 'proj-a', '--approval-file', str(draft),
                 '--authorization', auth1, expect_code=2)

    def test_mcp_stdio_jsonrpc_same_api_and_privilege_boundaries(self):
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
            {
                'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                'params': {
                    'name': 'coord_send',
                    'arguments': {
                        # Caller tries to spoof project_id and sender; server MUST ignore and bind proj-a / arch_1
                        'project_id': 'proj-b', 'sender_instance': 'chief_a',
                        'recipients': ['chief_a'], 'kind': 'OBSERVATION',
                        'subject': 'MCP obs', 'body': {'note': 'found drift'},
                    },
                },
            },
            {
                'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                'params': {
                    'name': 'coord_send',
                    'arguments': {
                        'recipients': ['chief_a'], 'kind': 'DECISION_UPDATE',
                        'subject': 'Forged via MCP', 'body': 'nope',
                    },
                },
            },
            {
                'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                'params': {
                    'name': 'coord_review_request',
                    'arguments': {'scope_key': 'goal:G1', 'evidence_digest': 'ev-mcp', 'mode': 'enforce'},
                },
            },
        ]
        stdin_data = '\n'.join(json.dumps(r) for r in requests) + '\n'
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'coord', 'mcp',
             '--project', 'proj-a', '--actor', 'arch_1', '--role', 'system-architect'],
            input=stdin_data, capture_output=True, text=True, env=self.env, timeout=15,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        resps = {json.loads(ln)['id']: json.loads(ln) for ln in p.stdout.strip().splitlines()}
        self.assertEqual(resps[1]['result']['serverInfo']['name'], 'tt-coord-mcp')
        self.assertGreaterEqual(len(resps[2]['result']['tools']), 10)

        sent = json.loads(resps[3]['result']['content'][0]['text'])
        self.assertEqual(sent['project_id'], 'proj-a')
        self.assertEqual(sent['status'], 'SENT')
        # Verify CLI sees exact same message sent via MCP (single domain API)
        ib = self.cli('mail', 'inbox', '--project', 'proj-a', '--recipient', 'chief_a')
        self.assertEqual(ib['messages'][0]['sender_instance'], 'arch_1')

        # Forged DECISION_UPDATE blocked via MCP
        self.assertTrue(resps[4]['result']['isError'])
        # MCP review request always stays observe/NOT_DISPATCHED even if caller passed mode=enforce
        rev = json.loads(resps[5]['result']['content'][0]['text'])
        self.assertEqual(rev['mode'], 'observe')
        self.assertEqual(rev['request_status'], 'NOT_DISPATCHED')

    def test_v2_to_v3_additive_migration(self):
        v2_dir = self.base / 'coord-v2'
        v2_dir.mkdir(mode=0o700)
        db = v2_dir / 'coord.sqlite'
        con = sqlite3.connect(str(db))
        con.execute('PRAGMA journal_mode=WAL')
        # Load current schema, drop v3 tables, set user_version=2
        ddl = (TOOLS / 'tt_coord' / 'schema.sql').read_text(encoding='utf-8')
        cleaned = '\n'.join(ln for ln in ddl.splitlines() if not ln.strip().startswith('--'))
        for stmt in cleaned.split(';'):
            s = stmt.strip()
            if s and not s.upper().startswith('PRAGMA '):
                con.execute(s)
        for tbl in ('mailbox_recipients', 'mailbox_messages', 'objections', 'context_packs', 'eval_runs',
                    'experiment_candidates', 'experiments', 'decision_outbox', 'recovery_requests'):
            con.execute(f'DROP TABLE IF EXISTS {tbl}')
        con.execute('PRAGMA user_version = 2')
        con.commit()
        con.close()
        v2_env = dict(self.env, TT_COORD_HOME=str(v2_dir))
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', 'migrate'],
                           env=v2_env, capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out['status'], 'MIGRATED')
        self.assertEqual(out['from_version'], 2)
        self.assertEqual(out['schema_version'], 5)
        self.assertTrue(Path(out['backup_path']).is_file())


if __name__ == '__main__':
    unittest.main(verbosity=2)
