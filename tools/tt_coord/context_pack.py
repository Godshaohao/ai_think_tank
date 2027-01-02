"""R5/P2 (G5) Bounded Paginated Context Pack, Content-Addressed Cache & LLM Wiki Linkage.

Guarantees (§5.2):
  - Never silently drops blocking objections or approved decisions behind a fixed LIMIT 10.
  - Reports exact `total`, `returned`, `has_more`, `next_cursor`, `blocking_count`,
    `omitted_categories`, and `budget_insufficient_for_required`.
  - Content-addressed cache invalidates immediately on any DB/Wiki mutation (never TTL-only).
  - Keeps `serialized_bytes` strictly distinct from verified host `tokens`.
"""
import json
import os
from pathlib import Path
import uuid

from tt_build.project import require
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    connect,
    open_regular_nofollow,
    sha256_bytes,
    stable_id,
    utc_now,
    write_tx,
)

DEFAULT_MAX_PACK_BYTES = 16 * 1024
DEFAULT_SECTION_LIMIT = 10


def _verify_wiki_ref(ref_path):
    """Validate a read-only Wiki/ADR reference pointer (never reads unapproved chat blobs)."""
    p = Path(ref_path)
    require(p.is_absolute() and '..' not in p.parts, f'wiki_ref must be canonical absolute: {ref_path}')
    fd, st = open_regular_nofollow(p)
    try:
        chunks = []
        while True:
            c = os.read(fd, 65536)
            if not c:
                break
            chunks.append(c)
        raw = b''.join(chunks)
    finally:
        os.close(fd)
    return dict(
        path=str(p),
        sha256=sha256_bytes(raw),
        bytes=st.st_size,
        authority='wiki_reference',
    )


def _section_page(total, items, offset, limit):
    returned = len(items)
    has_more = (offset + returned) < total
    return dict(
        total=total,
        returned=returned,
        offset=offset,
        limit=limit,
        has_more=has_more,
        next_cursor=(offset + returned) if has_more else None,
    )


