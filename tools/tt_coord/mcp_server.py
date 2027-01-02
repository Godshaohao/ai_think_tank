"""Zero-dependency stdio JSON-RPC 2.0 MCP server for AI Think Tank Coordination Runtime (R4).

Security boundary:
  - Bound at startup to a fixed (TT_COORD_HOME, project_id, actor_instance, actor_role).
  - Models CANNOT override project_id, actor identity, or emit DECISION_UPDATE/trusted_human approvals.
  - Exposes ONLY bounded domain calls reusing the exact same SQLite APIs as `tools/tt coord`.
  - NO arbitrary SQL, NO arbitrary filesystem paths, NO shell execution.
"""
import json
import sys

from .mailbox import (
    ack_message,
    claim_member_message_handler,
    inbox,
    list_objections,
    raise_objection,
    respond_objection,
    respond_task_request,
    send_message,
)
from .policy import active_decision_policy, evaluate_decision_route, submit_policy_decision
from .review_scheduler import review_list, review_tick
from .store import events_query, task_list, task_show
from .tasks import check_write_conflicts, dag_status, list_decision_refs

PROTOCOL_VERSION = '2024-11-05'
READONLY_MCP_TOOLS = frozenset({
    'coord_panel_snapshot',
    'coord_blackboard_list',
    'coord_conflicts',
    'coord_inbox',
    'coord_objection_list',
    'coord_task_list',
    'coord_task_show',
    'coord_events_query',
    'coord_decisions',
    'coord_policy_status',
    'coord_review_list',
    'coord_dag_status',
    'coord_context_pack',
})


