"""P7/v1.4: Read-Only Monitor Chief Control Panel & Watch CLI (`tools/tt panel`) per §5 C2–C5.

Guarantees:
  - Strictly read-only (NEVER writes SQLite, NEVER ACKs messages, NEVER creates Context Packs, NEVER invokes LLM).
  - Exact SQL counts for open/blocking/material objections & pending reviews (pagination NEVER hides severe items, MC-C04).
  - Covers all 7 original views + blackboard + ownership sub-views:
      overview_agents, task_dag, memory, review, blackboard, ownership, fork_swarm, runtime_storage, events
  - Never reports green/OK when DB is degraded, missing, stale, or has open blocking/material objections.
  - Supports `--watch` incremental cursor polling with bounded interval & idle/error backoff (ZERO LLM calls).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import time

from .experiments import list_experiments
from .review_scheduler import review_list
from .storage import storage_status
from .store import (
    DEFAULT_STALE_AFTER_SECONDS,
    SCHEMA_VERSION,
    agent_list,
    connect,
    coord_home,
    doctor,
    events_query,
    project_status,
    sanitize_untrusted_text,
    stable_id,
    task_list,
    utc_now,
)
from .tasks import check_write_conflicts, dag_status, list_decision_refs

PANEL_VIEWS = (
    'all',
    'overview_agents',
    'task_dag',
    'memory',
    'review',
    'blackboard',
    'ownership',
    'fork_swarm',
    'runtime_storage',
    'events',
)


def _exact_read_snapshot_extras(home, pid, *, limit=10):
    """Single read-only transaction fetching exact counts, severity-ordered objections, and blackboard posts."""
    con = connect(home, readonly=True)
    try:
        open_obj_total = con.execute(
            "SELECT COUNT(*) FROM objections WHERE project_id=? AND status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED')",
            (pid,),
        ).fetchone()[0]
        blocking_obj_total = con.execute(
            "SELECT COUNT(*) FROM objections WHERE project_id=? AND status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED') "
            "AND severity IN ('BLOCKING', 'MATERIAL')",
            (pid,),
        ).fetchone()[0]
        severe_rows = [dict(r) for r in con.execute(
            "SELECT * FROM objections WHERE project_id=? AND status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED') "
            "ORDER BY CASE severity WHEN 'BLOCKING' THEN 0 WHEN 'MATERIAL' THEN 1 WHEN 'MINOR' THEN 2 ELSE 3 END, "
            "created_at DESC, objection_id LIMIT ?",
            (pid, limit),
        ).fetchall()]
        for r in severe_rows:
            r['evidence_refs'] = json.loads(r.pop('evidence_refs_json') or '[]')
            r['impact_refs'] = json.loads(r.pop('impact_refs_json') or '[]')
            raw_resp = r.pop('response_evidence_refs_json', None)
            r['response_evidence_refs'] = json.loads(raw_resp) if raw_resp else []
            r['claim'] = sanitize_untrusted_text(r.get('claim', ''), 256)

        pending_reviews = con.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? AND status NOT IN ('COMPLETED')",
            (pid,),
        ).fetchone()[0]

        bb_total = con.execute(
            "SELECT COUNT(*) FROM mailbox_messages WHERE project_id=? "
            "AND (visibility='blackboard' OR kind IN ('OBSERVATION', 'PROPOSAL', 'OBJECTION', 'ESCALATION'))",
            (pid,),
        ).fetchone()[0]
        bb_rows = [dict(r) for r in con.execute(
            "SELECT seq, message_id, thread_id, parent_message_id, correlation_id, topic, scope_level, "
            "scope_ref, severity, visibility, goal_id, task_id, kind, sender_instance, sender_role, "
            "subject, body_json, authority_origin, ref_decision_id, ref_review_id, created_at "
            "FROM mailbox_messages WHERE project_id=? "
            "AND (visibility='blackboard' OR kind IN ('OBSERVATION', 'PROPOSAL', 'OBJECTION', 'ESCALATION')) "
            "ORDER BY seq DESC LIMIT ?",
            (pid, limit),
        ).fetchall()]
        for b in bb_rows:
            b['subject'] = sanitize_untrusted_text(b.get('subject', ''), 180)
            b['body_preview'] = sanitize_untrusted_text(b.pop('body_json', ''), 240)

        unread_mailbox = con.execute(
            "SELECT COUNT(*) FROM mailbox_recipients WHERE project_id=? AND delivery_status='PENDING'",
            (pid,),
        ).fetchone()[0]

        pending_recovery = con.execute(
            "SELECT COUNT(*) FROM recovery_requests WHERE project_id=? AND status='WAIT_APPROVAL'",
            (pid,),
        ).fetchone()[0]

        # v1.6.3 P0-F: Deterministic read-only Decision Proposal & Dispatch lifecycle projection (zero LLM)
        proposals_by_status = {}
        recent_proposals = []
        has_prop_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_proposals'"
        ).fetchone()
        if has_prop_tbl:
            for st_row in con.execute(
                'SELECT status, COUNT(*) AS cnt FROM decision_proposals WHERE project_id=? GROUP BY status',
                (pid,),
            ).fetchall():
                proposals_by_status[st_row['status']] = st_row['cnt']
            for pr in con.execute(
                'SELECT proposal_id, decision_id, requested_revision, scope_level, scope_ref, '
                'selected, decider_session, dispatch_id, attempt_no, completion_status, status, '
                'reason_code, captured_at, activated_decision_rev '
                'FROM decision_proposals WHERE project_id=? ORDER BY captured_at DESC LIMIT ?',
                (pid, limit),
            ).fetchall():
                d = dict(pr)
                if d['status'] == 'CAPTURED':
                    d['next_action'] = (
                        'enable_dispatch_sync_or_review_receipt'
                        if not d.get('dispatch_id')
                        else f"tt coord decision-ref submit --project {pid} --proposal-id {d['proposal_id']}"
                    )
                elif d['status'] == 'ACTIVATED':
                    d['next_action'] = 'ready_for_builder_or_verification'
                else:
                    d['next_action'] = 'inspect_proposal_rejection_or_re_deliberate'
                recent_proposals.append(d)

        dispatch_counts = {}
        for dr in con.execute(
            'SELECT state, COUNT(*) AS cnt FROM dispatch_attempts WHERE project_id=? GROUP BY state',
            (pid,),
        ).fetchall():
            dispatch_counts[dr['state']] = dr['cnt']

        return dict(
            open_objections_total=open_obj_total,
            blocking_objections_total=blocking_obj_total,
            open_objections_page=severe_rows,
            pending_reviews_total=pending_reviews,
            blackboard_total=bb_total,
            blackboard_posts=bb_rows,
            unread_mailbox_total=unread_mailbox,
            pending_recovery_total=pending_recovery,
            proposals_by_status=proposals_by_status,
            proposals_total=sum(proposals_by_status.values()),
            recent_proposals=recent_proposals,
            dispatch_counts=dispatch_counts,
        )
    finally:
        con.close()


def build_panel_snapshot(home, project_id, *, view=None, limit=10, cursor=0,
                         stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS, now_iso=None):
    """Build a strictly read-only deterministic snapshot for Monitor Chief / CLI / MCP / TUI (C2)."""
    pid = stable_id(project_id, 'project_id')
    lim = max(1, min(100, int(limit)))
    cur = max(0, int(cursor))
    try:
        db_doc = doctor(home)
    except Exception as exc:  # noqa: BLE001
        return dict(
            snapshot_schema_version=2,
            status='UNAVAILABLE',
            stale=True,
            read_only=True,
            authority='read_only_projection',
            project_id=pid,
            observed_at=utc_now(),
            event_cursor=cur,
            error=str(exc),
            views={},
            render={'mode': 'chat_snapshot', 'live': False, 'reason': 'coord_unavailable'},
        )

    ps = project_status(home, pid)
    ag = agent_list(home, pid, limit=lim, stale_after_seconds=stale_after_seconds, now_iso=now_iso)
    t_proj = task_list(home, pid, limit=lim)
    dag = dag_status(home, pid)
    decs = list_decision_refs(home, pid)
    revs = review_list(home, pid, limit=lim)
    exps = list_experiments(home, pid)
    evs = events_query(home, pid, after_seq=cur, limit=lim)
    stor = storage_status(home, project_id=pid)
    own_conflicts = check_write_conflicts(home, pid)
    extras = _exact_read_snapshot_extras(home, pid, limit=lim)

    from .policy import active_decision_policy
    pol_res = active_decision_policy(home, pid, now_iso=now_iso)
    active_pol = pol_res.get('policy') if pol_res.get('status') == 'ACTIVE' else None

    approved_human = [
        d for d in decs['decisions']
        if d['status'] == 'APPROVED' and d.get('trust_status', 'VERIFIED_HUMAN') == 'VERIFIED_HUMAN'
    ]
    approved_policy = [
        d for d in decs['decisions']
        if d['status'] == 'APPROVED' and d.get('trust_status') == 'POLICY_AUTHORIZED'
        and active_pol is not None
        and d.get('policy_id') == active_pol['policy_id']
        and int(d.get('policy_revision') or 0) == int(active_pol['policy_revision'])
        and d.get('policy_digest') == active_pol['policy_digest']
    ]
    approved_verified = approved_human + approved_policy
    quarantined_decs = [
        d for d in decs['decisions']
        if d.get('trust_status') not in (None, 'VERIFIED_HUMAN', 'POLICY_AUTHORIZED')
    ]
    rev_lifecycle = {'due': 0, 'dispatched': 0, 'completed': 0, 'failed': 0}
    for rr in revs['reviews']:
        st = (rr.get('status') or '').upper()
        if st in ('DUE', 'NOT_DISPATCHED'):
            rev_lifecycle['due'] += 1
        elif st in ('CLAIMED', 'DISPATCHED', 'RUNNING'):
            rev_lifecycle['dispatched'] += 1
        elif st == 'COMPLETED':
            rev_lifecycle['completed'] += 1
        elif st in ('FAILED', 'RESULT_UNKNOWN', 'BLOCKED'):
            rev_lifecycle['failed'] += 1

    stale_cursors = db_doc.get('stale_or_degraded_cursors') or []
    is_degraded = (
        db_doc.get('status') != 'OK'
        or bool(stale_cursors)
        or stor['status'] in ('SOFT_LIMIT', 'CRITICAL')
        or evs.get('reset_required', False)
    )
    failed_dispatches = int(extras['dispatch_counts'].get('DISPATCH_FAILED', 0)) + int(extras['dispatch_counts'].get('DISPATCH_UNKNOWN', 0))
    pending_proposals = int(extras['proposals_by_status'].get('CAPTURED', 0))
    needs_attention = (
        extras['blocking_objections_total'] > 0
        or own_conflicts['conflict_count'] > 0
        or extras['pending_recovery_total'] > 0
        or (ag['coverage'].get('conflict_count') or 0) > 0
        or failed_dispatches > 0
    )
    overall = 'DEGRADED' if is_degraded else ('ATTENTION_REQUIRED' if needs_attention else 'OK')

    blackboard_sub = {
        'posts': extras['blackboard_posts'],
        'total_posts': extras['blackboard_total'],
        'unread': extras['unread_mailbox_total'],
        'truncated': extras['blackboard_total'] > len(extras['blackboard_posts']),
    }
    ownership_sub = {
        'active_intents': own_conflicts['active_intents'],
        'conflicts': own_conflicts['conflicts'],
        'conflict_count': own_conflicts['conflict_count'],
    }
    all_views = {
        'overview_agents': {
            'project': ps['project'],
            'worktrees': ps['worktrees'],
            'agents': ag['agents'],
            'total_agents': ag['total_agents'],
            'sessions': ag['sessions'],
            'coverage': ag['coverage'],
            'source_health': db_doc.get('source_health', 'UNKNOWN'),
        },
        'task_dag': {
            'authority': 'coord_projection_opt_in',
            'coord_tasks': dag['tasks'],
            'legacy_projections': t_proj['tasks'],
            'task_counts': ps['task_counts'],
            'ownership': ownership_sub,
        },
        'memory': {
            'approved_decisions': approved_verified,
            'approved_decisions_total': len(approved_verified),
            'decision_breakdown': {
                'verified_human': len(approved_human),
                'policy_authorized': len(approved_policy),
                'quarantined': len(quarantined_decs),
            },
            'active_policy': {
                'policy_id': active_pol['policy_id'],
                'policy_revision': active_pol['policy_revision'],
                'autonomy': active_pol['autonomy'],
                'risk_appetite': active_pol['risk_appetite'],
                'arch_priority': active_pol['arch_priority'],
                'status': 'ACTIVE',
            } if active_pol else None,
            'quarantined_decisions_count': len(quarantined_decs),
            'total_decisions': len(decs['decisions']),
            'open_objections_count': extras['open_objections_total'],
            'blocking_objections_count': extras['blocking_objections_total'],
        },
        'review': {
            'pending_human': extras['pending_reviews_total'],
            'open_material_objections': extras['blocking_objections_total'],
            'lifecycle': rev_lifecycle,
            'requests': revs['reviews'],
            'decision_proposals': {
                'total': extras['proposals_total'],
                'by_status': extras['proposals_by_status'],
                'pending_activation': pending_proposals,
                'recent': extras['recent_proposals'],
            },
            'dispatch_summary': extras['dispatch_counts'],
            'open_objections': extras['open_objections_page'],
            'truncated': extras['open_objections_total'] > len(extras['open_objections_page']),
            'blackboard': blackboard_sub,
        },
        'fork_swarm': {
            'experiments': exps['experiments'],
        },
        'runtime_storage': {
            'db_health': db_doc.get('db_health'),
            'source_health': db_doc.get('source_health'),
            'stale_cursors': stale_cursors,
            'pending_recovery_requests': extras['pending_recovery_total'],
            'storage': stor,
        },
        'events': {
            'recent': evs['events'],
            'next_cursor': evs['next_cursor'],
            'min_available_seq': evs['min_available_seq'],
            'max_seq': evs['max_seq'],
            'reset_required': evs['reset_required'],
        },
    }
    sub_views = {'blackboard': blackboard_sub, 'ownership': ownership_sub}

    selected_views = all_views
    if view and view != 'all':
        if view in all_views:
            selected_views = {view: all_views[view]}
        elif view in sub_views:
            selected_views = {view: sub_views[view]}

    return dict(
        snapshot_schema_version=2,
        status=overall,
        stale=is_degraded,
        read_only=True,
        authority='read_only_projection',
        embedded_tui=False,
        fallback_mode='cli_panel',
        project_id=pid,
        schema_version=SCHEMA_VERSION,
        observed_at=utc_now(),
        event_cursor=evs['next_cursor'],
        health=dict(
            status=overall,
            db_health=db_doc.get('db_health', 'UNKNOWN'),
            source_health=db_doc.get('source_health', 'UNKNOWN'),
            stale=is_degraded,
            stale_cursors_count=len(stale_cursors),
        ),
        coverage=ag['coverage'],
        views=selected_views,
        sub_views=sub_views,
        render={'mode': 'chat_snapshot', 'live': False, 'reason': 'snapshot_only'},
    )


def render_panel_text(snap, *, width=80, view=None):
    w = max(40, int(width))
    sep = '=' * min(w, 80)
    cov = snap.get('coverage') or {}
    lines = [
        sep,
        f"ThinkTank Panel | project={snap['project_id']} | status={snap['status']} | stale={snap['stale']}",
        f"observed={snap['observed_at']} | cursor={snap.get('event_cursor', 0)} | chiefs={cov.get('observed_active_chiefs', '?')}/{cov.get('registered_chiefs', '?')} | monitors={cov.get('monitor_observers', 0)}",
        sep,
    ]
    v = snap.get('views') or {}
    if not v:
        lines.append(f"ERROR: {snap.get('error', 'coord database unavailable')}")
        return '\n'.join(lines)

    if 'overview_agents' in v:
        ov = v['overview_agents']
        lines.append(f"[1. Overview]   worktrees={len(ov['worktrees'])} agents={ov.get('total_agents', len(ov['agents']))} sessions={len(ov['sessions'])} source={ov['source_health']}")
        for a in ov['agents'][:8]:
            age = f"{a['heartbeat_age_seconds']}s" if a.get('heartbeat_age_seconds') is not None else 'n/a'
            tag = ' [RO-MON]' if a.get('read_only') else ''
            lines.append(f"  - {a['agent_instance_id']} ({a['role']}{tag}) status={a.get('display_status', a.get('status'))} age={age}")
    if 'task_dag' in v:
        td = v['task_dag']
        lines.append(f"[2. Task/DAG]   coord_tasks={len(td['coord_tasks'])} (opt-in) legacy_proj={len(td['legacy_projections'])}")
    if 'memory' in v:
        mem = v['memory']
        lines.append(f"[3. Memory]     verified_decisions={mem['approved_decisions_total']} quarantined={mem.get('quarantined_decisions_count', 0)} open_obj={mem['open_objections_count']} blocking={mem['blocking_objections_count']}")
    if 'review' in v:
        rv = v['review']
        lines.append(f"[4. Review]     pending={rv['pending_human']} open_material_exact={rv['open_material_objections']} page_items={len(rv['open_objections'])}")
    bb = v.get('blackboard') or (snap.get('sub_views') or {}).get('blackboard')
    if bb and (view in (None, 'all', 'blackboard')):
        lines.append(f"[5. Blackboard] posts={bb['total_posts']} unread_mailbox={bb['unread']}")
    ow = v.get('ownership') or (snap.get('sub_views') or {}).get('ownership')
    if ow and (view in (None, 'all', 'ownership')):
        lines.append(f"[6. Ownership]  active_intents={len(ow['active_intents'])} conflicts={ow['conflict_count']}")
    if 'fork_swarm' in v:
        fs = v['fork_swarm']
        lines.append(f"[7. Fork]       experiments={len(fs['experiments'])}")
    if 'runtime_storage' in v:
        rs = v['runtime_storage']
        lines.append(f"[8. Storage]    db={rs['db_health']} pressure={rs['storage']['status']} active_B={rs['storage']['bytes']['active_total']} wal_B={rs['storage']['bytes']['coord_wal']}")
    if 'events' in v:
        ev = v['events']
        lines.append(f"[9. Events]     recent={len(ev['recent'])} next_cursor={ev['next_cursor']} reset_required={ev.get('reset_required', False)}")
    lines.append(sep)
    return '\n'.join(line[:w] for line in lines)


def render_panel_markdown(snap, *, view=None):
    """Render deterministic Markdown team snapshot for in-chat Monitor Chief `/tt-panel` (C3)."""
    cov = snap.get('coverage') or {}
    out = [
        f"### THINK TANK / `{snap['project_id']}` (`authority={snap.get('authority', 'read_only_projection')}`)",
        f"- **Health**: `{snap['status']}` (stale=`{snap['stale']}`) | **Active Chiefs**: `{cov.get('observed_active_chiefs', 'UNKNOWN')}/{cov.get('registered_chiefs', 'UNKNOWN')}` | **Stale**: `{cov.get('stale_count', 0)}` | **Monitors**: `{cov.get('monitor_observers', 0)}`",
        f"- **Observed**: `{snap['observed_at']}` | **Event Cursor**: `{snap.get('event_cursor', 0)}` | **Mode**: `{snap.get('render', {}).get('mode', 'chat_snapshot')}`",
    ]
    v = snap.get('views') or {}
    if not v:
        out.append(f"\n> **UNAVAILABLE**: {snap.get('error', 'coord database unavailable')}")
        return '\n'.join(out)

    if 'overview_agents' in v:
        ov = v['overview_agents']
        out.append('\n#### Agents & Sessions')
        out.append('| Instance | Role | Mode | Status | Heartbeat Age | Worktree |')
        out.append('| --- | --- | --- | --- | --- | --- |')
        for a in ov['agents']:
            age = f"{a['heartbeat_age_seconds']}s" if a.get('heartbeat_age_seconds') is not None else 'UNKNOWN'
            out.append(
                f"| `{a['agent_instance_id']}` | `{a['role']}` | `{a.get('mode', 'execution')}` "
                f"| `{a.get('display_status', a.get('status'))}` | {age} | `{a.get('worktree_id') or '-'}` |"
            )
        if not ov['agents']:
            out.append('| *(none registered)* | - | - | - | - | - |')

    if 'review' in v:
        rv = v['review']
        out.append(f"\n#### Decisions & Objections (Exact Counts)")
        out.append(f"- **Pending Reviews**: `{rv['pending_human']}` | **Open Material/Blocking Objections (Exact)**: `{rv['open_material_objections']}`")
        for o in rv['open_objections'][:5]:
            out.append(f"  - `[{o['severity']}]` `{o['objection_id']}` ({o['status']} by `{o['raised_by_role']}`): {o['claim']}")

    ow = v.get('ownership') or (snap.get('sub_views') or {}).get('ownership')
    if ow and (view in (None, 'all', 'ownership')):
        if ow['conflicts']:
            out.append(f"\n#### File Intent Conflicts (`{ow['conflict_count']}`)")
            for c in ow['conflicts']:
                out.append(
                    f"- Worktree `{c['worktree_id']}` paths `{', '.join(c['overlapping_paths'])}`: "
                    f"`{c['party_a']['owner_agent']}:{c['party_a']['task_id']}` vs `{c['party_b']['owner_agent']}:{c['party_b']['task_id']}`"
                )
        else:
            out.append(f"\n#### Ownership: `{len(ow['active_intents'])}` active intent(s), `0` conflicts")

    bb = v.get('blackboard') or (snap.get('sub_views') or {}).get('blackboard')
    if bb and (view in (None, 'all', 'blackboard')):
        out.append(f"\n#### Blackboard (`{bb['total_posts']}` posts, `{bb['unread']}` unread mailbox items)")
        for p in bb['posts'][:5]:
            out.append(f"- `#{p['seq']}` `[{p['kind']}]` **{p['subject']}** (by `{p['sender_instance']}`)")

    if 'events' in v:
        ev = v['events']
        out.append(f"\n#### Recent Events (`cursor={ev['next_cursor']}`, `reset_required={ev.get('reset_required', False)}`)")
        for e in ev['recent'][-5:]:
            out.append(f"- `seq={e['seq']}` `{e['kind']}` session=`{e.get('session_id') or '-'}` task=`{e.get('task_id') or '-'}`")

    return '\n'.join(out)


def run_panel_watch(home, project_id, *, view='all', limit=10, cursor=0, interval=2.0,
                    max_ticks=None, max_seconds=None, fmt='json', width=80, sleep_fn=time.sleep):
    """Programmatic incremental watch loop with idle/error backoff and zero LLM calls (C5 / MC-C07)."""
    base_interval = max(0.05, min(10.0, float(interval)))
    cur_interval = base_interval
    cur = max(0, int(cursor))
    start = time.monotonic()
    ticks = 0
    stop_flag = False

    def _handle_stop(_sig, _frame):
        nonlocal stop_flag
        stop_flag = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
    except ValueError:
        pass  # non-main thread

    outputs = []
    try:
        while not stop_flag:
            snap = build_panel_snapshot(home, project_id, view=view, limit=limit, cursor=cur)
            snap['render'] = {'mode': 'cli_watch', 'live': True, 'interval_s': cur_interval, 'llm_calls': 0}
            new_cur = int(snap.get('event_cursor') or cur)
            if snap['status'] == 'UNAVAILABLE':
                cur_interval = min(30.0, cur_interval * 2.0)
            elif new_cur > cur:
                cur = new_cur
                cur_interval = base_interval
            else:
                cur_interval = min(15.0, max(base_interval, cur_interval * 1.5))

            if fmt == 'json':
                outputs.append(json.dumps(snap, ensure_ascii=False))
            elif fmt == 'markdown':
                outputs.append(render_panel_markdown(snap, view=view))
            else:
                outputs.append(render_panel_text(snap, width=width, view=view))

            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            if max_seconds is not None and (time.monotonic() - start) >= float(max_seconds):
                break
            sleep_fn(cur_interval)
    finally:
        try:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
        except ValueError:
            pass
    return outputs


def run_panel_cli(argv):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='tt panel', allow_abbrev=False)
    parser.add_argument('--project', required=True)
    parser.add_argument('--view', choices=list(PANEL_VIEWS), default='all')
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--cursor', type=int, default=0)
    parser.add_argument('--width', type=int, default=80)
    parser.add_argument('--format', dest='fmt', choices=['text', 'markdown', 'json'], default='text')
    parser.add_argument('--json', dest='as_json', action='store_true', default=False)
    parser.add_argument('--watch', action='store_true', default=False)
    parser.add_argument('--interval', type=float, default=2.0)
    parser.add_argument('--max-ticks', type=int, default=None)
    parser.add_argument('--max-seconds', type=float, default=None)
    args = parser.parse_args(argv)
    eff_fmt = 'json' if args.as_json else args.fmt
    try:
        home = coord_home()
        if args.watch:
            chunks = run_panel_watch(
                home, args.project, view=args.view, limit=args.limit, cursor=args.cursor,
                interval=args.interval, max_ticks=args.max_ticks, max_seconds=args.max_seconds,
                fmt=eff_fmt, width=args.width,
            )
            for ch in chunks:
                print(ch, flush=True)
            return 0
        snap = build_panel_snapshot(home, args.project, view=args.view, limit=args.limit, cursor=args.cursor)
        if eff_fmt == 'json':
            print(json.dumps(snap, ensure_ascii=False))
        elif eff_fmt == 'markdown':
            print(render_panel_markdown(snap, view=args.view))
        else:
            print(render_panel_text(snap, width=args.width, view=args.view))
        return 0 if snap['status'] != 'UNAVAILABLE' else 2
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        out = dict(status='UNAVAILABLE', stale=True, read_only=True, error=str(exc))
        print(json.dumps(out, ensure_ascii=False))
        return 2