def _compute_pack_body(c, pid, *, task_id=None, goal_id=None, scope_ref=None,
                       recipient=None, wiki_refs=(), max_bytes=DEFAULT_MAX_PACK_BYTES,
                       section_limit=DEFAULT_SECTION_LIMIT, offset=0, allow_degraded_budget=False):
    require(c.execute('SELECT 1 FROM projects WHERE project_id=?', (pid,)).fetchone() is not None,
            'unknown project_id')
    lim = max(1, min(100, int(section_limit)))
    off = max(0, int(offset))

    degraded_sources = [
        dict(r) for r in c.execute(
            "SELECT source_id, source_name, status, conflict_flag, error_count "
            "FROM import_cursors WHERE project_id=? AND (status!='OK' OR conflict_flag!=0 OR error_count>0)",
            (pid,),
        ).fetchall()
    ]

    coord_task = None
    if task_id:
        row = c.execute(
            'SELECT * FROM coord_tasks WHERE project_id=? AND task_id=?', (pid, task_id)
        ).fetchone()
        if row:
            coord_task = {
                'task_id': row['task_id'],
                'goal_id': row['goal_id'],
                'plan_version': row['plan_version'],
                'state': row['state'],
                'owner_agent': row['owner_agent'],
                'owner_session': row['owner_session'],
                'owner_epoch': row['owner_epoch'],
                'attempt_no': row['attempt_no'],
                'worktree_id': row['worktree_id'],
                'depends_on': json.loads(row['depends_on_json']),
            }

    # Paginated VERIFIED_HUMAN + currently-ACTIVE POLICY_AUTHORIZED decisions with exact scope precedence (E1 / ME-01).
    # Quarantined/unverified AND revoked/expired policy decisions are NEVER injected as active trusted constraints!
    import datetime as _dt
    now_utc = _dt.datetime.now(_dt.timezone.utc)

    def _policy_is_live(p_row):
        if p_row is None or p_row['status'] != 'ACTIVE':
            return False
        vu = p_row['valid_until']
        if not vu:
            return True
        try:
            s = vu[:-1] + '+00:00' if vu.endswith('Z') else vu
            dt = _dt.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            return dt.astimezone(_dt.timezone.utc) > now_utc
        except ValueError:
            return False

    from .policy import compute_behavioral_requirements

    live_policy_keys = set()
    active_policy_summary = None
    eff_goal_for_pol = goal_id or (coord_task['goal_id'] if coord_task else None)
    eff_scope_for_pol = scope_ref or eff_goal_for_pol
    for p_row in c.execute(
        "SELECT policy_id, policy_revision, policy_digest, autonomy, risk_appetite, arch_priority, "
        "scope_preferences_json, authority_json, status, valid_until "
        "FROM decision_policies WHERE project_id=? ORDER BY activated_at DESC, policy_revision DESC",
        (pid,),
    ).fetchall():
        if _policy_is_live(p_row):
            live_policy_keys.add((p_row['policy_id'], int(p_row['policy_revision']), p_row['policy_digest']))
            if active_policy_summary is None:
                eff_prio = p_row['arch_priority']
                try:
                    sprefs = json.loads(p_row['scope_preferences_json'] or '[]')
                except ValueError:
                    sprefs = []
                try:
                    auth_obj = json.loads(p_row['authority_json'] or '{}')
                except ValueError:
                    auth_obj = {}
                allowed_goals = [
                    str(g).strip()
                    for g in ((auth_obj.get('allowed_scope') or {}).get('goal_ids') or [])
                    if isinstance(g, str) and g.strip()
                ]
                for sp in sprefs:
                    if isinstance(sp, dict) and sp.get('scope') in (
                        eff_scope_for_pol,
                        f'goal:{eff_goal_for_pol}' if eff_goal_for_pol else None,
                        f'task:{task_id}' if task_id else None,
                    ):
                        eff_prio = sp.get('priority') or eff_prio
                        break
                active_policy_summary = {
                    'policy_id': p_row['policy_id'],
                    'policy_revision': int(p_row['policy_revision']),
                    'policy_digest': p_row['policy_digest'],
                    'allowed_goals': allowed_goals,
                    'autonomy': p_row['autonomy'],
                    'risk_appetite': p_row['risk_appetite'],
                    'arch_priority': p_row['arch_priority'],
                    'effective_priority': eff_prio,
                    'behavioral_requirements': compute_behavioral_requirements(
                        p_row['autonomy'], p_row['risk_appetite'], eff_prio,
                    ),
                    'status': 'ACTIVE',
                }

    quarantined_decisions = c.execute(
        "SELECT COUNT(*) FROM decision_refs WHERE project_id=? AND status='APPROVED' "
        "AND trust_status NOT IN ('VERIFIED_HUMAN', 'POLICY_AUTHORIZED')",
        (pid,),
    ).fetchone()[0]
    eff_goal = goal_id or (coord_task['goal_id'] if coord_task else None)
    eff_scope = scope_ref or eff_goal
    if eff_goal or task_id or eff_scope:
        # §2.3: Typed exact scope filtering (project + goal + task), zero prefix/LIKE collision!
        scope_clauses = ["(scope_level='project' AND scope_ref=?)"]
        scope_params = [pid]
        if eff_goal:
            scope_clauses.append("(scope_level='goal' AND scope_ref=?)")
            scope_params.append(str(eff_goal))
        if task_id:
            scope_clauses.append("(scope_level='task' AND scope_ref=?)")
            scope_params.append(str(task_id))
        if scope_ref and str(scope_ref) not in (pid, eff_goal, task_id):
            scope_clauses.append("(scope_level='goal' AND scope_ref=?)")
            scope_params.append(str(scope_ref))
        scope_sql = ' OR '.join(scope_clauses)
        raw_dec_rows = c.execute(
            f"SELECT decision_id, scope_level, scope_ref, revision, status, trust_status, proof_kind, "
            f"policy_id, policy_revision, policy_digest, decider_session, decider_role, decider_role_revision, "
            f"approval_ref, approver, principal, decision_summary, evidence_refs_json, supersedes, "
            f"content_sha256, authority_path "
            f"FROM decision_refs "
            f"WHERE project_id=? AND status='APPROVED' AND trust_status IN ('VERIFIED_HUMAN', 'POLICY_AUTHORIZED') AND ({scope_sql}) "
            f"ORDER BY CASE scope_level WHEN 'task' THEN 0 WHEN 'goal' THEN 1 ELSE 2 END, revision DESC, decision_id",
            (pid, *scope_params),
        ).fetchall()
    else:
        raw_dec_rows = c.execute(
            "SELECT decision_id, scope_level, scope_ref, revision, status, trust_status, proof_kind, "
            "policy_id, policy_revision, policy_digest, decider_session, decider_role, decider_role_revision, "
            "approval_ref, approver, principal, decision_summary, evidence_refs_json, supersedes, "
            "content_sha256, authority_path "
            "FROM decision_refs WHERE project_id=? AND status='APPROVED' AND trust_status IN ('VERIFIED_HUMAN', 'POLICY_AUTHORIZED') "
            "ORDER BY CASE scope_level WHEN 'task' THEN 0 WHEN 'goal' THEN 1 ELSE 2 END, revision DESC, decision_id",
            (pid,),
        ).fetchall()

    valid_decisions = []
    inactive_policy_decisions = 0
    for r in raw_dec_rows:
        d = dict(r)
        if d['trust_status'] == 'POLICY_AUTHORIZED':
            key = (d.get('policy_id'), int(d.get('policy_revision') or 0), d.get('policy_digest'))
            if key not in live_policy_keys:
                inactive_policy_decisions += 1
                continue
        d['evidence_refs'] = json.loads(d.pop('evidence_refs_json') or '[]')
        valid_decisions.append(d)
    dec_total = len(valid_decisions)
    decisions = valid_decisions[off:off + lim]

    # Paginated OPEN/DEFERRED objections + exact blocking_count with exact goal token matching (no goal:G1 vs goal:G10 prefix collision!).
    all_open_objs = [dict(r) for r in c.execute(
        "SELECT objection_id, severity, status, claim, review_id, raised_by_role, impact_refs_json "
        "FROM objections WHERE project_id=? AND status IN ('OPEN', 'ACKNOWLEDGED', 'DEFERRED') "
        "ORDER BY CASE severity WHEN 'BLOCKING' THEN 0 WHEN 'MATERIAL' THEN 1 ELSE 2 END, created_at DESC, objection_id",
        (pid,),
    ).fetchall()]
    scoped_objs = []
    for ob in all_open_objs:
        irefs = json.loads(ob['impact_refs_json'] or '[]')
        if eff_goal:
            goal_tokens = [x for x in irefs if isinstance(x, str) and x.startswith('goal:')]
            if goal_tokens and f'goal:{eff_goal}' not in goal_tokens:
                continue
        scoped_objs.append({
            'objection_id': ob['objection_id'],
            'severity': ob['severity'],
            'status': ob['status'],
            'claim': ob['claim'],
            'review_id': ob['review_id'],
            'raised_by_role': ob['raised_by_role'],
        })
    obj_total = len(scoped_objs)
    blocking_count = sum(1 for ob in scoped_objs if ob['severity'] in ('BLOCKING', 'MATERIAL'))
    open_objections = scoped_objs[off:off + lim]

    # Paginated unread critical mailbox messages + bounded pending inbox preview (read-only, ZERO auto-ACK! v1.6.2)
    msg_total = 0
    unread_critical = []
    pending_inbox_preview = []
    if recipient:
        rcpt = stable_id(recipient, 'recipient')
        msg_total = c.execute(
            "SELECT COUNT(*) FROM mailbox_recipients r JOIN mailbox_messages m ON m.message_id = r.message_id "
            "WHERE r.project_id=? AND r.recipient_instance=? AND r.delivery_status='PENDING' "
            "AND m.kind IN ('DECISION_UPDATE', 'HUMAN_CORRECTION', 'OBJECTION', 'ESCALATION', 'BLOCKED')",
            (pid, rcpt),
        ).fetchone()[0]
        m_rows = c.execute(
            "SELECT m.message_id, m.kind, m.subject, m.ref_decision_id, m.authority_origin, m.created_at "
            "FROM mailbox_recipients r JOIN mailbox_messages m ON m.message_id = r.message_id "
            "WHERE r.project_id=? AND r.recipient_instance=? AND r.delivery_status='PENDING' "
            "AND m.kind IN ('DECISION_UPDATE', 'HUMAN_CORRECTION', 'OBJECTION', 'ESCALATION', 'BLOCKED') "
            "ORDER BY m.seq DESC LIMIT ? OFFSET ?",
            (pid, rcpt, lim, off),
        ).fetchall()
        unread_critical = [dict(r) for r in m_rows]
        p_rows = c.execute(
            "SELECT m.message_id, m.kind, m.sender_instance, m.subject, m.created_at "
            "FROM mailbox_recipients r JOIN mailbox_messages m ON m.message_id = r.message_id "
            "WHERE r.project_id=? AND r.recipient_instance=? AND r.delivery_status='PENDING' "
            "ORDER BY m.seq ASC LIMIT 5",
            (pid, rcpt),
        ).fetchall()
        pending_inbox_preview = [dict(r) for r in p_rows]

    build_refs = []
    if task_id:
        b_rows = c.execute(
            'SELECT receipt_id, execution_status, candidate_status, evidence_status, '
            'acceptance_eligible, receipt_schema_version, conflict_status, receipt_sha256 '
            'FROM build_receipt_refs WHERE project_id=? AND task_id=? ORDER BY updated_at DESC LIMIT 5',
            (pid, task_id),
        ).fetchall()
        build_refs = [dict(r) for r in b_rows]

    verified_wiki = [_verify_wiki_ref(w) for w in wiki_refs]

    pagination = {
        'approved_decisions': _section_page(dec_total, decisions, off, lim),
        'open_objections': _section_page(obj_total, open_objections, off, lim),
        'unread_critical_messages': _section_page(msg_total, unread_critical, off, lim),
    }
    omitted_categories = [k for k, meta in pagination.items() if meta['has_more']]

    # P0-3: Surface SQLite-authoritative pending proposal & open review counts so Builder admission
    # does not rely solely on model-supplied review_level arguments!
    eff_goal_for_gate = goal_id or (coord_task['goal_id'] if coord_task else None)
    pending_proposals_count = 0
    has_prop_tbl = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_proposals'"
    ).fetchone()
    if has_prop_tbl:
        if eff_goal_for_gate:
            pending_proposals_count = c.execute(
                "SELECT COUNT(*) FROM decision_proposals WHERE project_id=? AND status='CAPTURED' "
                "AND (goal_id=? OR scope_ref=? OR scope_level='project')",
                (pid, eff_goal_for_gate, eff_goal_for_gate),
            ).fetchone()[0]
        else:
            pending_proposals_count = c.execute(
                "SELECT COUNT(*) FROM decision_proposals WHERE project_id=? AND status='CAPTURED'",
                (pid,),
            ).fetchone()[0]

    if eff_goal_for_gate:
        open_reviews_count = c.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? "
            "AND status IN ('DUE', 'CREATED', 'CLAIMED', 'DISPATCHED', 'RUNNING') "
            "AND (scope_key=? OR scope_key=? OR scope_key=?)",
            (pid, f'goal:{eff_goal_for_gate}', eff_goal_for_gate, f'project:{pid}'),
        ).fetchone()[0]
    else:
        open_reviews_count = c.execute(
            "SELECT COUNT(*) FROM review_requests WHERE project_id=? "
            "AND status IN ('DUE', 'CREATED', 'CLAIMED', 'DISPATCHED', 'RUNNING')",
            (pid,),
        ).fetchone()[0]

    pack = {
        'schema_version': SCHEMA_VERSION,
        'project_id': pid,
        'goal_id': eff_goal_for_gate,
        'task_id': task_id,
        'scope_ref': scope_ref,
        'authority': 'context_snapshot_only',
        'source_health': 'DEGRADED' if degraded_sources else 'OK',
        'degraded_sources': degraded_sources,
        'coord_task': coord_task,
        'blocking_count': blocking_count,
        'pending_proposals_count': pending_proposals_count,
        'open_reviews_count': open_reviews_count,
        'quarantined_decisions_count': quarantined_decisions,
        'inactive_policy_decisions_count': inactive_policy_decisions,
        'active_policy': active_policy_summary,
        'omitted_categories': omitted_categories,
        'pagination': pagination,
        'budget_insufficient_for_required': False,
        'approved_decisions': decisions,
        'open_objections': open_objections,
        'unread_critical_messages': unread_critical,
        'pending_inbox_preview': pending_inbox_preview,
        'build_receipts': build_refs,
        'wiki_refs': verified_wiki,
    }
    encoded = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    byte_size = len(encoded.encode('utf-8'))

    if byte_size > int(max_bytes):
        if not allow_degraded_budget:
            raise ValueError(
                f'BUDGET_INSUFFICIENT_FOR_REQUIRED: context pack ({byte_size}B > {max_bytes}B); '
                f'blocking_count={blocking_count}, decisions_total={dec_total}; paginate with smaller --limit/--offset'
            )
        # Degraded read-only summary: NEVER drops blocking_count or pagination totals, marks budget insufficient!
        slim = {
            'schema_version': SCHEMA_VERSION,
            'project_id': pid,
            'goal_id': pack['goal_id'],
            'task_id': task_id,
            'scope_ref': scope_ref,
            'authority': 'context_snapshot_only',
            'source_health': pack['source_health'],
            'coord_task': coord_task,
            'blocking_count': blocking_count,
            'budget_insufficient_for_required': True,
            'omitted_categories': sorted(set(omitted_categories + ['approved_decisions', 'open_objections', 'unread_critical_messages', 'wiki_refs'])),
            'pagination': pagination,
            'approved_decisions': [],
            'open_objections': [],
            'unread_critical_messages': [],
            'build_receipts': [],
            'wiki_refs': [],
        }
        encoded = json.dumps(slim, ensure_ascii=False, sort_keys=True)
        byte_size = len(encoded.encode('utf-8'))
        pack = slim

    return pack, encoded, sha256_bytes(encoded.encode('utf-8')), byte_size


