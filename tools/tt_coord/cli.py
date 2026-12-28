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
from .review_scheduler import (
    TRIGGER_TYPES,
    reconcile_review,
    review_due_status,
    review_list,
    review_show,
    review_tick,
)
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
from .tasks import (
    claim_coord_task,
    dag_status,
    declare_write_intent,
    list_decision_refs,
    project_decision_ref,
    register_coord_task,
    transition_coord_task,
)

ERROR_STATUSES = {
    'EVENT_ID_CONFLICT',
    'CONFLICT_REWRITE',
    'RECEIPT_CONFLICT',
    'DECISION_CONFLICT',
    'SHARED_WORKTREE_CONFLICT',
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

    # R3 opt-in atomic coordination task / DAG / write_intent
    ct = actions.add_parser('coord-task', allow_abbrev=False)
    ct.add_argument('sub', choices=['register', 'claim', 'transition', 'dag', 'intent'])
    ct.add_argument('--project', required=True)
    ct.add_argument('--task', default=None)
    ct.add_argument('--goal', default=None)
    ct.add_argument('--plan-version', type=int, default=1)
    ct.add_argument('--depends-on', action='append', default=[])
    ct.add_argument('--write-path', action='append', default=[])
    ct.add_argument('--worktree-id', default=None)
    ct.add_argument('--owner-agent', default=None)
    ct.add_argument('--owner-session', default=None)
    ct.add_argument('--owner-epoch', type=int, default=None)
    ct.add_argument('--next-state', default=None)
    ct.add_argument('--verification-ref', default=None)
    ct.add_argument('--lease-seconds', type=int, default=600)
    ct.add_argument('--claim-receipt-id', default=None)

    # G3 read-only decision_refs projection (authoritative record stays in review_records.py)
    dr = actions.add_parser('decision-ref', allow_abbrev=False)
    dr.add_argument('sub', choices=['project', 'list'])
    dr.add_argument('--project', required=True)
    dr.add_argument('--decision-id', default=None)
    dr.add_argument('--scope-level', choices=['goal', 'project', 'task'], default='goal')
    dr.add_argument('--scope-ref', default=None)
    dr.add_argument('--revision', type=int, default=1)
    dr.add_argument('--status', choices=['DRAFT', 'APPROVED', 'SUPERSEDED', 'REVOKED'], default='APPROVED')
    dr.add_argument('--approval-ref', default=None)
    dr.add_argument('--supersedes', default=None)
    dr.add_argument('--content-sha256', default=None)
    dr.add_argument('--authority-path', default=None)

    # G1 deterministic review scheduler (default mode: observe; reuses Goal V2 review_gate semantics)
    rv = actions.add_parser('review', allow_abbrev=False)
    rv.add_argument('sub', choices=['due', 'status', 'tick', 'list', 'show', 'reconcile'])
    rv.add_argument('--project', default=None)
    rv.add_argument('--scope', default=None)
    rv.add_argument('--review-id', default=None)
    rv.add_argument('--trigger', choices=list(TRIGGER_TYPES), default='PERIODIC')
    rv.add_argument('--evidence-digest', default=None)
    rv.add_argument('--candidate-ref', default=None)
    rv.add_argument('--issue-id', default=None)
    rv.add_argument('--active-delta-seconds', type=int, default=0)
    rv.add_argument('--now', default=None)
    rv.add_argument('--mode', choices=['observe', 'enforce'], default='observe')
    rv.add_argument('--bridge-verified', action='store_true')
    rv.add_argument('--claimed-by', default='scheduler')
    rv.add_argument('--host-state', choices=['COMPLETED', 'RESULT_UNKNOWN', 'SUPERSEDED', 'DEFERRED'], default=None)
    rv.add_argument('--status', default=None)
    rv.add_argument('--limit', type=int, default=20)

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
        elif args.action == 'coord-task':
            if args.sub == 'dag':
                result = dag_status(home, args.project)
            elif args.sub == 'register':
                if not args.task:
                    raise ValueError('coord-task register requires --task')
                result = register_coord_task(
                    home, args.project, args.task, goal_id=args.goal,
                    plan_version=args.plan_version, depends_on=args.depends_on,
                    write_paths=args.write_path, worktree_id=args.worktree_id,
                )
            elif args.sub == 'claim':
                if not args.task or not args.owner_agent or not args.owner_session:
                    raise ValueError('coord-task claim requires --task, --owner-agent, --owner-session')
                result = claim_coord_task(
                    home, args.project, args.task,
                    owner_agent=args.owner_agent, owner_session=args.owner_session,
                    worktree_id=args.worktree_id,
                    write_paths=args.write_path if args.write_path else None,
                    lease_seconds=args.lease_seconds,
                    claim_receipt_id=args.claim_receipt_id,
                )
            elif args.sub == 'intent':
                if not args.task or not args.worktree_id or not args.owner_agent or not args.owner_session:
                    raise ValueError('coord-task intent requires --task, --worktree-id, --owner-agent, --owner-session')
                result = declare_write_intent(
                    home, args.project, args.task,
                    worktree_id=args.worktree_id, owner_agent=args.owner_agent,
                    owner_session=args.owner_session, paths=args.write_path,
                )
            else:
                if not args.task or not args.next_state or args.owner_epoch is None or not args.owner_session:
                    raise ValueError('coord-task transition requires --task, --next-state, --owner-epoch, --owner-session')
                result = transition_coord_task(
                    home, args.project, args.task, args.next_state,
                    owner_epoch=args.owner_epoch, owner_session=args.owner_session,
                    verification_ref=args.verification_ref,
                )
        elif args.action == 'decision-ref':
            if args.sub == 'list':
                result = list_decision_refs(home, args.project, scope_ref=args.scope_ref)
            else:
                for req_name in ('decision_id', 'scope_ref', 'content_sha256', 'authority_path'):
                    if not getattr(args, req_name):
                        raise ValueError(f'decision-ref project requires --{req_name.replace("_", "-")}')
                result = project_decision_ref(
                    home, args.project,
                    decision_id=args.decision_id, scope_level=args.scope_level,
                    scope_ref=args.scope_ref, revision=args.revision,
                    status=args.status, approval_ref=args.approval_ref,
                    supersedes=args.supersedes, content_sha256=args.content_sha256,
                    authority_path=args.authority_path,
                )
        elif args.action == 'review':
            if args.sub == 'show':
                if not args.review_id:
                    raise ValueError('review show requires --review-id')
                result = review_show(home, args.review_id)
            elif args.sub == 'reconcile':
                if not args.review_id or not args.host_state:
                    raise ValueError('review reconcile requires --review-id and --host-state')
                result = reconcile_review(home, args.review_id, host_state=args.host_state, now_iso=args.now)
            elif args.sub in ('due', 'status'):
                if not args.project:
                    raise ValueError(f'review {args.sub} requires --project')
                result = review_due_status(home, args.project, scope_key=args.scope)
            elif args.sub == 'list':
                if not args.project:
                    raise ValueError('review list requires --project')
                result = review_list(home, args.project, scope_key=args.scope, status=args.status, limit=args.limit)
            else:
                if not args.project or not args.scope:
                    raise ValueError('review tick requires --project and --scope')
                result = review_tick(
                    home, args.project, args.scope,
                    trigger_type=args.trigger, evidence_digest=args.evidence_digest,
                    candidate_ref=args.candidate_ref, issue_id=args.issue_id,
                    active_delta_seconds=args.active_delta_seconds, now_iso=args.now,
                    claimed_by=args.claimed_by, config={'mode': args.mode},
                    bridge_verified=args.bridge_verified,
                )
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
