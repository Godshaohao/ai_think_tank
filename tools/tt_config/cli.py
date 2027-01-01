"""CLI dispatcher for `tt doctor`, `tt status`, `tt setup`, `tt configure`, `tt start` (P0)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess

from .doctor import unified_doctor
from .setup import setup_bootstrap, start_plan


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
        parser.add_argument('--plan', action='store_true', default=True)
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