def build_context_pack(home, project_id, *, task_id=None, goal_id=None, scope_ref=None,
                       recipient=None, wiki_refs=(), max_bytes=DEFAULT_MAX_PACK_BYTES,
                       section_limit=DEFAULT_SECTION_LIMIT, offset=0, allow_degraded_budget=False,
                       persist=True):
    """Build or fetch a content-addressed Context Pack.

    Read-path discipline (E1): ALWAYS computes & checks cache inside a READ-ONLY connection first!
    On cache hit OR `persist=False`, performs ZERO SQLite write transactions (`BEGIN IMMEDIATE`).
    """
    pid = stable_id(project_id, 'project_id')
    tid = stable_id(task_id, 'task_id') if task_id else None
    gid = stable_id(goal_id, 'goal_id') if goal_id else None

    # Step 1: Pure read-only computation & cache-hit lookup (zero write lock!).
    con_ro = connect(home, readonly=True)
    try:
        _require_schema_v2(con_ro)
        pack, encoded, csha, bsize = _compute_pack_body(
            con_ro, pid, task_id=tid, goal_id=gid, scope_ref=scope_ref,
            recipient=recipient, wiki_refs=wiki_refs, max_bytes=max_bytes,
            section_limit=section_limit, offset=offset,
            allow_degraded_budget=allow_degraded_budget,
        )
        cached = con_ro.execute(
            'SELECT pack_id, byte_size, created_at FROM context_packs '
            'WHERE project_id=? AND content_sha256=? ORDER BY created_at DESC LIMIT 1',
            (pid, csha),
        ).fetchone()
    finally:
        con_ro.close()

    if cached is not None:
        return dict(
            status='BUDGET_INSUFFICIENT' if pack['budget_insufficient_for_required'] else 'BUILT',
            cache_hit=True,
            persisted=True,
            pack_id=cached['pack_id'],
            content_sha256=csha,
            byte_size=cached['byte_size'],
            serialized_bytes=cached['byte_size'],
            tokens='NOT_AVAILABLE',
            pack=pack,
            schema_version=SCHEMA_VERSION,
        )

    if not persist:
        return dict(
            status='BUDGET_INSUFFICIENT' if pack['budget_insufficient_for_required'] else 'BUILT',
            cache_hit=False,
            persisted=False,
            pack_id=f'ephem-{csha[:12]}',
            content_sha256=csha,
            byte_size=bsize,
            serialized_bytes=bsize,
            tokens='NOT_AVAILABLE',
            pack=pack,
            schema_version=SCHEMA_VERSION,
        )

    # Step 2: Explicit checkpoint persistence (short write tx, double-checks cache under lock).
    now = utc_now()
    con = connect(home, readonly=False)
    try:
        def op(c):
            _require_schema_v2(c)
            ex = c.execute(
                'SELECT pack_id, byte_size FROM context_packs '
                'WHERE project_id=? AND content_sha256=? ORDER BY created_at DESC LIMIT 1',
                (pid, csha),
            ).fetchone()
            if ex is not None:
                return dict(
                    status='BUDGET_INSUFFICIENT' if pack['budget_insufficient_for_required'] else 'BUILT',
                    cache_hit=True,
                    persisted=True,
                    pack_id=ex['pack_id'],
                    content_sha256=csha,
                    byte_size=ex['byte_size'],
                    serialized_bytes=ex['byte_size'],
                    tokens='NOT_AVAILABLE',
                    pack=pack,
                    schema_version=SCHEMA_VERSION,
                )
            pack_id = f'ctx-{uuid.uuid4().hex[:12]}'
            c.execute(
                'INSERT INTO context_packs(pack_id, project_id, goal_id, task_id, scope_ref, '
                'content_sha256, pack_json, byte_size, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (pack_id, pid, pack['goal_id'], tid, scope_ref, csha, encoded, bsize, now),
            )
            return dict(
                status='BUDGET_INSUFFICIENT' if pack['budget_insufficient_for_required'] else 'BUILT',
                cache_hit=False,
                persisted=True,
                pack_id=pack_id,
                content_sha256=csha,
                byte_size=bsize,
                serialized_bytes=bsize,
                tokens='NOT_AVAILABLE',
                pack=pack,
                schema_version=SCHEMA_VERSION,
            )
        return write_tx(con, op)
    finally:
        con.close()


