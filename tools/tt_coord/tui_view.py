"""P7: Read-Only TUI Control Panel & Fallback CLI (`tools/tt panel`) per v1.0 §10.1.

Covers all 7 required views via unified read-only projections (NEVER writes SQLite):
  1. overview_agents
  2. task_dag
  3. memory
  4. review
  5. fork_swarm
  6. runtime_storage
  7. events

Never shows green/OK when DB is degraded, missing, stale, or has open blocking objections.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3

from tt_build.project import require
from .context_pack import build_context_pack
from .experiments import list_experiments
from .mailbox import list_objections
from .review_scheduler import review_list
from .storage import storage_status
from .store import (
    SCHEMA_VERSION,
    agent_list,
    connect,
    coord_home,
    doctor,
    events_query,
    project_status,
    stable_id,
    task_list,
    utc_now,
)
from .tasks import dag_status, list_decision_refs


def build_panel_snapshot(home, project_id, *, limit=10):
    """Build a strictly read-only 7-view snapshot for TUI / CLI display."""
    pid = stable_id(project_id, 'project_id')
    lim = max(1, min(50, int(limit)))
    try:
        db_doc = doctor(home)
    except Exception as exc:  # noqa: BLE001
        return dict(
            status='UNAVAILABLE',
            stale=True,
            project_id=pid,
            observed_at=utc_now(),
            error=str(exc),
            views={},
        )

    ps = project_status(home, pid)
    ag = agent_list(home, pid, limit=lim)
    t_proj = task_list(home, pid, limit=lim)
    dag = dag_status(home, pid)
    decs = list_decision_refs(home, pid)
    objs = list_objections(home, pid, open_only=True, limit=lim)
    revs = review_list(home, pid, limit=lim)
    exps = list_experiments(home, pid)
    evs = events_query(home, pid, limit=lim)
    stor = storage_status(home, project_id=pid)

    blocking_objs = [o for o in objs['objections'] if o['severity'] in ('BLOCKING', 'MATERIAL')]
    stale_cursors = db_doc.get('stale_or_degraded_cursors') or []
    is_degraded = (
        db_doc.get('status') != 'OK'
        or bool(stale_cursors)
        or stor['status'] in ('SOFT_LIMIT', 'CRITICAL')
    )
    overall = 'DEGRADED' if is_degraded else ('ATTENTION_REQUIRED' if blocking_objs else 'OK')

    return dict(
        status=overall,
        stale=is_degraded,
        read_only=True,
        embedded_tui=False,
        fallback_mode='cli_panel',
        project_id=pid,
        schema_version=SCHEMA_VERSION,
        observed_at=utc_now(),
        views={
            'overview_agents': {
                'project': ps['project'],
                'worktrees': ps['worktrees'],
                'agents': ag['agents'],
                'sessions': ag['sessions'],
                'source_health': db_doc.get('source_health', 'UNKNOWN'),
            },
            'task_dag': {
                'coord_tasks': dag['tasks'],
                'legacy_projections': t_proj['tasks'],
                'task_counts': ps['task_counts'],
            },
            'memory': {
                'approved_decisions': [d for d in decs['decisions'] if d['status'] == 'APPROVED'],
                'total_decisions': len(decs['decisions']),
                'open_objections_count': len(objs['objections']),
                'blocking_objections_count': len(blocking_objs),
            },
            'review': {
                'requests': revs['reviews'],
                'open_objections': objs['objections'],
            },
            'fork_swarm': {
                'experiments': exps['experiments'],
            },
            'runtime_storage': {
                'db_health': db_doc.get('db_health'),
                'source_health': db_doc.get('source_health'),
                'stale_cursors': stale_cursors,
                'storage': stor,
            },
            'events': {
                'recent': evs['events'],
                'next_cursor': evs['next_cursor'],
            },
        },
    )


def render_panel_text(snap, *, width=80):
    w = max(40, int(width))
    sep = '=' * min(w, 80)
    lines = [
        sep,
        f"ThinkTank Panel | project={snap['project_id']} | status={snap['status']} | stale={snap['stale']}",
        f"observed={snap['observed_at']} | read_only=true | mode={snap.get('fallback_mode', 'cli_panel')}",
        sep,
    ]
    if not snap.get('views'):
        lines.append(f"ERROR: {snap.get('error', 'coord database unavailable')}")
        return '\n'.join(lines)

    v = snap['views']
    ov = v['overview_agents']
    lines.append(f"[1. Overview] worktrees={len(ov['worktrees'])} agents={len(ov['agents'])} sessions={len(ov['sessions'])} source_health={ov['source_health']}")
    td = v['task_dag']
    lines.append(f"[2. Task/DAG] coord_tasks={len(td['coord_tasks'])} legacy_proj={len(td['legacy_projections'])}")
    mem = v['memory']
    lines.append(f"[3. Memory]   approved_decisions={len(mem['approved_decisions'])} open_objections={mem['open_objections_count']} blocking={mem['blocking_objections_count']}")
    rv = v['review']
    lines.append(f"[4. Review]   requests={len(rv['requests'])} open_issues={len(rv['open_objections'])}")
    fs = v['fork_swarm']
    lines.append(f"[5. Fork]     experiments={len(fs['experiments'])}")
    rs = v['runtime_storage']
    lines.append(f"[6. Storage]  db={rs['db_health']} pressure={rs['storage']['status']} active_bytes={rs['storage']['bytes']['active_total']} wal_bytes={rs['storage']['bytes']['coord_wal']}")
    ev = v['events']
    lines.append(f"[7. Events]   recent={len(ev['recent'])} next_cursor={ev['next_cursor']}")
    lines.append(sep)
    return '\n'.join(line[:w] for line in lines)


def run_panel_cli(argv):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='tt panel', allow_abbrev=False)
    parser.add_argument('--project', required=True)
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--width', type=int, default=80)
    parser.add_argument('--json', dest='as_json', action='store_true', default=False)
    args = parser.parse_args(argv)
    try:
        home = coord_home()
        snap = build_panel_snapshot(home, args.project, limit=args.limit)
        if args.as_json:
            print(json.dumps(snap, ensure_ascii=False))
        else:
            print(render_panel_text(snap, width=args.width))
        return 0 if snap['status'] != 'UNAVAILABLE' else 2
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        out = dict(status='UNAVAILABLE', stale=True, error=str(exc))
        print(json.dumps(out, ensure_ascii=False))
        return 2
