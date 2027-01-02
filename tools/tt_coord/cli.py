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
from .context_pack import DEFAULT_MAX_PACK_BYTES, build_context_pack, verify_context_pack
from .eval_harness import VALID_LEVELS, compute_eval_metrics
from .experiments import (
    FORK_KINDS,
    add_candidate,
    approve_candidate,
    compare_experiment,
    create_experiment,
    list_experiments,
    record_candidate_result,
)
from .mailbox import (
    MESSAGE_KINDS,
    OBJECTION_DISPOSITIONS,
    OBJECTION_SEVERITIES,
    ack_message,
    claim_member_message_handler,
    flush_decision_outbox,
    inbox,
    list_blackboard,
    list_objections,
    post_blackboard,
    raise_objection,
    respond_objection,
    respond_task_request,
    send_message,
    sync_decision_from_review_record,
    thread_messages,
)
from .mcp_server import serve_stdio
from .migrate import migrate_v1_to_v2
from .policy import (
    activate_captured_proposal,
    activate_decision_policy,
    activate_policy_decision,
    active_decision_policy,
    evaluate_decision_route,
    revoke_decision_policy,
)
from .proposals import (
    capture_decision_proposal,
    get_decision_proposal,
    list_decision_proposals,
)
from .recovery import (
    approve_recovery_request,
    create_recovery_request,
    execute_approved_recovery,
    list_recovery_requests,
    reject_recovery_request,
)
from .review_scheduler import (
    TRIGGER_TYPES,
    dispatch_review_via_bridge,
    evaluate_events_for_reviews,
    promote_observe_review,
    reconcile_review,
    review_due_status,
    review_list,
    review_show,
    review_tick,
)
from .store import (
    SCHEMA_VERSION,
    VALID_SOURCE_KINDS,
    agent_heartbeat,
    agent_list,
    bind_member_session,
    coord_home,
    create_member,
    doctor,
    events_query,
    init_db,
    list_members,
    project_status,
    register_agent,
    register_project,
    register_source,
    register_worktree,
    source_list,
    task_list,
    task_show,
)
from .tasks import (
    check_write_conflicts,
    claim_coord_task,
    dag_status,
    declare_write_intent,
    list_decision_refs,
    project_decision_ref,
    register_coord_task,
    transfer_coord_task_owner,
    transition_coord_task,
    update_task_scope,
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
    ag.add_argument('sub', choices=['list', 'register', 'heartbeat'])
    ag.add_argument('--project', required=True)
    ag.add_argument('--instance-id', default=None)
    ag.add_argument('--role', default=None)
    ag.add_argument('--alias', default=None)
    ag.add_argument('--host-instance-id', default=None)
    ag.add_argument('--worktree-id', default=None)
    ag.add_argument('--mode', choices=['execution', 'monitor', 'coordination'], default='execution')
    ag.add_argument('--model', default=None)
    ag.add_argument('--status', default=None)
    ag.add_argument('--role-revision', type=int, default=None)
    ag.add_argument('--role-status', choices=['PENDING', 'VERIFIED', 'CONFLICT'], default=None)
    ag.add_argument('--role-provenance', default=None)
    ag.add_argument('--source-namespace', default='default')
    ag.add_argument('--member-id', default=None)
    ag.add_argument('--stale-after-seconds', type=int, default=90)
    ag.add_argument('--limit', type=int, default=20)

    mb = actions.add_parser('member', allow_abbrev=False)
    mb.add_argument('sub', choices=['create', 'bind', 'list'])
    mb.add_argument('--project', required=True)
    mb.add_argument('--alias', default=None)
    mb.add_argument('--member-id', default=None)
    mb.add_argument('--instance-id', default=None)
    mb.add_argument('--role', default=None)
    mb.add_argument('--bound-by', default='operator')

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
    ct.add_argument('sub', choices=['register', 'claim', 'transfer-owner', 'transition', 'dag', 'intent', 'scope-update', 'conflicts'])
    ct.add_argument('--project', required=True)
    ct.add_argument('--task', default=None)
    ct.add_argument('--goal', default=None)
    ct.add_argument('--from-session', default=None)
    ct.add_argument('--plan-version', type=int, default=1)
    ct.add_argument('--depends-on', action='append', default=[])
    ct.add_argument('--write-path', action='append', default=[])
    ct.add_argument('--worktree-id', default=None)
    ct.add_argument('--owner-agent', default=None)
    ct.add_argument('--owner-session', default=None)
    ct.add_argument('--owner-epoch', type=int, default=None)
    ct.add_argument('--next-state', default=None)
    ct.add_argument('--verification-ref', default=None)
    ct.add_argument('--candidate-ref', default=None)
    ct.add_argument('--authorization', default=None)
    ct.add_argument('--workspace', default=None)
    ct.add_argument('--lease-seconds', type=int, default=600)
    ct.add_argument('--claim-receipt-id', default=None)

    # G3/v1.6 decision_refs projection & delegated policy decision activation
    dr = actions.add_parser('decision-ref', allow_abbrev=False)
    dr.add_argument('sub', choices=['project', 'list', 'sync', 'flush-outbox', 'activate-policy', 'submit'])
    dr.add_argument('--project', required=True)
    dr.add_argument('--proposal-id', default=None)
    dr.add_argument('--submitter-session', default=None)
    dr.add_argument('--operator-override', action='store_true', default=False)
    dr.add_argument('--idempotency-key', default=None)
    dr.add_argument('--decision-id', default=None)
    dr.add_argument('--scope-level', choices=['goal', 'project', 'task'], default=None)
    dr.add_argument('--scope-ref', default=None)
    dr.add_argument('--revision', type=int, default=1)
    dr.add_argument('--expected-revision', type=int, default=None)
    dr.add_argument('--status', choices=['DRAFT', 'PROPOSAL', 'APPROVED', 'SUPERSEDED', 'REVOKED'], default='APPROVED')
    dr.add_argument('--approval-ref', default=None)
    dr.add_argument('--supersedes', default=None)
    dr.add_argument('--content-sha256', default=None)
    dr.add_argument('--authority-path', default=None)
    dr.add_argument('--approval-file', default=None)
    dr.add_argument('--decision-file', default=None)
    dr.add_argument('--policy-id', default=None)
    dr.add_argument('--caller-session', default=None)
    dr.add_argument('--authorization', default=None)
    dr.add_argument('--workspace', default=None)
    dr.add_argument('--notify-chief', action='append', default=[])

    # v1.6.3 Immutable Decision Proposals (captured from completed DE output)
    pr = actions.add_parser('proposal', allow_abbrev=False)
    pr.add_argument('sub', choices=['capture', 'list', 'show'])
    pr.add_argument('--project', required=True)
    pr.add_argument('--proposal-id', default=None)
    pr.add_argument('--decision-id', default=None)
    pr.add_argument('--status', default=None)
    pr.add_argument('--limit', type=int, default=50)
    pr.add_argument('--raw-output-file', default=None)
    pr.add_argument('--raw-output-stdin', action='store_true', default=False)
    pr.add_argument('--parent-session', default=None)
    pr.add_argument('--decider-session', default=None)
    pr.add_argument('--dispatch-id', default=None)
    pr.add_argument('--attempt-no', type=int, default=1)
    pr.add_argument('--host-instance-id', default=None)
    pr.add_argument('--call-id', default=None)
    pr.add_argument('--goal', default=None)
    pr.add_argument('--task', default=None)
    pr.add_argument('--worktree-id', default=None)
    pr.add_argument('--scope-level', choices=['project', 'goal', 'task'], default=None)
    pr.add_argument('--scope-ref', default=None)
    pr.add_argument('--candidate-ref', default=None)
    pr.add_argument('--completion-status', default='COMPLETED')
    pr.add_argument('--raw-evidence-path', default=None)
    pr.add_argument('--captured-by', default='runtime_hook')

    # v1.6 Operator-authorized Decision Policy (3 orthogonal variables: autonomy, risk_appetite, architecture.priority)
    pl = actions.add_parser('policy', allow_abbrev=False)
    pl.add_argument('sub', choices=['activate', 'revoke', 'status', 'evaluate'])
    pl.add_argument('--project', required=True)
    pl.add_argument('--policy-file', default=None)
    pl.add_argument('--policy-id', default=None)
    pl.add_argument('--policy-revision', type=int, default=None)
    pl.add_argument('--authorization', default=None)
    pl.add_argument('--workspace', default=None)
    pl.add_argument('--reason', default='operator_revoked')
    pl.add_argument('--operation', default=None)
    pl.add_argument('--scope-level', choices=['project', 'goal', 'task'], default='goal')
    pl.add_argument('--scope-ref', default=None)
    pl.add_argument('--worktree-id', default=None)
    pl.add_argument('--caller-session', default=None)
    pl.add_argument('--review-depth', default='L2')

    # G1 deterministic review scheduler (default mode: observe; reuses Goal V2 review_gate semantics)
    rv = actions.add_parser('review', allow_abbrev=False)
    rv.add_argument('sub', choices=['due', 'status', 'tick', 'evaluate', 'list', 'show', 'reconcile', 'issues', 'dispatch', 'promote'])
    rv.add_argument('--project', default=None)
    rv.add_argument('--scope', default=None)
    rv.add_argument('--review-id', default=None)
    rv.add_argument('--workspace', default=None)
    rv.add_argument('--bridge-manifest', default=None)
    rv.add_argument('--trigger', choices=list(TRIGGER_TYPES), default='PERIODIC')
    rv.add_argument('--evidence-digest', default=None)
    rv.add_argument('--candidate-ref', default=None)
    rv.add_argument('--issue-id', default=None)
    rv.add_argument('--active-delta-seconds', type=int, default=0)
    rv.add_argument('--interval-active-minutes', type=int, default=None)
    rv.add_argument('--min-interval-minutes', type=int, default=None)
    rv.add_argument('--scope-version', type=int, default=1)
    rv.add_argument('--required-role', action='append', default=[])
    rv.add_argument('--allow-retry', action='store_true', default=False)
    rv.add_argument('--now', default=None)
    rv.add_argument('--mode', choices=['observe', 'enforce'], default='observe')
    rv.add_argument('--bridge-verified', action='store_true')
    rv.add_argument('--claimed-by', default='scheduler')
    rv.add_argument('--host-state', choices=['COMPLETED', 'RESULT_UNKNOWN', 'SUPERSEDED', 'DEFERRED'], default=None)
    rv.add_argument('--open', dest='open_only', action='store_true')
    rv.add_argument('--status', default=None)
    rv.add_argument('--limit', type=int, default=20)

    # R4/v1.4 SQLite Mailbox & Blackboard (single authority; no file Mailbox dual-write)
    ml = actions.add_parser('mail', allow_abbrev=False)
    ml.add_argument('sub', choices=['send', 'inbox', 'ack', 'thread', 'respond', 'claim-handler', 'blackboard-post', 'blackboard-list'])
    ml.add_argument('--project', required=True)
    ml.add_argument('--sender', default=None)
    ml.add_argument('--sender-role', default='chief')
    ml.add_argument('--to', action='append', default=[])
    ml.add_argument('--recipient-kind', choices=['session', 'member'], default='session')
    ml.add_argument('--member-id', default=None)
    ml.add_argument('--handler-session', default=None)
    ml.add_argument('--handler-epoch', type=int, default=None)
    ml.add_argument('--kind', choices=list(MESSAGE_KINDS), default=None)
    ml.add_argument('--subject', default=None)
    ml.add_argument('--body', default=None)
    ml.add_argument('--message-id', default=None)
    ml.add_argument('--thread-id', default=None)
    ml.add_argument('--topic', default=None)
    ml.add_argument('--scope-ref', default=None)
    ml.add_argument('--decision', default=None)
    ml.add_argument('--reason', default='')
    ml.add_argument('--recipient', default=None)
    ml.add_argument('--pending-only', action='store_true')
    ml.add_argument('--after-seq', type=int, default=0)
    ml.add_argument('--note', default=None)
    ml.add_argument('--limit', type=int, default=20)

    # G2 structured objections (user-visible; DEFERRED stays visible under --open)
    ob = actions.add_parser('objection', allow_abbrev=False)
    ob.add_argument('sub', choices=['raise', 'respond', 'list'])
    ob.add_argument('--project', required=True)
    ob.add_argument('--objection-id', default=None)
    ob.add_argument('--review-id', default=None)
    ob.add_argument('--candidate-ref', default=None)
    ob.add_argument('--role', default=None)
    ob.add_argument('--session', default=None)
    ob.add_argument('--severity', choices=list(OBJECTION_SEVERITIES), default=None)
    ob.add_argument('--claim', default=None)
    ob.add_argument('--evidence-ref', action='append', default=[])
    ob.add_argument('--impact-ref', action='append', default=[])
    ob.add_argument('--minimal-check', default=None)
    ob.add_argument('--notify', action='append', default=[])
    ob.add_argument('--disposition', choices=list(OBJECTION_DISPOSITIONS), default=None)
    ob.add_argument('--reason', default=None)
    ob.add_argument('--open', dest='open_only', action='store_true')
    ob.add_argument('--limit', type=int, default=20)

    # R4 stdio MCP server (bound at startup to project + actor + mode; no caller override)
    mc = actions.add_parser('mcp', allow_abbrev=False)
    mc.add_argument('--project', required=True)
    mc.add_argument('--actor', required=True)
    mc.add_argument('--role', required=True)
    mc.add_argument('--mode', choices=['execution', 'monitor', 'coordination'], default='execution')

    # R5 (G5) bounded Context Pack & Wiki reference linkage
    cp = actions.add_parser('context-pack', allow_abbrev=False)
    cp.add_argument('sub', choices=['build', 'verify'])
    cp.add_argument('--project', required=True)
    cp.add_argument('--pack-id', default=None)
    cp.add_argument('--task', default=None)
    cp.add_argument('--goal', default=None)
    cp.add_argument('--scope-ref', default=None)
    cp.add_argument('--recipient', default=None)
    cp.add_argument('--wiki-ref', action='append', default=[])
    cp.add_argument('--max-bytes', type=int, default=DEFAULT_MAX_PACK_BYTES)
    cp.add_argument('--limit', type=int, default=10)
    cp.add_argument('--offset', type=int, default=0)
    cp.add_argument('--allow-degraded-budget', action='store_true', default=False)
    cp.add_argument('--no-persist', dest='persist', action='store_false', default=True)

    # E2 durable manual/auto recovery requests
    rc = actions.add_parser('recovery', allow_abbrev=False)
    rc.add_argument('sub', choices=['create', 'approve', 'execute', 'reject', 'list'])
    rc.add_argument('--project', required=True)
    rc.add_argument('--recovery-id', default=None)
    rc.add_argument('--session', default=None)
    rc.add_argument('--task', default=None)
    rc.add_argument('--goal', default=None)
    rc.add_argument('--owner-epoch', type=int, default=0)
    rc.add_argument('--worktree-id', default=None)
    rc.add_argument('--failure-category', default='PROVIDER_TRANSPORT_ERROR')
    rc.add_argument('--mode', choices=['off', 'observe', 'manual', 'auto'], default='manual')
    rc.add_argument('--approval-file', default=None)
    rc.add_argument('--execution-receipt', default=None)
    rc.add_argument('--authorization', default=None)
    rc.add_argument('--workspace', default=None)
    rc.add_argument('--approval-ref', default=None)
    rc.add_argument('--approver', default=None)
    rc.add_argument('--new-session', default=None)
    rc.add_argument('--reason', default='')
    rc.add_argument('--status', default=None)
    rc.add_argument('--limit', type=int, default=20)

    # R6 (G6) deterministic evaluation metrics (honest NOT_AVAILABLE when live data missing)
    evl = actions.add_parser('eval', allow_abbrev=False)
    evl.add_argument('sub', choices=['report'])
    evl.add_argument('--project', required=True)
    evl.add_argument('--level', choices=list(VALID_LEVELS), default='OFFLINE')
    evl.add_argument('--label', default='snapshot')
    evl.add_argument('--no-save', action='store_true')

    # P5 Fork / Experiment candidate isolation & approval gate
    ex = actions.add_parser('experiment', allow_abbrev=False)
    ex.add_argument('sub', choices=['create', 'add-candidate', 'record-result', 'compare', 'approve', 'list'])
    ex.add_argument('--project', required=True)
    ex.add_argument('--experiment-id', default=None)
    ex.add_argument('--candidate-id', default=None)
    ex.add_argument('--base-commit', default=None)
    ex.add_argument('--budget-total', type=int, default=None)
    ex.add_argument('--created-by', default='chief')
    ex.add_argument('--fork-kind', choices=list(FORK_KINDS), default='reconstructed_fork')
    ex.add_argument('--goal', default=None)
    ex.add_argument('--hypothesis', default=None)
    ex.add_argument('--role-model', default='builder')
    ex.add_argument('--worktree-id', default=None)
    ex.add_argument('--branch-ref', default=None)
    ex.add_argument('--allocated-budget', type=int, default=None)
    ex.add_argument('--status', default=None)
    ex.add_argument('--measured-usage', type=int, default=0)
    ex.add_argument('--artifact-ref', default=None)
    ex.add_argument('--verification-ref', default=None)
    ex.add_argument('--approval-ref', default=None)
    ex.add_argument('--review-ref', default=None)
    ex.add_argument('--integration-check-ref', default=None)
    ex.add_argument('--metrics-json', default=None)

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
            if args.sub == 'register':
                if not args.instance_id:
                    raise ValueError('agent register requires --instance-id')
                prov_obj = json.loads(args.role_provenance) if args.role_provenance else None
                result = register_agent(
                    home, args.project, args.instance_id, args.role,
                    alias=args.alias, host_instance_id=args.host_instance_id,
                    worktree_id=args.worktree_id, mode=args.mode, model=args.model,
                    status=args.status or 'ACTIVE',
                    role_revision=args.role_revision,
                    role_status=args.role_status,
                    role_provenance=prov_obj,
                    source_namespace=args.source_namespace or 'default',
                    member_id=args.member_id,
                )
            elif args.sub == 'heartbeat':
                if not args.instance_id:
                    raise ValueError('agent heartbeat requires --instance-id')
                result = agent_heartbeat(
                    home, args.project, args.instance_id, status=args.status,
                    host_instance_id=args.host_instance_id, worktree_id=args.worktree_id,
                    model=args.model,
                )
            else:
                result = agent_list(home, args.project, limit=args.limit,
                                    stale_after_seconds=args.stale_after_seconds)
        elif args.action == 'member':
            if args.sub == 'create':
                if not args.alias:
                    raise ValueError('member create requires --alias')
                result = create_member(home, args.project, args.alias, member_id=args.member_id, created_by=args.bound_by)
            elif args.sub == 'bind':
                if not args.member_id or not args.instance_id:
                    raise ValueError('member bind requires --member-id and --instance-id')
                result = bind_member_session(home, args.project, args.member_id, args.instance_id,
                                             bound_role=args.role, bound_by=args.bound_by)
            else:
                result = list_members(home, args.project)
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
            elif args.sub == 'transfer-owner':
                if not args.task or not args.from_session or not args.owner_agent or not args.owner_session or args.owner_epoch is None:
                    raise ValueError('coord-task transfer-owner requires --task, --from-session, --owner-epoch, --owner-agent, --owner-session')
                result = transfer_coord_task_owner(
                    home, args.project, args.task,
                    from_session=args.from_session, expected_epoch=args.owner_epoch,
                    to_agent=args.owner_agent, to_session=args.owner_session,
                    write_paths=args.write_path if args.write_path else None,
                )
            elif args.sub == 'intent':
                if not args.task or not args.worktree_id or not args.owner_agent or not args.owner_session:
                    raise ValueError('coord-task intent requires --task, --worktree-id, --owner-agent, --owner-session')
                result = declare_write_intent(
                    home, args.project, args.task,
                    worktree_id=args.worktree_id, owner_agent=args.owner_agent,
                    owner_session=args.owner_session, paths=args.write_path,
                )
            elif args.sub == 'conflicts':
                result = check_write_conflicts(home, args.project)
            elif args.sub == 'scope-update':
                if not args.task or args.owner_epoch is None or not args.owner_session:
                    raise ValueError('coord-task scope-update requires --task, --owner-epoch, --owner-session')
                result = update_task_scope(
                    home, args.project, args.task,
                    owner_epoch=args.owner_epoch, owner_session=args.owner_session,
                    write_paths=args.write_path,
                )
            else:
                if not args.task or not args.next_state or args.owner_epoch is None or not args.owner_session:
                    raise ValueError('coord-task transition requires --task, --next-state, --owner-epoch, --owner-session')
                result = transition_coord_task(
                    home, args.project, args.task, args.next_state,
                    owner_epoch=args.owner_epoch, owner_session=args.owner_session,
                    verification_ref=args.verification_ref,
                    candidate_ref=args.candidate_ref,
                    authorization=args.authorization,
                    workspace=args.workspace,
                )
        elif args.action == 'decision-ref':
            if args.sub == 'list':
                result = list_decision_refs(home, args.project, scope_ref=args.scope_ref)
            elif args.sub == 'flush-outbox':
                result = flush_decision_outbox(home, args.project)
            elif args.sub == 'submit':
                if not args.proposal_id:
                    raise ValueError('decision-ref submit requires --proposal-id')
                # Controlled submit NEVER accepts raw decision identity/content overrides from CLI args!
                forbidden_raw = [
                    name for name in ('decision_file', 'approval_file', 'decision_id', 'scope_level',
                                      'scope_ref', 'caller_session', 'content_sha256', 'authority_path')
                    if getattr(args, name, None) is not None
                ]
                if forbidden_raw:
                    raise ValueError(
                        f'CONTROLLED_SUBMIT_FORBIDS_RAW_DECISION_ARGS: submit accepts only --proposal-id '
                        f'(forbidden args: {forbidden_raw})'
                    )
                result = activate_captured_proposal(
                    home, args.project, args.proposal_id,
                    expected_revision=args.expected_revision,
                    idempotency_key=args.idempotency_key,
                    submitter_session=args.submitter_session,
                    operator_override=bool(args.operator_override),
                    policy_id=args.policy_id,
                    authorization=args.authorization,
                    workspace=args.workspace,
                    notify_chiefs=args.notify_chief,
                )
            elif args.sub == 'activate-policy':
                dfile = args.decision_file or args.approval_file
                if not dfile:
                    raise ValueError('decision-ref activate-policy requires --decision-file')
                result = activate_policy_decision(
                    home, args.project, dfile,
                    policy_id=args.policy_id,
                    authorization=args.authorization,
                    workspace=args.workspace,
                    expected_revision=args.expected_revision,
                    caller_session=args.caller_session,
                    notify_chiefs=args.notify_chief,
                )
            elif args.sub == 'sync':
                if not args.approval_file:
                    raise ValueError('decision-ref sync requires --approval-file')
                result = sync_decision_from_review_record(
                    home, args.project, args.approval_file,
                    authorization=args.authorization,
                    workspace=args.workspace,
                    decision_id=args.decision_id,
                    notify_chiefs=args.notify_chief,
                    scope_level=args.scope_level,
                )
            else:
                for req_name in ('decision_id', 'scope_ref', 'content_sha256', 'authority_path'):
                    if not getattr(args, req_name):
                        raise ValueError(f'decision-ref project requires --{req_name.replace("_", "-")}')
                result = project_decision_ref(
                    home, args.project,
                    decision_id=args.decision_id, scope_level=args.scope_level or 'goal',
                    scope_ref=args.scope_ref, revision=args.revision,
                    status=args.status, approval_ref=args.approval_ref,
                    supersedes=args.supersedes, content_sha256=args.content_sha256,
                    authority_path=args.authority_path,
                    authorization=args.authorization,
                    workspace=args.workspace,
                )
        elif args.action == 'policy':
            if args.sub == 'activate':
                if not args.policy_file:
                    raise ValueError('policy activate requires --policy-file')
                result = activate_decision_policy(
                    home, args.project, args.policy_file,
                    authorization=args.authorization, workspace=args.workspace,
                )
            elif args.sub == 'revoke':
                if not args.policy_id:
                    raise ValueError('policy revoke requires --policy-id')
                result = revoke_decision_policy(
                    home, args.project, args.policy_id,
                    reason=args.reason, authorization=args.authorization,
                    workspace=args.workspace, policy_revision=args.policy_revision,
                )
            elif args.sub == 'evaluate':
                if not args.operation:
                    raise ValueError('policy evaluate requires --operation')
                result = evaluate_decision_route(
                    home, args.project, operation=args.operation,
                    scope_level=args.scope_level, scope_ref=args.scope_ref,
                    worktree_id=args.worktree_id, caller_session=args.caller_session,
                    review_depth=args.review_depth, policy_id=args.policy_id,
                )
            else:
                result = active_decision_policy(home, args.project, policy_id=args.policy_id)
        elif args.action == 'review':
            if args.sub == 'show':
                if not args.review_id:
                    raise ValueError('review show requires --review-id')
                result = review_show(home, args.review_id)
            elif args.sub == 'promote':
                if not args.project or not args.review_id:
                    raise ValueError('review promote requires --project and --review-id')
                result = promote_observe_review(
                    home, args.project, args.review_id,
                    expected_candidate_ref=args.candidate_ref,
                    now_iso=args.now,
                )
            elif args.sub == 'issues':
                if not args.project:
                    raise ValueError('review issues requires --project')
                result = list_objections(home, args.project, open_only=args.open_only, limit=args.limit)
            elif args.sub == 'dispatch':
                if not args.project or not args.review_id or not args.workspace or not args.bridge_manifest:
                    raise ValueError('review dispatch requires --project, --review-id, --workspace, --bridge-manifest')
                req_roles = tuple(args.required_role) if args.required_role else ('decision-expert', 'challenger')
                result = dispatch_review_via_bridge(
                    home, args.project, args.review_id, args.workspace, args.bridge_manifest,
                    required_roles=req_roles,
                    scope_version=args.scope_version,
                    expected_candidate_ref=args.candidate_ref,
                    claimed_by=args.claimed_by,
                    allow_retry_after_verified_not_created=args.allow_retry,
                    now_iso=args.now,
                )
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
            elif args.sub == 'evaluate':
                if not args.project or not args.scope:
                    raise ValueError('review evaluate requires --project and --scope')
                ev_cfg = {}
                if args.interval_active_minutes is not None:
                    ev_cfg['interval_active_minutes'] = args.interval_active_minutes
                if args.min_interval_minutes is not None:
                    ev_cfg['min_interval_minutes'] = args.min_interval_minutes
                result = evaluate_events_for_reviews(
                    home, args.project, args.scope,
                    candidate_ref=args.candidate_ref, mode=args.mode,
                    bridge_verified=args.bridge_verified, config=ev_cfg or None, now_iso=args.now,
                )
            else:
                if not args.project or not args.scope:
                    raise ValueError('review tick requires --project and --scope')
                tick_cfg = {'mode': args.mode}
                if args.interval_active_minutes is not None:
                    tick_cfg['interval_active_minutes'] = args.interval_active_minutes
                if args.min_interval_minutes is not None:
                    tick_cfg['min_interval_minutes'] = args.min_interval_minutes
                result = review_tick(
                    home, args.project, args.scope,
                    trigger_type=args.trigger, evidence_digest=args.evidence_digest,
                    candidate_ref=args.candidate_ref, issue_id=args.issue_id,
                    active_delta_seconds=args.active_delta_seconds, now_iso=args.now,
                    claimed_by=args.claimed_by, config=tick_cfg,
                    bridge_verified=args.bridge_verified,
                )
        elif args.action == 'mail':
            if args.sub == 'send':
                if not args.sender or not args.to or not args.kind or not args.subject or args.body is None:
                    raise ValueError('mail send requires --sender, --to, --kind, --subject, --body')
                try:
                    body_val = json.loads(args.body)
                except ValueError:
                    body_val = args.body
                result = send_message(
                    home, args.project,
                    sender_instance=args.sender, sender_role=args.sender_role,
                    recipients=args.to, kind=args.kind, subject=args.subject, body=body_val,
                    thread_id=args.thread_id, message_id=args.message_id,
                    recipient_kind=args.recipient_kind,
                )
            elif args.sub == 'claim-handler':
                if not args.message_id or not args.member_id or not args.handler_session:
                    raise ValueError('mail claim-handler requires --message-id, --member-id, --handler-session')
                result = claim_member_message_handler(
                    home, args.project, args.message_id,
                    member_id=args.member_id, handler_session=args.handler_session,
                )
            elif args.sub == 'blackboard-post':
                if not args.sender or not args.kind or not args.topic or not args.subject or args.body is None:
                    raise ValueError('mail blackboard-post requires --sender, --kind, --topic, --subject, --body')
                try:
                    body_val = json.loads(args.body)
                except ValueError:
                    body_val = args.body
                result = post_blackboard(
                    home, args.project,
                    sender_instance=args.sender, sender_role=args.sender_role,
                    kind=args.kind, topic=args.topic, subject=args.subject, body=body_val,
                    scope_ref=args.scope_ref, thread_id=args.thread_id,
                    notify_recipients=args.to, message_id=args.message_id,
                )
            elif args.sub == 'blackboard-list':
                result = list_blackboard(
                    home, args.project, topic=args.topic, scope_ref=args.scope_ref,
                    after_seq=args.after_seq, limit=args.limit,
                )
            elif args.sub == 'respond':
                if not args.message_id or not args.recipient or not args.decision:
                    raise ValueError('mail respond requires --message-id, --recipient, --decision')
                result = respond_task_request(
                    home, args.project, args.message_id, args.recipient,
                    decision=args.decision, responder_role=args.sender_role, reason=args.reason,
                    handler_session=args.handler_session, handler_epoch=args.handler_epoch,
                )
            elif args.sub == 'inbox':
                if not args.recipient:
                    raise ValueError('mail inbox requires --recipient')
                result = inbox(
                    home, args.project, args.recipient,
                    pending_only=args.pending_only, after_seq=args.after_seq,
                    kind=args.kind, limit=args.limit,
                )
            elif args.sub == 'ack':
                if not args.message_id or not args.recipient:
                    raise ValueError('mail ack requires --message-id and --recipient')
                result = ack_message(
                    home, args.project, args.message_id, args.recipient,
                    note=args.note, handler_session=args.handler_session, handler_epoch=args.handler_epoch,
                )
            else:
                if not args.thread_id:
                    raise ValueError('mail thread requires --thread-id')
                result = thread_messages(home, args.project, args.thread_id, limit=args.limit)
        elif args.action == 'objection':
            if args.sub == 'raise':
                if not args.role or not args.session or not args.severity or not args.claim or not args.minimal_check:
                    raise ValueError('objection raise requires --role, --session, --severity, --claim, --minimal-check')
                result = raise_objection(
                    home, args.project,
                    raised_by_role=args.role, raised_by_session=args.session,
                    severity=args.severity, claim=args.claim,
                    evidence_refs=args.evidence_ref, impact_refs=args.impact_ref,
                    minimal_check=args.minimal_check, review_id=args.review_id,
                    candidate_ref=args.candidate_ref, objection_id=args.objection_id,
                    notify_recipients=args.notify,
                )
            elif args.sub == 'respond':
                if not args.objection_id or not args.disposition or not args.role or not args.session or not args.reason:
                    raise ValueError('objection respond requires --objection-id, --disposition, --role, --session, --reason')
                result = respond_objection(
                    home, args.project, args.objection_id,
                    disposition=args.disposition, responder_role=args.role,
                    responder_session=args.session, reason=args.reason,
                    evidence_refs=args.evidence_ref,
                )
            else:
                result = list_objections(
                    home, args.project, open_only=args.open_only,
                    severity=args.severity, limit=args.limit,
                )
        elif args.action == 'proposal':
            if args.sub == 'capture':
                if not args.parent_session or not args.decider_session:
                    raise ValueError('proposal capture requires --parent-session and --decider-session')
                if args.raw_output_file:
                    with open(args.raw_output_file, 'r', encoding='utf-8') as fh:
                        raw_out = fh.read()
                elif args.raw_output_stdin:
                    import sys as _sys
                    raw_out = _sys.stdin.read()
                else:
                    raise ValueError('proposal capture requires --raw-output-file or --raw-output-stdin')
                result = capture_decision_proposal(
                    home, args.project,
                    raw_output=raw_out,
                    parent_session_id=args.parent_session,
                    decider_session=args.decider_session,
                    dispatch_id=args.dispatch_id,
                    attempt_no=args.attempt_no,
                    host_instance_id=args.host_instance_id,
                    call_id=args.call_id,
                    goal_id=args.goal,
                    task_id=args.task,
                    worktree_id=args.worktree_id,
                    scope_level=args.scope_level,
                    scope_ref=args.scope_ref,
                    candidate_ref=args.candidate_ref,
                    completion_status=args.completion_status,
                    raw_evidence_path=args.raw_evidence_path,
                    captured_by=args.captured_by,
                    require_trusted_evidence=True,
                )
            elif args.sub == 'show':
                if not args.proposal_id:
                    raise ValueError('proposal show requires --proposal-id')
                result = get_decision_proposal(home, args.project, args.proposal_id)
            else:
                result = list_decision_proposals(
                    home, args.project, decision_id=args.decision_id,
                    status=args.status, limit=args.limit,
                )
        elif args.action == 'mcp':
            serve_stdio(home, args.project, args.actor, args.role, mode=args.mode)
            return 0
        elif args.action == 'context-pack':
            if args.sub == 'build':
                result = build_context_pack(
                    home, args.project,
                    task_id=args.task, goal_id=args.goal, scope_ref=args.scope_ref,
                    recipient=args.recipient, wiki_refs=args.wiki_ref, max_bytes=args.max_bytes,
                    section_limit=args.limit, offset=args.offset,
                    allow_degraded_budget=args.allow_degraded_budget,
                    persist=args.persist,
                )
            else:
                if not args.pack_id:
                    raise ValueError('context-pack verify requires --pack-id')
                result = verify_context_pack(home, args.project, args.pack_id, recipient=args.recipient)
        elif args.action == 'recovery':
            if args.sub == 'list':
                result = list_recovery_requests(home, args.project, status=args.status, limit=args.limit)
            elif args.sub == 'create':
                if not args.session:
                    raise ValueError('recovery create requires --session')
                result = create_recovery_request(
                    home, args.project, session_id=args.session,
                    failure_category=args.failure_category, recovery_mode=args.mode,
                    goal_id=args.goal, task_id=args.task, owner_epoch=args.owner_epoch,
                    worktree_id=args.worktree_id, recovery_id=args.recovery_id,
                )
            elif args.sub == 'approve':
                if not args.recovery_id or not args.approval_file:
                    raise ValueError('recovery approve requires --recovery-id and --approval-file')
                result = approve_recovery_request(
                    home, args.project, args.recovery_id,
                    approval_file=args.approval_file,
                    approval_ref=args.approval_ref, approver=args.approver,
                    authorization=args.authorization, workspace=args.workspace,
                    new_session_id=args.new_session,
                )
            elif args.sub == 'execute':
                if not args.recovery_id or not args.execution_receipt:
                    raise ValueError('recovery execute requires --recovery-id and --execution-receipt')
                result = execute_approved_recovery(
                    home, args.project, args.recovery_id,
                    execution_receipt=args.execution_receipt,
                    authorization=args.authorization, workspace=args.workspace,
                )
            else:
                if not args.recovery_id or not args.approver or not args.reason:
                    raise ValueError('recovery reject requires --recovery-id, --approver, --reason')
                result = reject_recovery_request(
                    home, args.project, args.recovery_id, approver=args.approver, reason=args.reason,
                )
        elif args.action == 'eval':
            result = compute_eval_metrics(
                home, args.project, level=args.level, label=args.label, save=not args.no_save
            )
        elif args.action == 'experiment':
            if args.sub == 'list':
                result = list_experiments(home, args.project)
            elif args.sub == 'compare':
                if not args.experiment_id:
                    raise ValueError('experiment compare requires --experiment-id')
                result = compare_experiment(home, args.project, args.experiment_id)
            elif args.sub == 'create':
                if not args.base_commit or args.budget_total is None:
                    raise ValueError('experiment create requires --base-commit and --budget-total')
                result = create_experiment(
                    home, args.project, base_commit=args.base_commit,
                    budget_total=args.budget_total, created_by=args.created_by,
                    goal_id=args.goal, fork_kind=args.fork_kind, experiment_id=args.experiment_id,
                )
            elif args.sub == 'add-candidate':
                if not args.experiment_id or not args.hypothesis or not args.worktree_id or not args.branch_ref or args.allocated_budget is None:
                    raise ValueError('experiment add-candidate requires --experiment-id, --hypothesis, --worktree-id, --branch-ref, --allocated-budget')
                result = add_candidate(
                    home, args.project, args.experiment_id,
                    hypothesis=args.hypothesis, role_model=args.role_model,
                    worktree_id=args.worktree_id, branch_ref=args.branch_ref,
                    allocated_budget=args.allocated_budget, candidate_id=args.candidate_id,
                )
            elif args.sub == 'record-result':
                if not args.experiment_id or not args.candidate_id or not args.status:
                    raise ValueError('experiment record-result requires --experiment-id, --candidate-id, --status')
                metrics_obj = json.loads(args.metrics_json) if args.metrics_json else None
                result = record_candidate_result(
                    home, args.project, args.experiment_id, args.candidate_id,
                    status=args.status, measured_usage=args.measured_usage,
                    artifact_ref=args.artifact_ref, verification_ref=args.verification_ref,
                    metrics=metrics_obj,
                )
            else:
                if not args.experiment_id or not args.candidate_id or not args.approval_ref or not args.review_ref or not args.integration_check_ref:
                    raise ValueError('experiment approve requires --experiment-id, --candidate-id, --approval-ref, --review-ref, --integration-check-ref')
                result = approve_candidate(
                    home, args.project, args.experiment_id, args.candidate_id,
                    approval_ref=args.approval_ref, review_ref=args.review_ref,
                    integration_check_ref=args.integration_check_ref,
                )
        else:
            result = events_query(home, args.project, after_seq=args.after_seq,
                                  task_id=args.task, goal_id=args.goal,
                                  dispatch_id=args.dispatch, source_id=args.source_id,
                                  limit=args.limit)
        code = 0 if result.get('status') not in ERROR_STATUSES else 2
    except (PermissionError, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        result = dict(status='BLOCKED', error=str(exc), authority='projection_only', claim_enabled=False)
        code = 2
    result.setdefault('schema_version', SCHEMA_VERSION)
    print(json.dumps(result, ensure_ascii=False))
    return code
