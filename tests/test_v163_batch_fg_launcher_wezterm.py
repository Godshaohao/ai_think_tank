"""v1.6.3 Batch F & G: P1 opt-in `tt start --launch` (LAUNCH-01..07) & P2 WezTerm workbench layout adapter."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tt_config.setup import launch_session, setup_bootstrap, start_plan  # noqa: E402
from tt_terminal.wezterm_adapter import plan_workbench_layout  # noqa: E402

TT = str(REPO_ROOT / 'tools' / 'tt')


def _git_init(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@example.com'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Test'], check=True)
    (repo / 'README.md').write_text('demo\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'init'], check=True)


def _write_fake_host(path: Path, *, emit_loaded=True, coord_enabled=True, emit_verified=False, exit_code=0, sleep_s=0.15):
    script = f"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
if '--version' in sys.argv:
    print('opencode 2.5.0')
    sys.exit(0)
state_home = os.environ.get('TT_STATE_HOME', '')
if {emit_loaded!r} and state_home:
    ev_dir = Path(state_home) / 'runtime-v2'
    ev_dir.mkdir(parents=True, exist_ok=True)
    with (ev_dir / 'events.jsonl').open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({{'kind': 'loaded', 'launchId': os.environ.get('TT_LAUNCH_ID'), 'coordEnabled': {coord_enabled!r}, 'edaPreserved': os.environ.get('LM_LICENSE_FILE')}}) + '\\n')
        if {emit_verified!r}:
            fh.write(json.dumps({{'kind': 'identity_resolved', 'role': 'chief', 'status': 'VERIFIED'}}) + '\\n')
time.sleep({sleep_s!r})
sys.exit({exit_code!r})
"""
    path.write_text(script, encoding='utf-8')
    os.chmod(path, 0o700)
    return str(path)


