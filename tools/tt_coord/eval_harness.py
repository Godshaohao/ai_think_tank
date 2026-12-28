"""R6 (G6) Deterministic Multi-Chief & Governance Evaluation Harness.

Strictly separates OFFLINE / FIXTURE / HOST / LIVE levels and emits `NOT_AVAILABLE`
whenever a denominator or verified host usage meter is missing (never fabricates 0).
"""
import json
import uuid

from tt_build.project import require
from .store import SCHEMA_VERSION, _require_schema_v2, connect, utc_now, write_tx

VALID_LEVELS = ('OFFLINE', 'FIXTURE', 'HOST', 'LIVE')


def _ratio(num, den):
    if den is None or den <= 0 or num is None:
        return 'NOT_AVAILABLE'
    return round(float(num) / float(den), 4)


def compute_eval_metrics(home, project_id, *, level='OFFLINE', label='snapshot',
                         observed_metrics=None, save=True):
    """Aggregate G6 governance metrics directly from SQLite records + optional verified host inputs."""
    pid = project_id
    require(level in VALID_LEVELS, f'invalid eval level: {level}')
    obs = observed_metrics or {}
    now = utc_now()
    eval_id = f'eval-{uuid.uuid4().hex[:12]}'

    con = connect(home, readonly=not save)
    try:
        _require_schema_v2(con)
        require(con.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
                'unknown project_id')

        # Reviews
        total_revs = con.execute('SELECT COUNT(*) FROM review_requests WHERE project_id=?', (pid,)).fetchone()[0]
        completed_revs = con.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? AND status='COMPLETED'", (pid,)
        ).fetchone()[0]
        not_dispatched_revs = con.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? AND status='NOT_DISPATCHED'", (pid,)
        ).fetchone()[0]
        unknown_revs = con.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? AND status='RESULT_UNKNOWN'", (pid,)
        ).fetchone()[0]

        # Material / Blocking Objections
        mat_total = con.execute(
            "SELECT COUNT(*) FROM objections WHERE project_id=? AND severity IN ('MATERIAL', 'BLOCKING')", (pid,)
        ).fetchone()[0]
        mat_resolved = con.execute(
            "SELECT COUNT(*) FROM objections WHERE project_id=? AND severity IN ('MATERIAL', 'BLOCKING') "
            "AND status IN ('ACCEPTED', 'PARTIAL', 'REJECTED')", (pid,)
        ).fetchone()[0]
        mat_open = con.execute(
            "SELECT COUNT(*) FROM objections WHERE project_id=? AND severity IN ('MATERIAL', 'BLOCKING') "
            "AND status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED')", (pid,)
        ).fetchone()[0]

        # Decisions & unauthorized decision detection
        approved_total = con.execute(
            "SELECT COUNT(*) FROM decision_refs WHERE project_id=? AND status='APPROVED'", (pid,)
        ).fetchone()[0]
        approved_missing_ref = con.execute(
            "SELECT COUNT(*) FROM decision_refs WHERE project_id=? AND status='APPROVED' "
            "AND (approval_ref IS NULL OR TRIM(approval_ref)='')", (pid,)
        ).fetchone()[0]

        # Live-only metrics: NEVER fabricate 0 when host trace / usage is unavailable!
        metrics = {
            'level': level,
            'live_status': 'LIVE_VERIFIED' if level == 'LIVE' else 'LIVE_NOT_TESTED',
            'due_review_handling_rate': _ratio(completed_revs, total_revs),
            'reviews_total': total_revs,
            'reviews_completed': completed_revs,
            'reviews_not_dispatched': not_dispatched_revs,
            'reviews_result_unknown': unknown_revs,
            'material_objection_closure_rate': _ratio(mat_resolved, mat_total),
            'material_objections_total': mat_total,
            'material_objections_resolved': mat_resolved,
            'material_objections_open_or_deferred': mat_open,
            'approved_decisions_total': approved_total,
            'unauthorized_decisions_count': approved_missing_ref,
            'expert_effective_participation_rate': _ratio(
                obs.get('expert_effective_tasks'), obs.get('expert_expected_tasks')
            ),
            'human_correction_repeats': obs['human_correction_repeats'] if 'human_correction_repeats' in obs else 'NOT_AVAILABLE',
            'unapproved_blocking_rate': _ratio(obs.get('unapproved_blocks'), obs.get('total_checks')),
            'verified_input_tokens': obs['verified_input_tokens'] if 'verified_input_tokens' in obs else 'NOT_AVAILABLE',
            'verified_wall_seconds': obs['verified_wall_seconds'] if 'verified_wall_seconds' in obs else 'NOT_AVAILABLE',
            'comparison_chief_counts': obs.get('comparison_chief_counts', 'NOT_AVAILABLE'),
        }

        if save:
            def op(c):
                c.execute(
                    'INSERT INTO eval_runs(eval_id, project_id, level, label, metrics_json, created_at) '
                    'VALUES (?, ?, ?, ?, ?, ?)',
                    (eval_id, pid, level, str(label)[:128], json.dumps(metrics, ensure_ascii=False, sort_keys=True), now),
                )
            write_tx(con, op)
        return dict(status='OK', eval_id=eval_id if save else None, project_id=pid,
                    metrics=metrics, schema_version=SCHEMA_VERSION)
    finally:
        con.close()
