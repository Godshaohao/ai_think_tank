"""Offline acceptance tests for P0 (ENV-01..ENV-06): host probe, NFS rejection, unified doctor, bootstrap."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / 'tools'
TT = TOOLS / 'tt'
sys.path.insert(0, str(TOOLS))

from tt_config.config import check_private_local_dir, detect_opencode_host, load_project_config, redact_env_snapshot  # noqa: E402
from tt_config.doctor import unified_doctor  # noqa: E402
from tt_config.setup import setup_bootstrap, start_plan  # noqa: E402


class TestActivationP0(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.local_root = self.base / 'local_root'
        self.local_root.mkdir(mode=0o700)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# test\n', encoding='utf-8')
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'init', '-q'], cwd=self.repo, env=env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'add', '.'], cwd=self.repo, env=env)
        subprocess.check_output(['git', '-c', 'user.name=T', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], cwd=self.repo, env=env)

    def test_env01_nfs_rejected_and_plan_writes_nothing(self):
        chk = check_private_local_dir(self.local_root, _override_fstype='nfs4')
        self.assertFalse(chk['ok'])
        self.assertTrue(any('NETWORK_OR_UNTRUSTED_FS:nfs4' in x for x in chk['issues']))

        doc = unified_doctor(workspace=str(self.repo), env={'TT_COORD_HOME': str(self.local_root / 'c')},
                             _override_coord_fstype='nfs')
        self.assertEqual(doc['status'], 'BLOCKED')
        coord_cap = next(c for c in doc['capabilities'] if c['capability'] == 'coord_db')
        self.assertEqual(coord_cap['status'], 'BLOCKED')

        # Plan on NFS is BLOCKED and writes ZERO files
        res = setup_bootstrap(self.local_root, workspace=str(self.repo), apply=False, _override_fstype='nfs4')
        self.assertEqual(res['status'], 'BLOCKED')
        self.assertEqual(list(self.local_root.iterdir()), [])

    def test_env02_env05_local_plan_dry_run_apply_idempotent(self):
        # Plan writes ZERO files
        plan = setup_bootstrap(self.local_root, workspace=str(self.repo), project_id='proj-p0', apply=False)
        self.assertEqual(plan['status'], 'PLAN_READY')
        self.assertFalse(plan['applied'])
        self.assertEqual(list(self.local_root.iterdir()), [])

        # Apply creates private 0700 layout + SQLite WAL DB + project registration
        app1 = setup_bootstrap(self.local_root, workspace=str(self.repo), project_id='proj-p0', apply=True)
        self.assertEqual(app1['status'], 'APPLIED')
        self.assertTrue(app1['applied'])
        base_dir = Path(app1['layout']['base'])
        self.assertEqual(stat.S_IMODE(os.lstat(base_dir).st_mode), 0o700)
        self.assertTrue((Path(app1['layout']['coord']) / 'coord.sqlite').is_file())

        # Repeat apply is cleanly idempotent with zero duplicate entries
        app2 = setup_bootstrap(self.local_root, workspace=str(self.repo), project_id='proj-p0', apply=True)
        self.assertEqual(app2['status'], 'APPLIED')
        self.assertEqual(app2['project_registration']['status'], 'ALREADY_REGISTERED')

        # Unified doctor sees READY coord_db & project_registration
        doc = unified_doctor(
            project_id='proj-p0', workspace=str(self.repo),
            env={'TT_COORD_HOME': app1['layout']['coord'], 'THINKTANK_RUNTIME_MODE': 'enforce'},
        )
        caps = {c['capability']: c for c in doc['capabilities']}
        self.assertEqual(caps['coord_db']['status'], 'READY')
        self.assertEqual(caps['project_registration']['status'], 'READY')
        # ENV-04: Setting THINKTANK_RUNTIME_MODE=enforce alone NEVER claims LOADED or ACTIVE!
        self.assertEqual(caps['runtime_v2']['status'], 'CONFIGURED')

    def test_env03_host_cli_version_and_desktop_distinction(self):
        # Fake 2.5.0 CLI script -> READY
        cli250 = self.base / 'fake_opencode_250'
        cli250.write_text('#!/bin/sh\necho "opencode 2.5.0"\n', encoding='utf-8')
        os.chmod(cli250, 0o700)
        h1 = detect_opencode_host(str(cli250))
        self.assertTrue(h1['is_target_250_cli'])
        self.assertEqual(h1['kind'], 'OPENCODE_CLI_2_5')

        # Fake desktop rune 2.6.4 -> NOT target 2.5.0 CLI!
        rune = self.base / 'fake_rune_264'
        rune.write_text('#!/bin/sh\necho "opencode-rune 2.6.4 (stable)"\n', encoding='utf-8')
        os.chmod(rune, 0o700)
        h2 = detect_opencode_host(str(rune))
        self.assertFalse(h2['is_target_250_cli'])
        self.assertEqual(h2['kind'], 'DESKTOP_RUNE')

        # Unified doctor reports BLOCKED for non-2.5.0 desktop binary
        doc = unified_doctor(workspace=str(self.repo), cli_path=str(rune), env={'TT_COORD_HOME': str(self.local_root)})
        hcap = next(c for c in doc['capabilities'] if c['capability'] == 'host_cli')
        self.assertEqual(hcap['status'], 'BLOCKED')
        self.assertEqual(hcap['reason_code'], 'DESKTOP_RUNE_NOT_TARGET_CLI_2_5_0')

        sp = start_plan(self.local_root, workspace=str(self.repo), cli_path=str(cli250))
        self.assertEqual(sp['status'], 'READY')
        self.assertIn('TT_COORD_HOME=', sp['launch_command_posix_and_csh'])

    def test_env06_env_redaction_and_project_config_host_trust_guard(self):
        red = redact_env_snapshot({
            'TT_COORD_HOME': '/var/tmp/tt-coord',
            'OPENAI_API_KEY': 'sk-topsecret123456',
            'THINKTANK_MODEL_PROFILE': 'sk-leaked-token',
        })
        self.assertNotIn('OPENAI_API_KEY', red)
        self.assertEqual(red['THINKTANK_MODEL_PROFILE'], '[REDACTED]')
        self.assertEqual(red['TT_COORD_HOME'], '/var/tmp/tt-coord')

        # Project config.toml MUST reject host-trusted overrides like approval_dir or local_root
        cfg_dir = self.repo / '.thinktank'
        cfg_dir.mkdir()
        (cfg_dir / 'config.toml').write_text('version = 1\napproval_dir = "/tmp/fake"\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'host-trusted'):
            load_project_config(self.repo)

        # Valid config.toml loads cleanly
        (cfg_dir / 'config.toml').write_text(
            'version = 1\n[project]\nid = "proj-p0"\n[recovery]\nmode = "manual"\n[code_mode]\nmode = "readonly"\n',
            encoding='utf-8',
        )
        loaded = load_project_config(self.repo)
        self.assertTrue(loaded['found'])
        self.assertEqual(loaded['config']['recovery']['mode'], 'manual')
        self.assertEqual(loaded['config']['code_mode']['mode'], 'readonly')

        # End-to-end CLI `tools/tt doctor` invocation
        p = subprocess.run(
            [sys.executable, '-B', str(TT), 'doctor', '--workspace', str(self.repo)],
            capture_output=True, text=True, timeout=15,
            env=dict(os.environ, TT_COORD_HOME=str(self.local_root)),
        )
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = json.loads(p.stdout)
        self.assertIn('capabilities', out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