def verify_context_pack(home, project_id, pack_id, *, recipient=None):
    """Check whether a saved Context Pack still matches live authoritative SQLite state (drift detection)."""
    pid = stable_id(project_id, 'project_id')
    pkid = stable_id(pack_id, 'pack_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        row = con.execute(
            'SELECT * FROM context_packs WHERE project_id=? AND pack_id=?', (pid, pkid)
        ).fetchone()
        require(row is not None, f'unknown context pack: {pkid}')
        saved = json.loads(row['pack_json'])
        wiki_paths = [w['path'] for w in saved.get('wiki_refs') or []]
        pg = saved.get('pagination', {}).get('open_objections', {})
        live, _, live_sha, _ = _compute_pack_body(
            con, pid,
            task_id=saved.get('task_id'),
            goal_id=saved.get('goal_id'),
            scope_ref=saved.get('scope_ref'),
            recipient=recipient,
            wiki_refs=wiki_paths,
            section_limit=pg.get('limit', DEFAULT_SECTION_LIMIT),
            offset=pg.get('offset', 0),
        )
        drifted = live_sha != row['content_sha256']
        drift_reasons = []
        if drifted:
            for k in ('coord_task', 'approved_decisions', 'open_objections', 'unread_critical_messages',
                      'build_receipts', 'wiki_refs', 'source_health', 'blocking_count', 'pagination'):
                if saved.get(k) != live.get(k):
                    drift_reasons.append(k)
        return dict(
            status='STALE' if drifted else 'FRESH',
            pack_id=pkid,
            drifted=drifted,
            drift_reasons=drift_reasons,
            saved_sha256=row['content_sha256'],
            live_sha256=live_sha,
            schema_version=SCHEMA_VERSION,
        )
    finally:
        con.close()