def _tool_defs(mode='execution', actor_role=None):
    all_tools = [
        {
            'name': 'coord_panel_snapshot',
            'description': 'Read-only deterministic team status snapshot (same source as `tt panel`, never writes DB).',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'view': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                    'cursor': {'type': 'integer', 'minimum': 0},
                },
            },
        },
        {
            'name': 'coord_blackboard_list',
            'description': 'Read-only view of shared project blackboard posts and unread mailbox count.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_conflicts',
            'description': 'Read-only report of active worktree write intents and same-worktree overlaps.',
            'inputSchema': {'type': 'object', 'properties': {}},
        },
        {
            'name': 'coord_inbox',
            'description': 'Read targeted coordination mailbox messages for the bound agent instance.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'pending_only': {'type': 'boolean'},
                    'after_seq': {'type': 'integer', 'minimum': 0},
                    'kind': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_send',
            'description': 'Send an immutable targeted message (OBSERVATION/PROPOSAL/OBJECTION/REVIEW_REQUEST/ESCALATION/TASK_REQUEST/RESPONSE/INFO).',
            'inputSchema': {
                'type': 'object',
                'required': ['recipients', 'kind', 'subject', 'body'],
                'properties': {
                    'recipients': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                    'kind': {'type': 'string'},
                    'subject': {'type': 'string'},
                    'body': {'type': ['object', 'string']},
                    'thread_id': {'type': 'string'},
                    'message_id': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_ack',
            'description': 'Acknowledge receipt of a mailbox message for the bound agent instance (supports member handler_epoch fencing).',
            'inputSchema': {
                'type': 'object',
                'required': ['message_id'],
                'properties': {
                    'message_id': {'type': 'string'},
                    'recipient': {'type': 'string'},
                    'handler_epoch': {'type': 'integer', 'minimum': 0},
                    'note': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_mail_claim_handler',
            'description': 'Atomically claim exclusive handler_epoch ownership on a member-addressed mailbox message.',
            'inputSchema': {
                'type': 'object',
                'required': ['message_id', 'member_id'],
                'properties': {
                    'message_id': {'type': 'string'},
                    'member_id': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_mail_respond',
            'description': 'Record explicit handling decision (ACCEPTED/DECLINED/NEGOTIATING/HANDLING/HANDLED/FAILED) with handler_epoch fencing.',
            'inputSchema': {
                'type': 'object',
                'required': ['message_id', 'decision'],
                'properties': {
                    'message_id': {'type': 'string'},
                    'recipient': {'type': 'string'},
                    'decision': {'type': 'string', 'enum': ['ACCEPTED', 'DECLINED', 'NEGOTIATING', 'HANDLING', 'HANDLED', 'FAILED']},
                    'reason': {'type': 'string'},
                    'handler_epoch': {'type': 'integer', 'minimum': 0},
                },
            },
        },
        {
            'name': 'coord_objection_raise',
            'description': 'Raise a structured G2 objection visible to users (cannot be hidden by Chief).',
            'inputSchema': {
                'type': 'object',
                'required': ['severity', 'claim', 'evidence_refs', 'minimal_check'],
                'properties': {
                    'severity': {'type': 'string', 'enum': ['INFO', 'MINOR', 'MATERIAL', 'BLOCKING']},
                    'claim': {'type': 'string'},
                    'evidence_refs': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                    'impact_refs': {'type': 'array', 'items': {'type': 'string'}},
                    'minimal_check': {'type': 'string'},
                    'review_id': {'type': 'string'},
                    'candidate_ref': {'type': 'string'},
                    'notify_recipients': {'type': 'array', 'items': {'type': 'string'}},
                },
            },
        },
        {
            'name': 'coord_objection_list',
            'description': 'List objections for the bound project (user-visible; DEFERRED stays visible under open_only).',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'open_only': {'type': 'boolean'},
                    'severity': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_objection_respond',
            'description': 'Record a reasoned disposition for an objection (preserves original claim).',
            'inputSchema': {
                'type': 'object',
                'required': ['objection_id', 'disposition', 'reason'],
                'properties': {
                    'objection_id': {'type': 'string'},
                    'disposition': {'type': 'string', 'enum': ['ACKNOWLEDGED', 'ACCEPTED', 'PARTIAL', 'REJECTED', 'DEFERRED']},
                    'reason': {'type': 'string'},
                    'evidence_refs': {'type': 'array', 'items': {'type': 'string'}},
                },
            },
        },
        {
            'name': 'coord_task_list',
            'description': 'List read-only task projections for the bound project.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'state': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_task_show',
            'description': 'Show a task projection and build receipts for the bound project.',
            'inputSchema': {
                'type': 'object',
                'required': ['task_id'],
                'properties': {'task_id': {'type': 'string'}},
            },
        },
        {
            'name': 'coord_events_query',
            'description': 'Paginate runtime event projections for the bound project.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'goal_id': {'type': 'string'},
                    'after_seq': {'type': 'integer', 'minimum': 0},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_decisions',
            'description': 'Read projected authoritative decision references for the bound project.',
            'inputSchema': {
                'type': 'object',
                'properties': {'scope_ref': {'type': 'string'}},
            },
        },
        {
            'name': 'coord_review_list',
            'description': 'List deterministic review scheduler requests for the bound project.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'scope_key': {'type': 'string'},
                    'status': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                },
            },
        },
        {
            'name': 'coord_review_request',
            'description': 'Request a deterministic review in observe mode (does not self-approve or spawn arbitrary agents).',
            'inputSchema': {
                'type': 'object',
                'required': ['scope_key'],
                'properties': {
                    'scope_key': {'type': 'string'},
                    'trigger_type': {'type': 'string'},
                    'evidence_digest': {'type': 'string'},
                    'issue_id': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_dag_status',
            'description': 'Inspect R3 opt-in coord_tasks DAG state.',
            'inputSchema': {'type': 'object', 'properties': {}},
        },
        {
            'name': 'coord_policy_status',
            'description': 'Read-only status of the active operator Decision Policy (3 orthogonal axes + behavioral requirements).',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'policy_id': {'type': 'string'},
                    'operation': {'type': 'string'},
                    'scope_level': {'type': 'string', 'enum': ['project', 'goal', 'task']},
                    'scope_ref': {'type': 'string'},
                    'worktree_id': {'type': 'string'},
                    'review_depth': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_policy_decision_submit',
            'description': 'Controlled shell-free submission channel for verified Decision Expert formal decisions under active operator policy.',
            'inputSchema': {
                'type': 'object',
                'required': ['decision_id', 'revision', 'scope_level', 'scope_ref', 'operation', 'selected', 'dispatch_receipt_id', 'evidence_refs'],
                'properties': {
                    'decision_id': {'type': 'string'},
                    'revision': {'type': 'integer', 'minimum': 1},
                    'scope_level': {'type': 'string', 'enum': ['project', 'goal', 'task']},
                    'scope_ref': {'type': 'string'},
                    'operation': {'type': 'string'},
                    'selected': {'type': 'string'},
                    'dispatch_receipt_id': {'type': 'string'},
                    'evidence_refs': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                    'worktree_id': {'type': 'string'},
                    'candidate_ref': {'type': 'string'},
                    'supersedes': {'type': 'string'},
                    'expected_revision': {'type': 'integer', 'minimum': 0},
                    'policy_id': {'type': 'string'},
                },
            },
        },
        {
            'name': 'coord_context_pack',
            'description': 'Build a bounded Context Pack snapshot for the bound project.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'task_id': {'type': 'string'},
                    'goal_id': {'type': 'string'},
                    'scope_ref': {'type': 'string'},
                },
            },
        },
    ]
    if mode == 'monitor':
        return [t for t in all_tools if t['name'] in READONLY_MCP_TOOLS]
    if actor_role is not None and actor_role != 'decision-expert':
        return [t for t in all_tools if t['name'] != 'coord_policy_decision_submit']
    return all_tools


def dispatch_tool(home, project_id, actor_instance, actor_role, name, args, *, mode='execution'):
    a = args or {}
    if mode == 'monitor' and name not in READONLY_MCP_TOOLS:
        raise PermissionError(f'MONITOR_READONLY_VIOLATION: tool {name!r} is forbidden in monitor mode')
    # Strictly ignore any caller-supplied project_id/sender/actor override!
    if name == 'coord_panel_snapshot':
        from .tui_view import build_panel_snapshot
        return build_panel_snapshot(
            home, project_id,
            view=a.get('view'),
            limit=int(a.get('limit', 10)),
            cursor=int(a.get('cursor', 0)),
        )
    if name == 'coord_blackboard_list':
        from .tui_view import build_panel_snapshot
        snap = build_panel_snapshot(home, project_id, view='blackboard', limit=int(a.get('limit', 20)))
        return dict(status=snap['status'], project_id=project_id, blackboard=snap['views'].get('blackboard', {}), read_only=True)
    if name == 'coord_conflicts':
        return check_write_conflicts(home, project_id)
    if name == 'coord_inbox':
        return inbox(home, project_id, actor_instance,
                     pending_only=bool(a.get('pending_only', False)),
                     after_seq=int(a.get('after_seq', 0)),
                     kind=a.get('kind'), limit=int(a.get('limit', 20)))
    if name == 'coord_send':
        return send_message(home, project_id,
                            sender_instance=actor_instance, sender_role=actor_role,
                            recipients=a['recipients'], kind=a['kind'],
                            subject=a['subject'], body=a['body'],
                            thread_id=a.get('thread_id'), message_id=a.get('message_id'))
    if name == 'coord_ack':
        rcpt = a.get('recipient') or actor_instance
        return ack_message(
            home, project_id, a['message_id'], rcpt,
            note=a.get('note'),
            handler_session=actor_instance if (a.get('recipient') or a.get('handler_epoch') is not None) else None,
            handler_epoch=a.get('handler_epoch'),
        )
    if name == 'coord_mail_claim_handler':
        return claim_member_message_handler(
            home, project_id, a['message_id'],
            member_id=a['member_id'], handler_session=actor_instance,
        )
    if name == 'coord_mail_respond':
        rcpt = a.get('recipient') or actor_instance
        return respond_task_request(
            home, project_id, a['message_id'], rcpt,
            decision=a['decision'], responder_role=actor_role,
            reason=a.get('reason') or '',
            handler_session=actor_instance if (a.get('recipient') or a.get('handler_epoch') is not None) else None,
            handler_epoch=a.get('handler_epoch'),
        )
    if name == 'coord_objection_raise':
        return raise_objection(home, project_id,
                               raised_by_role=actor_role, raised_by_session=actor_instance,
                               severity=a['severity'], claim=a['claim'],
                               evidence_refs=a['evidence_refs'],
                               impact_refs=a.get('impact_refs') or (),
                               minimal_check=a['minimal_check'],
                               review_id=a.get('review_id'),
                               candidate_ref=a.get('candidate_ref'),
                               notify_recipients=a.get('notify_recipients') or ())
    if name == 'coord_objection_list':
        return list_objections(home, project_id,
                               open_only=bool(a.get('open_only', False)),
                               severity=a.get('severity'), limit=int(a.get('limit', 20)))
    if name == 'coord_objection_respond':
        return respond_objection(home, project_id, a['objection_id'],
                                 disposition=a['disposition'],
                                 responder_role=actor_role, responder_session=actor_instance,
                                 reason=a['reason'], evidence_refs=a.get('evidence_refs') or ())
    if name == 'coord_task_list':
        return task_list(home, project_id, state=a.get('state'), limit=int(a.get('limit', 20)))
    if name == 'coord_task_show':
        return task_show(home, project_id, a['task_id'])
    if name == 'coord_events_query':
        return events_query(home, project_id,
                            task_id=a.get('task_id'), goal_id=a.get('goal_id'),
                            after_seq=int(a.get('after_seq', 0)), limit=int(a.get('limit', 20)))
    if name == 'coord_decisions':
        return list_decision_refs(home, project_id, scope_ref=a.get('scope_ref'))
    if name == 'coord_policy_status':
        if a.get('operation'):
            return evaluate_decision_route(
                home, project_id,
                operation=a['operation'],
                scope_level=a.get('scope_level') or 'goal',
                scope_ref=a.get('scope_ref'),
                worktree_id=a.get('worktree_id'),
                caller_session=actor_instance,
                review_depth=a.get('review_depth') or 'L2',
                policy_id=a.get('policy_id'),
            )
        return active_decision_policy(home, project_id, policy_id=a.get('policy_id'))
    if name == 'coord_policy_decision_submit':
        if actor_role != 'decision-expert':
            raise PermissionError(
                f'UNAUTHORIZED_DECIDER_ROLE: coord_policy_decision_submit is restricted to decision-expert, got {actor_role!r}'
            )
        return submit_policy_decision(
            home, project_id,
            decider_session=actor_instance,
            decision_id=a['decision_id'],
            revision=int(a['revision']),
            scope_level=a['scope_level'],
            scope_ref=a['scope_ref'],
            operation=a['operation'],
            selected=a['selected'],
            dispatch_receipt_id=a['dispatch_receipt_id'],
            evidence_refs=a['evidence_refs'],
            worktree_id=a.get('worktree_id'),
            candidate_ref=a.get('candidate_ref'),
            supersedes=a.get('supersedes'),
            expected_revision=a.get('expected_revision'),
            policy_id=a.get('policy_id'),
        )
    if name == 'coord_review_list':
        return review_list(home, project_id, scope_key=a.get('scope_key'),
                           status=a.get('status'), limit=int(a.get('limit', 20)))
    if name == 'coord_review_request':
        # MCP review requests ALWAYS run in observe mode (never self-escalate to enforce).
        return review_tick(home, project_id, a['scope_key'],
                           trigger_type=a.get('trigger_type') or 'MANUAL',
                           evidence_digest=a.get('evidence_digest'),
                           issue_id=a.get('issue_id'),
                           claimed_by=actor_instance,
                           config={'mode': 'observe'}, bridge_verified=False)
    if name == 'coord_dag_status':
        return dag_status(home, project_id)
    if name == 'coord_context_pack':
        from .context_pack import build_context_pack
        return build_context_pack(home, project_id,
                                  task_id=a.get('task_id'), goal_id=a.get('goal_id'),
                                  scope_ref=a.get('scope_ref'))
    raise ValueError(f'unknown MCP tool: {name}')


def serve_stdio(home, project_id, actor_instance, actor_role, *, mode='execution'):
    """Run newline-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get('id')
            method = req.get('method')
            params = req.get('params') or {}
            if method == 'initialize':
                resp = {
                    'jsonrpc': '2.0', 'id': req_id,
                    'result': {
                        'protocolVersion': PROTOCOL_VERSION,
                        'capabilities': {'tools': {}},
                        'serverInfo': {'name': 'tt-coord-mcp', 'version': '0.2.0', 'mode': mode},
                    },
                }
            elif method == 'notifications/initialized':
                continue
            elif method == 'tools/list':
                resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': _tool_defs(mode=mode, actor_role=actor_role)}}
            elif method == 'tools/call':
                name = params.get('name')
                arguments = params.get('arguments') or {}
                try:
                    out = dispatch_tool(home, project_id, actor_instance, actor_role, name, arguments, mode=mode)
                    resp = {
                        'jsonrpc': '2.0', 'id': req_id,
                        'result': {
                            'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False)}],
                            'isError': False,
                        },
                    }
                except (PermissionError, ValueError, KeyError, TypeError) as exc:
                    resp = {
                        'jsonrpc': '2.0', 'id': req_id,
                        'result': {
                            'content': [{'type': 'text', 'text': json.dumps({'status': 'ERROR', 'error': str(exc)}, ensure_ascii=False)}],
                            'isError': True,
                        },
                    }
            else:
                resp = {
                    'jsonrpc': '2.0', 'id': req_id,
                    'error': {'code': -32601, 'message': f'Method not found: {method}'},
                }
        except Exception as exc:  # noqa: BLE001
            resp = {
                'jsonrpc': '2.0', 'id': req_id,
                'error': {'code': -32603, 'message': str(exc)},
            }
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
        sys.stdout.flush()
