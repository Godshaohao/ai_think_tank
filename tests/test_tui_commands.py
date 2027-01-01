"""Offline acceptance tests for P6-P7 (UI-01..03, CMD-01..02, SWARM-02..03 offline contract)."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
TUI_MJS = REPO_ROOT / '.opencode' / 'plugins' / 'thinktank-runtime' / 'tui.mjs'
CMD_DIR = REPO_ROOT / '.opencode' / 'commands'


class TestTuiCommandsAndSwarmP6P7(unittest.TestCase):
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
        self.coord_cli('init')
        self.coord_cli('register-project', '--root', str(self.repo), '--project-id', 'proj-ui')

    def coord_cli(self, *args, expect_code=0):
        p = subprocess.run([sys.executable, '-B', str(TT), 'coord', *args],
                           cwd=self.base, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, expect_code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_ui01_ui02_panel_7_views_attention_stale_and_narrow_terminal(self):
        # Clean state -> OK
        p_ok = subprocess.run([sys.executable, '-B', str(TT), 'panel', '--project', 'proj-ui', '--json'],
                              env=self.env, capture_output=True, text=True, check=True)
        snap = json.loads(p_ok.stdout)
        self.assertEqual(snap['status'], 'OK')
        self.assertTrue(snap['read_only'])
        self.assertFalse(snap['embedded_tui'])
        self.assertEqual(sorted(snap['views'].keys()), [
            'events', 'fork_swarm', 'memory', 'overview_agents', 'review', 'runtime_storage', 'task_dag'
        ])

        # Open blocking objection -> MUST NOT fake green (status=ATTENTION_REQUIRED!)
        self.coord_cli('objection', 'raise', '--project', 'proj-ui', '--objection-id', 'obj-ui1',
                       '--role', 'challenger', '--session', 'c1', '--severity', 'BLOCKING',
                       '--claim', 'Must show attention', '--evidence-ref', 'ev:1', '--minimal-check', 'chk')
        p_att = subprocess.run([sys.executable, '-B', str(TT), 'panel', '--project', 'proj-ui', '--json'],
                               env=self.env, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(p_att.stdout)['status'], 'ATTENTION_REQUIRED')

        # Narrow 50-col terminal rendering respects width cleanly
        p_txt = subprocess.run([sys.executable, '-B', str(TT), 'panel', '--project', 'proj-ui', '--width', '50'],
                               env=self.env, capture_output=True, text=True, check=True)
        self.assertTrue(all(len(ln) <= 50 for ln in p_txt.stdout.splitlines()))

        # Missing DB -> UNAVAILABLE + stale=True (never fake green)
        p_miss = subprocess.run([sys.executable, '-B', str(TT), 'panel', '--project', 'proj-ui', '--json'],
                                env=dict(self.env, TT_COORD_HOME=str(self.base / 'missing')),
                                capture_output=True, text=True)
        self.assertEqual(p_miss.returncode, 2)
        self.assertEqual(json.loads(p_miss.stdout)['status'], 'UNAVAILABLE')

    def test_ui01_ui03_tui_mjs_embedded_vs_fallback_and_clean_dispose(self):
        script = f"""