class TestV163BatchFGLauncherAndWezterm(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='tt-v163-fg-'))
        os.chmod(self.tmp, 0o700)
        self.local_root = self.tmp / 'local'
        self.local_root.mkdir(mode=0o700)
        # Include spaces in workspace path to verify LAUNCH-04 safe argv/env!
        self.repo = self.tmp / 'my biz repo'
        _git_init(self.repo)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_launch01_plan_only_default_zero_side_effects(self):
        plan = setup_bootstrap(str(self.local_root), workspace=str(self.repo), project_id='proj-fg', apply=False)
        self.assertEqual(plan['applied'], False)
        self.assertFalse(Path(plan['layout']['coord']).exists(), 'setup --plan must perform zero filesystem writes')

        sp = start_plan(str(self.local_root), workspace=str(self.repo), project_id='proj-fg')
        self.assertTrue(sp['plan_only'])
        self.assertEqual(sp['formal_goal_v2'], False)
        self.assertIn('TT_COORD_HOME', sp['env_exports'])

    def test_launch02_03_04_05_06_preflight_handshake_spaces_eda_env_and_safety(self):
        setup_bootstrap(str(self.local_root), workspace=str(self.repo), project_id='proj-fg', apply=True)

        # LAUNCH-03a: Unsafe 0755 runtime dir -> BLOCKED (never launches unprotected host!)
        rt_dir = Path(start_plan(str(self.local_root), workspace=str(self.repo), project_id='proj-fg')['layout']['runtime'])
        os.chmod(rt_dir, 0o755)
        fake_ok = _write_fake_host(self.tmp / 'fake-opencode-ok', emit_loaded=True, coord_enabled=True, emit_verified=True)
        bad_mode = launch_session(
            str(self.local_root), workspace=str(self.repo), project_id='proj-fg',
            cli_path=fake_ok, handshake_timeout=3.0,
        )
        self.assertEqual(bad_mode['status'], 'BLOCKED')
        self.assertEqual(bad_mode['code'], 'PREFLIGHT_DIR_UNSAFE_MODE')
        self.assertFalse(bad_mode['launched'])
        os.chmod(rt_dir, 0o700)

        # LAUNCH-03b: Host starts & exits WITHOUT emitting loaded event -> BLOCKED (never fake READY!)
        fake_no_load = _write_fake_host(self.tmp / 'fake-opencode-noload', emit_loaded=False, sleep_s=0.05)
        no_hs = launch_session(
            str(self.local_root), workspace=str(self.repo), project_id='proj-fg',
            cli_path=fake_no_load, handshake_timeout=2.0,
        )
        self.assertEqual(no_hs['status'], 'BLOCKED')
        self.assertEqual(no_hs['code'], 'HOST_EXITED_BEFORE_HANDSHAKE')
        self.assertFalse(no_hs['launched'])

        # LAUNCH-03c: Host emits loaded with coordEnabled=False -> BLOCKED (HANDSHAKE_COORD_DISABLED)
        fake_no_coord = _write_fake_host(self.tmp / 'fake-opencode-nocoord', emit_loaded=True, coord_enabled=False, sleep_s=0.05)
        no_c = launch_session(
            str(self.local_root), workspace=str(self.repo), project_id='proj-fg',
            cli_path=fake_no_coord, handshake_timeout=2.0,
        )
        self.assertEqual(no_c['status'], 'BLOCKED')
        self.assertEqual(no_c['code'], 'HANDSHAKE_COORD_DISABLED')

        # LAUNCH-02 / 04 / 05 / 06: Valid launch with spaces in workspace + preserved EDA env + real handshake!
        eda_env = {**os.environ, 'LM_LICENSE_FILE': '27000@eda-lic-server'}
        ok = launch_session(
            str(self.local_root), workspace=str(self.repo), project_id='proj-fg',
            cli_path=fake_ok, handshake_timeout=5.0, wait_for_exit=True, env=eda_env,
            layout='single', _wezterm_cli='/nonexistent/wezterm-missing',
        )
        self.assertEqual(ok['status'], 'EXITED', ok)
        self.assertTrue(ok['launched'])
        self.assertEqual(ok['child_exit_code'], 0)
        self.assertEqual(ok['handshake']['code'], 'HANDSHAKE_OK')
        self.assertEqual(ok['handshake']['identity_state'], 'VERIFIED')
        self.assertEqual(ok['handshake']['loaded_event']['edaPreserved'], '27000@eda-lic-server')
        self.assertEqual(ok['execution_surface'], 'ordinary_conversation_chief')
        self.assertFalse(ok['formal_goal_v2'], 'Ordinary launcher must never fabricate Goal V2 activation')
        self.assertIsNotNone(ok['policy_notice'], 'Launcher must not auto-activate policy; report human required')
        # P2 graceful fallback when wezterm CLI is unavailable
        self.assertEqual(ok['layout_plan']['status'], 'FALLBACK_TERMINAL_PLAN')
        self.assertTrue(ok['layout_plan']['zero_llm_monitor'])
        self.assertTrue(ok['layout_plan']['no_send_text_injection'])

    def test_p2_wezterm_layouts_explicit_pane_id_and_worktree_isolation(self):
        # Create fake wezterm binary that reports version and `--format` support
        fake_wt = self.tmp / 'fake-wezterm'
        fake_wt.write_text(
            "#!/usr/bin/env python3\nimport sys\n"
            "if '--version' in sys.argv: print('wezterm 20230712-072601-f4abf8fd')\n"
            "elif '--help' in sys.argv: print('--format json')\n",
            encoding='utf-8',
        )
        os.chmod(fake_wt, 0o700)

        coord_dir = self.tmp / 'coord-p2'
        coord_dir.mkdir(mode=0o700)

        # Single layout with explicit --pane-id 42
        single = plan_workbench_layout(
            'single', project_id='proj-p2', coord_home=str(coord_dir),
            workspace_cwd=str(self.repo), tt_path=TT, root_pane_id=42, cli_path=str(fake_wt),
        )
        self.assertEqual(single['status'], 'LAYOUT_PLAN_READY')
        mon_step = [s for s in single['steps'] if s['role'] == 'monitor_panel'][0]
        self.assertTrue(mon_step['read_only'])
        self.assertTrue(mon_step['zero_llm'])
        self.assertIn('--pane-id', mon_step['argv'])
        self.assertIn('42', mon_step['argv'])
        self.assertNotIn('send-text', ' '.join(mon_step['argv']))

        # Dual layout refuses sharing single worktree!
        dual_bad = plan_workbench_layout(
            'dual', project_id='proj-p2', coord_home=str(coord_dir),
            workspace_cwd=str(self.repo), tt_path=TT,
            worktree_cwds=[str(self.repo), str(self.repo)], cli_path=str(fake_wt),
        )
        self.assertEqual(dual_bad['status'], 'BLOCKED_DUPLICATE_WORKTREE_PATHS')

        # Dual layout with 2 distinct worktrees succeeds cleanly
        wt2 = self.tmp / 'wt 2'
        wt2.mkdir(mode=0o700)
        dual_ok = plan_workbench_layout(
            'dual', project_id='proj-p2', coord_home=str(coord_dir),
            workspace_cwd=str(self.repo), tt_path=TT,
            worktree_cwds=[str(self.repo), str(wt2)], root_pane_id=7, cli_path=str(fake_wt),
        )
        self.assertEqual(dual_ok['status'], 'LAYOUT_PLAN_READY')
        self.assertEqual(len(dual_ok['steps']), 3)  # 2 chiefs + 1 zero-LLM monitor


if __name__ == '__main__':
    unittest.main()
