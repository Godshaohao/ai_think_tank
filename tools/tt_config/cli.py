"""CLI dispatcher for `tt doctor`, `tt status`, `tt setup`, `tt configure`, `tt start` (P0)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess

from .doctor import unified_doctor
from .setup import launch_session, setup_bootstrap, start_plan


def run_config_cli(cmd, argv):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog=f'tt {cmd}', allow_abbrev=False)
    if cmd in ('doctor', 'status'):
        parser.add_argument('--project', default=None)
        parser.add_argument('--workspace', default=None)
        parser.add_argument('--cli-path', default=None)
        parser.add_argument('--json', dest='as_json', action='store_true', default=True)
    elif cmd in ('setup', 'configure'):
        parser.add_argument('--local-root', required=True)
        parser.add_argument('--workspace', default=None)
        parser.add_argument('--project-id', default=None)
        parser.add_argument('--alias', default=None)
        parser.add_argument('--cli-path', default=None)
        group = parser.add_mutually_exclusive_group()
        group.add_argument('--plan', action='store_true', default=True)
        group.add_argument('--apply', action='store_true', default=False)
    elif cmd == 'start':
        parser.add_argument('--local-root', required=True)
        parser.add_argument('--workspace', default=None)
        parser.add_argument('--project-id', default=None)
        parser.add_argument('--mode', dest='chief_mode', default='execution',
                            choices=('execution', 'monitor', 'coordination'))
        parser.add_argument('--cli-path', default=None)
        mode_grp = parser.add_mutually_exclusive_group()
        mode_grp.add_argument('--plan', action='store_true', default=True)
        mode_grp.add_argument('--launch', action='store_true', default=False)
        parser.add_argument('--layout', choices=('single', 'dual', 'team'), default=None)
        parser.add_argument('--apply-layout', action='store_true', default=False)
        parser.add_argument('--pane-id', default=None)
        parser.add_argument('--worktree-cwd', action='append', default=None)
        parser.add_argument('--handshake-timeout', type=float, default=15.0)
        parser.add_argument('--no-wait', action='store_true', default=False)
        parser.add_argument('--wezterm-cli', default=None)
    else:
        raise ValueError(f'unknown command: {cmd}')

    args = parser.parse_args(argv)
    try:
        if cmd in ('doctor', 'status'):
            res = unified_doctor(project_id=args.project, workspace=args.workspace, cli_path=args.cli_path)
            code = 0 if res['status'] != 'BLOCKED' else 2
        elif cmd in ('setup', 'configure'):
            res = setup_bootstrap(
                args.local_root,
                workspace=args.workspace,
                project_id=args.project_id,
                alias=args.alias,
                apply=bool(args.apply),
                cli_path=args.cli_path,
            )
            code = 0 if res['status'] not in ('BLOCKED', 'MIGRATION_REQUIRED') else 2
        else:
            if getattr(args, 'launch', False):
                res = launch_session(
                    args.local_root,
                    workspace=args.workspace,
                    project_id=args.project_id,
                    chief_mode=args.chief_mode,
                    cli_path=args.cli_path,
                    layout=args.layout,
                    apply_layout=bool(args.apply_layout),
                    root_pane_id=args.pane_id,
                    worktree_cwds=args.worktree_cwd,
                    handshake_timeout=args.handshake_timeout,
                    wait_for_exit=not bool(args.no_wait),
                    _wezterm_cli=args.wezterm_cli,
                )
                code = 0 if res['status'] not in ('BLOCKED', 'MIGRATION_REQUIRED') else 2
            else:
                res = start_plan(
                    args.local_root, workspace=args.workspace, project_id=args.project_id,
                    chief_mode=args.chief_mode, cli_path=args.cli_path,
                )
                code = 0 if res['status'] != 'BLOCKED' else 2
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        res = dict(status='BLOCKED', error=str(exc))
        code = 2
    print(json.dumps(res, ensure_ascii=False))
    return code