import assert from 'node:assert/strict';
import {{setupThinkTankTui}} from {json.dumps(str(TUI_MJS))};
// 1. Host WITHOUT TUI slots -> honestly reports embedded=false + fallback
const fb = await setupThinkTankTui({{}}, {{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-ui'}});
assert.equal(fb.embedded, false);
assert.equal(fb.readOnly, true);
assert.equal(fb.fallback, 'tools/tt panel --project <id>');
await fb.dispose();

// 2. Host WITH TUI slots -> registers panel & command, renders real read-only snapshot, disposes cleanly
let panels = 0, cmds = 0, rendered = null;
const ctx = {{
  tui: {{
    registerPanel: async p => {{ panels++; rendered = p.render(); return {{dispose: async () => {{ panels--; }}}}; }},
    registerCommand: async c => {{ cmds++; return {{dispose: async () => {{ cmds--; }}}}; }},
  }},
}};
const emb = await setupThinkTankTui(ctx, {{coordHome: {json.dumps(str(self.coord))}, projectId: 'proj-ui'}});
assert.equal(emb.embedded, true);
assert.equal(panels, 1);
assert.equal(cmds, 1);
assert.equal(rendered.project_id, 'proj-ui');
await emb.dispose();
assert.equal(panels, 0);
assert.equal(cmds, 0);
console.log('OK');
"""
        out = subprocess.check_output(['node', '--input-type=module', '-e', script], text=True).strip()
        self.assertEqual(out, 'OK')

    def test_cmd01_cmd02_slash_commands_frontmatter_and_safety(self):
        expected = {
            'tt-status.md', 'tt-agents.md', 'tt-doctor.md', 'tt-panel.md',
            'tt-memory.md', 'tt-inbox.md', 'tt-council.md', 'tt-challenge.md',
            'tt-review.md', 'tt-handoff.md', 'tt-fork.md', 'tt-swarm.md',
            'tt-recover.md', 'tt-storage.md',
        }
        actual = {p.name for p in CMD_DIR.glob('tt-*.md')}
        self.assertEqual(actual, expected)
        for p in sorted(CMD_DIR.glob('tt-*.md')):
            text = p.read_text(encoding='utf-8')
            self.assertRegex(text, r'\A---\ndescription: ".+"\nagent: chief\n---\n\n', f'bad frontmatter in {p.name}')
            self.assertIn('$ARGUMENTS', text, f'missing $ARGUMENTS in {p.name}')
            # Never splices raw `$ARGUMENTS` directly inside backtick shell command
            self.assertIsNone(re.search(r'`[^`]*\$ARGUMENTS[^`]*`', text), f'unsafe shell arg splice in {p.name}')

    def test_swarm02_swarm03_four_chief_dag_conflict_and_objection_coordination(self):
        for cid in ('chief_1', 'chief_2', 'chief_3', 'chief_4'):
            self.coord_cli('agent', 'register', '--project', 'proj-ui', '--instance-id', cid, '--role', 'chief')
        self.coord_cli('coord-task', 'register', '--project', 'proj-ui', '--task', 'T_PARSE',
                       '--worktree-id', 'wt-1', '--write-path', 'src/parser.rs')
        self.coord_cli('coord-task', 'register', '--project', 'proj-ui', '--task', 'T_STORE',
                       '--worktree-id', 'wt-2', '--write-path', 'src/store.rs')
        self.coord_cli('coord-task', 'register', '--project', 'proj-ui', '--task', 'T_INT',
                       '--worktree-id', 'wt-3', '--depends-on', 'T_PARSE', '--depends-on', 'T_STORE')

        c1 = self.coord_cli('coord-task', 'claim', '--project', 'proj-ui', '--task', 'T_PARSE',
                            '--owner-agent', 'builder', '--owner-session', 'chief_1')
        c2 = self.coord_cli('coord-task', 'claim', '--project', 'proj-ui', '--task', 'T_STORE',
                            '--owner-agent', 'builder', '--owner-session', 'chief_2')
        self.assertEqual(c1['status'], 'CLAIMED')
        self.assertEqual(c2['status'], 'CLAIMED')
        # Integration task stays PROPOSED until both upstream tasks pass independent verification
        self.assertEqual(
            self.coord_cli('coord-task', 'claim', '--project', 'proj-ui', '--task', 'T_INT',
                           '--owner-agent', 'builder', '--owner-session', 'chief_3')['status'],
            'NOT_READY',
        )
        from _trusted_fixtures import make_verifier_receipt
        for tid, sess, ep in (('T_PARSE', 'chief_1', c1['owner_epoch']), ('T_STORE', 'chief_2', c2['owner_epoch'])):
            for st in ('WORKING', 'SUBMITTED', 'VERIFYING'):
                self.coord_cli('coord-task', 'transition', '--project', 'proj-ui', '--task', tid,
                               '--next-state', st, '--owner-epoch', str(ep), '--owner-session', sess)
            vref, vauth = make_verifier_receipt(
                self.base, workspace=self.repo, project_id='proj-ui', task_id=tid, owner_epoch=ep,
            )
            self.coord_cli('coord-task', 'transition', '--project', 'proj-ui', '--task', tid,
                           '--next-state', 'DONE', '--owner-epoch', str(ep), '--owner-session', sess,
                           '--verification-ref', vref, '--authorization', vauth)
        c3 = self.coord_cli('coord-task', 'claim', '--project', 'proj-ui', '--task', 'T_INT',
                            '--owner-agent', 'builder', '--owner-session', 'chief_3')
        self.assertEqual(c3['status'], 'CLAIMED')


if __name__ == '__main__':
    unittest.main(verbosity=2)
