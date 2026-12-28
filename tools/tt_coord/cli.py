"""Thin CLI handler for `tools/tt coord ...` (R2 read-only projection & stable identity)."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys

from .importer import (
    import_build_receipt,
    import_dispatch_ledger,
    import_events_jsonl,
    import_task_guard,
)
from .store import (
    agent_list,
    coord_home,
    doctor,
    events_query,
    init_db,
    project_status,
    register_project,
    register_worktree,
    task_list,
    task_show,
)


def parse_coord_args(argv):
    parser = argparse.ArgumentParser(prog='tt coord', allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)

    actions.add_parser('init', allow_abbrev=False)
    actions.add_parser('doctor', allow_abbrev=False)

    rp = actions.add_parser('register-project', allow_abbrev=False)
    rp.add_argument('--root', required=True)
    rp.add_argument('--project-id', default=None)
    rp.add_argument('--alias', default=None)

    rw = actions.add_parser('register-worktree', allow_abbrev=False)
    rw.add_argument('--project', required=True)
    rw.add_argument('--root', required=True)
    rw.add_argument('--worktree-id', default=None)

    imp = actions.add_parser('import', allow_abbrev=False)
    imp.add_argument('--project', required=True)
    imp.add_argument('--kind', choices=['events', 'task-guard', 'dispatch', 'build-receipt'], required=True)
    imp.add_argument('--source', required=True)
    imp.add_argument('--source-name', default=None)

    ps = actions.add_parser('project', allow_abbrev=False)
    ps.add_argument('sub', choices=['status'])
    ps.add_argument('--project', required=True)

    ag = actions.add_parser('agent', allow_abbrev=False)
    ag.add_argument('sub', choices=['list'])
    ag.add_argument('--project', required=True)
    ag.add_argument('--limit', type=int, default=20)

    tk = actions.add_parser('task', allow_abbrev=False)
    tk.add_argument('sub', choices=['list', 'show', 'ready'])
    tk.add_argument('--project', required=True)
    tk.add_argument('--task', default=None)
    tk.add_argument('--state', default=None)
    tk.add_argument('--limit', type=int, default=20)
    tk.add_argument('--offset', type=int, default=0)

    ev = actions.add_parser('events', allow_abbrev=False)
    ev.add_argument('sub', choices=['query'])
    ev.add_argument('--project', required=True)
    ev.add_argument('--task', default=None)
    ev.add_argument('--after-seq', type=int, default=0)
    ev.add_argument('--limit', type=int, default=20)

    return parser.parse_args(argv)


def run_coord_cli(argv):
    os.umask(0o077)
    args = parse_coord_args(argv)
    try:
        home = coord_home()
        if args.action == 'init':
            result = init_db(home)
        elif args.action == 'doctor':
            result = doctor(home)
        elif args.action == 'register-project':
            result = register_project(home, args.root, project_id=args.project_id, alias=args.alias)
        elif args.action == 'register-worktree':
            result = register_worktree(home, args.project, args.root, worktree_id=args.worktree_id)
        elif args.action == 'import':
            if args.kind == 'events':
                result = import_events_jsonl(home, args.project, args.source,
                                             source_name=args.source_name or 'runtime_events')
            elif args.kind == 'task-guard':
                result = import_task_guard(home, args.project, args.source,
                                           source_name=args.source_name or 'task_guard')
            elif args.kind == 'dispatch':
                result = import_dispatch_ledger(home, args.project, args.source,
                                                source_name=args.source_name or 'dispatch_state')
            else:
                result = import_build_receipt(home, args.project, args.source)
        elif args.action == 'project':
            result = project_status(home, args.project)
        elif args.action == 'agent':
            result = agent_list(home, args.project, limit=args.limit)
        elif args.action == 'task':
            if args.sub == 'show':
                if not args.task:
                    raise ValueError('task show requires --task')
                result = task_show(home, args.project, args.task)
            elif args.sub == 'ready':
                # R2 is read-only projection; never grants claim authority.
                result = task_list(home, args.project, state='READY', limit=args.limit, offset=args.offset)
                result['note'] = 'R2 projection only; formal READY/claim requires R3 authority migration.'
            else:
                result = task_list(home, args.project, state=args.state, limit=args.limit, offset=args.offset)
        else:
            result = events_query(home, args.project, after_seq=args.after_seq,
                                  task_id=args.task, limit=args.limit)
        code = 0 if result.get('status') not in ('EVENT_ID_CONFLICT', 'BLOCKED') else 2
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result = dict(status='BLOCKED', error=str(exc), authority='projection_only', claim_enabled=False)
        code = 2
    result.setdefault('schema_version', 1)
    print(json.dumps(result, ensure_ascii=False))
    return code
