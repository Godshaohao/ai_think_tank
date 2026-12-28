"""Thin CLI handler for `tools/tt coord ...` (R2.1 schema v2 + opt-in R3/G1)."""
import argparse
import json
import os
import sqlite3
import subprocess

from .importer import (
    import_build_receipt,
    import_dispatch_ledger,
    import_events_jsonl,
    import_task_guard,
)
from .migrate import migrate_v1_to_v2
from .store import (
    SCHEMA_VERSION,
    VALID_SOURCE_KINDS,
    agent_list,
    coord_home,
    doctor,
    events_query,
    init_db,
    project_status,
    register_project,
    register_source,
    register_worktree,
    source_list,
    task_list,
    task_show,
)

ERROR_STATUSES = {
    'EVENT_ID_CONFLICT',
    'CONFLICT_REWRITE',
    'RECEIPT_CONFLICT',
    'MIGRATION_REQUIRED',
    'BLOCKED_DUPLICATE_PROJECT_COMMON_DIR',
    'BLOCKED',
}


def parse_coord_args(argv):
    parser = argparse.ArgumentParser(prog='tt coord', allow_abbrev=False)
    actions = parser.add_subparsers(dest='action', required=True)

    actions.add_parser('init', allow_abbrev=False)
    actions.add_parser('doctor', allow_abbrev=False)

    mig = actions.add_parser('migrate', allow_abbrev=False)
    mig.add_argument('--backup-dir', default=None)

    rp = actions.add_parser('register-project', allow_abbrev=False)
    rp.add_argument('--root', required=True)
    rp.add_argument('--project-id', default=None)
    rp.add_argument('--alias', default=None)

    rw = actions.add_parser('register-worktree', allow_abbrev=False)
    rw.add_argument('--project', required=True)
    rw.add_argument('--root', required=True)
    rw.add_argument('--worktree-id', default=None)

    rs = actions.add_parser('register-source', allow_abbrev=False)
    rs.add_argument('--project', required=True)
    rs.add_argument('--kind', choices=list(VALID_SOURCE_KINDS), required=True)
    rs.add_argument('--path', required=True)
    rs.add_argument('--worktree-id', default=None)
    rs.add_argument('--source-id', default=None)
    rs.add_argument('--alias', default=None)
    rs.add_argument('--host-instance-id', default=None)

    sl = actions.add_parser('source', allow_abbrev=False)
    sl.add_argument('sub', choices=['list'])
    sl.add_argument('--project', required=True)

    imp = actions.add_parser('import', allow_abbrev=False)
    imp.add_argument('--project', required=True)
    imp.add_argument('--kind', choices=['events', 'task-guard', 'dispatch', 'build-receipt'], required=True)
    imp.add_argument('--source', default=None)
    imp.add_argument('--source-id', default=None)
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
    tk.add_argument('--source-id', default=None)
    tk.add_argument('--state', default=None)
    tk.add_argument('--active-only', action='store_true')
    tk.add_argument('--limit', type=int, default=20)
    tk.add_argument('--offset', type=int, default=0)

    ev = actions.add_parser('events', allow_abbrev=False)
    ev.add_argument('sub', choices=['query'])
    ev.add_argument('--project', required=True)
    ev.add_argument('--task', default=None)
    ev.add_argument('--goal', default=None)
    ev.add_argument('--dispatch', default=None)
    ev.add_argument('--source-id', default=None)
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
        elif args.action == 'migrate':
            result = migrate_v1_to_v2(home, backup_dir=args.backup_dir)
        elif args.action == 'register-project':
            result = register_project(home, args.root, project_id=args.project_id, alias=args.alias)
        elif args.action == 'register-worktree':
            result = register_worktree(home, args.project, args.root, worktree_id=args.worktree_id)
        elif args.action == 'register-source':
            result = register_source(
                home, args.project, args.path, args.kind,
                worktree_id=args.worktree_id, source_id=args.source_id,
                alias=args.alias, host_instance_id=args.host_instance_id,
            )
        elif args.action == 'source':
            result = source_list(home, args.project)
        elif args.action == 'import':
            if args.kind == 'events':
                result = import_events_jsonl(home, args.project, args.source,
                                             source_id=args.source_id, source_name=args.source_name)
            elif args.kind == 'task-guard':
                result = import_task_guard(home, args.project, args.source,
                                           source_id=args.source_id, source_name=args.source_name)
            elif args.kind == 'dispatch':
                result = import_dispatch_ledger(home, args.project, args.source,
                                                source_id=args.source_id, source_name=args.source_name)
            else:
                if not args.source:
                    raise ValueError('build-receipt import requires --source <receipt.json>')
                result = import_build_receipt(home, args.project, args.source, source_id=args.source_id)
        elif args.action == 'project':
            result = project_status(home, args.project)
        elif args.action == 'agent':
            result = agent_list(home, args.project, limit=args.limit)
        elif args.action == 'task':
            if args.sub == 'show':
                if not args.task:
                    raise ValueError('task show requires --task')
                result = task_show(home, args.project, args.task, source_id=args.source_id)
            elif args.sub == 'ready':
                # R2.1 projection-only ready view; formal claim is opt-in via R3 coord-task command.
                result = task_list(home, args.project, state='READY', source_id=args.source_id,
                                   include_stale=not args.active_only, limit=args.limit, offset=args.offset)
                result['note'] = 'R2.1 projection only; formal READY/claim requires R3 authority migration.'
            else:
                result = task_list(home, args.project, state=args.state, source_id=args.source_id,
                                   include_stale=not args.active_only, limit=args.limit, offset=args.offset)
        else:
            result = events_query(home, args.project, after_seq=args.after_seq,
                                  task_id=args.task, goal_id=args.goal,
                                  dispatch_id=args.dispatch, source_id=args.source_id,
                                  limit=args.limit)
        code = 0 if result.get('status') not in ERROR_STATUSES else 2
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result = dict(status='BLOCKED', error=str(exc), authority='projection_only', claim_enabled=False)
        code = 2
    result.setdefault('schema_version', SCHEMA_VERSION)
    print(json.dumps(result, ensure_ascii=False))
    return code
