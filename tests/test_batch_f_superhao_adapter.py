"""Batch F Optional Superhao / WezTerm Adapter Tests (MC-F04 offline contract)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'tools'))

from tt_coord.store import init_db, register_agent, register_project  # noqa: E402
from tt_coord.tui_view import build_panel_snapshot  # noqa: E402
from tt_terminal.wezterm_adapter import map_panes_to_project, plan_monitor_pane_spawn, probe_wezterm_cli  # noqa: E402


class TestBatchFSuperhaoAdapter(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        os.chmod(self.tmp, 0o700)
        self.coord = self.tmp / 'coord'
        self.coord.mkdir(mode=0o700)
        init_db(self.coord)
        self.repo = self.tmp / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True)
        subprocess.run(['git', 'config', 'user.email', 't@e.c'], cwd=self.repo, check=True)
        subprocess.run(['git', 'config', 'user.name', 'T'], cwd=self.repo, check=True)
        (self.repo / 'README.md').write_text('# repo\n', encoding='utf-8')
        subprocess.run(['git', 'add', '.'], cwd=self.repo, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=self.repo, check=True)
        self.proj = register_project(self.coord, str(self.repo), project_id='proj-sup')
        register_agent(self.coord, 'proj-sup', 'chief-1', 'chief', worktree_id=self.proj['worktree_id'])

    def tearDown(self):
        self._td.cleanup()

    def test_mc_f04_wezterm_identity_separation_and_safe_spawn_argv(self):
        probe = probe_wezterm_cli('/nonexistent/wezterm-bin')
        self.assertEqual(probe['status'], 'UNAVAILABLE')

        snap = build_panel_snapshot(self.coord, 'proj-sup')
        panes = [
            {'pane_id': 11, 'workspace': 'proj-sup', 'title': 'fake-admin-chief', 'cwd': f'file://localhost{self.repo}'},
            {'pane_id': 12, 'workspace': 'other', 'title': 'chief', 'cwd': '/tmp/unrelated'},
        ]
        mapped = map_panes_to_project(panes, snap)
        self.assertEqual(mapped['mapped_panes'][0]['status'], 'ATTACHED_WORKTREE')
        self.assertTrue(mapped['mapped_panes'][0]['ui_identity_only'])
        self.assertEqual(mapped['mapped_panes'][0]['observed_agents_in_worktree'][0]['agent_instance_id'], 'chief-1')
        # Unrelated pane is NOT granted role from pane title 'chief'!
        self.assertEqual(mapped['mapped_panes'][1]['status'], 'UNBOUND_PANE')
        self.assertEqual(mapped['mapped_panes'][1]['observed_agents_in_worktree'], [])

        plan = plan_monitor_pane_spawn(
            'proj-sup', coord_home=str(self.coord), workspace_cwd=str(self.repo),
            tt_path=str(REPO_ROOT / 'tools' / 'tt'),
        )
        self.assertEqual(plan['status'], 'PLAN_READY')
        self.assertTrue(plan['read_only'])
        self.assertIn('--watch', plan['argv'])
        self.assertIn('proj-sup', plan['argv'])


if __name__ == '__main__':
    unittest.main()
