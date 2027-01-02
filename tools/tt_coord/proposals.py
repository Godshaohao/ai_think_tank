"""Immutable runtime-captured Decision Proposals with strict parsing and provenance (v1.6.3 P0-B).

Proposals are READ-ONLY return payloads emitted by Decision Expert when direct verified MCP is
unavailable. A Proposal is NEVER an approved decision_ref: it captures DE's immutable decision
content, digests, and historical DE/dispatch/policy provenance at completion time so controlled
activation (P0-C) can verify identity, dispatch receipt, active policy, and substantive evidence.
"""
import hashlib
import json
import re
from pathlib import Path
import os
import stat

from tt_build.project import require
from tt_build.state import local, private
from .store import (
    SCHEMA_VERSION,
    _require_schema_v2,
    assert_no_symlink_components,
    connect,
    sha256_bytes,
    stable_id,
    utc_now,
    write_tx,
)

MAX_PROPOSAL_RAW_BYTES = 131072
MAX_PROPOSAL_SUMMARY_CHARS = 2000
MAX_PROPOSAL_TEXT_FIELD_CHARS = 1000
MAX_PROPOSAL_EVIDENCE_REFS = 32
MAX_PROPOSAL_LIST_ITEMS = 16
MAX_PROPOSAL_LIST_ITEM_CHARS = 400

ALLOWED_PROPOSAL_FIELDS = frozenset({
    'schema_version',
    'kind',
    'decision_id',
    'requested_revision',
    'selected',
    'operation',
    'decision_summary',
    'evidence_refs',
    'alternative',
    'crux',
    'flip_conditions',
    'residual_risks',
    'disposition',
})

FORBIDDEN_PROPOSAL_IDENTITY_FIELDS = frozenset({
    'decider_session',
    'decider_role',
    'decider_role_revision',
    'decider_activation_epoch',
    'parent_session_id',
    'dispatch_id',
    'dispatch_receipt_id',
    'host_instance_id',
    'call_id',
    'approval_ref',
    'approver',
    'principal',
    'trust_status',
    'proof_kind',
    'status',
    'policy_id',
    'policy_revision',
    'policy_digest',
    'scope_level',
    'scope_ref',
    'project_id',
    'worktree_id',
    'goal_id',
    'task_id',
})

_FENCED_JSON_RE = re.compile(r'```(?:json|JSON)\s*\n(.*?)\n```', re.DOTALL)
_RAW_DSML_RE = re.compile(r'<[|｜]DSML[|｜]', re.IGNORECASE)


def _canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _extract_json_candidates(raw_text):
    fenced = [m.group(1).strip() for m in _FENCED_JSON_RE.finditer(raw_text)]
    if fenced:
        return fenced, 'fenced'
    stripped = raw_text.strip()
    if stripped.startswith('{') and stripped.endswith('}'):
        return [stripped], 'bare_object'
    return [], 'none'


def parse_decision_proposal_block(raw_text):
    """Strictly parse ONE DECISION_PROPOSAL JSON block from completed DE output.

    Rejects:
      - Oversized output (>128 KiB)
      - Raw DSML markers outside/instead of a valid proposal
      - Missing or multiple JSON blocks
      - Truncated/invalid JSON
      - Wrong schema_version / kind / disposition (!= 'PROPOSED')
      - Forged identity/scope/approval fields in model payload
      - Unknown extra keys or missing required fields
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return dict(ok=False, code='PROPOSAL_EMPTY', detail='empty DE output')
    raw_bytes = raw_text.encode('utf-8', errors='replace')
    if len(raw_bytes) > MAX_PROPOSAL_RAW_BYTES:
        return dict(ok=False, code='PROPOSAL_SIZE_EXCEEDED',
                    detail=f'raw output {len(raw_bytes)}B exceeds limit {MAX_PROPOSAL_RAW_BYTES}B')
    raw_digest = sha256_bytes(raw_bytes)

    candidates, mode = _extract_json_candidates(raw_text)
    if not candidates:
        if _RAW_DSML_RE.search(raw_text):
            return dict(ok=False, code='PROPOSAL_RAW_DSML_REJECTED',
                        detail='raw DSML text is not a valid DECISION_PROPOSAL block', raw_digest=raw_digest)
        return dict(ok=False, code='PROPOSAL_MISSING',
                    detail='no fenced ```json``` or standalone JSON DECISION_PROPOSAL block found',
                    raw_digest=raw_digest)

    # Check if raw DSML appears outside fenced JSON blocks
    if mode == 'fenced':
        outside = _FENCED_JSON_RE.sub('', raw_text)
        if _RAW_DSML_RE.search(outside):
            return dict(ok=False, code='PROPOSAL_RAW_DSML_REJECTED',
                        detail='raw DSML protocol text outside JSON block is rejected', raw_digest=raw_digest)

    parsed_proposals = []
    parse_errors = []
    for idx, block in enumerate(candidates):
        try:
            obj = json.loads(block)
        except ValueError as exc:
            parse_errors.append(f'block#{idx + 1}: {exc}')
            continue
        if isinstance(obj, dict) and (obj.get('kind') == 'DECISION_PROPOSAL' or len(candidates) == 1):
            parsed_proposals.append(obj)

    if len(parsed_proposals) > 1:
        return dict(ok=False, code='PROPOSAL_AMBIGUOUS_MULTIPLE',
                    detail=f'found {len(parsed_proposals)} DECISION_PROPOSAL blocks; expected exactly 1',
                    raw_digest=raw_digest)
    if not parsed_proposals:
        return dict(ok=False, code='PROPOSAL_INVALID_JSON',
                    detail='; '.join(parse_errors) or 'no valid JSON object in fenced block',
                    raw_digest=raw_digest)
    if parse_errors:
        return dict(ok=False, code='PROPOSAL_AMBIGUOUS_INVALID_BLOCK',
                    detail='contains additional unparseable JSON block: ' + '; '.join(parse_errors),
                    raw_digest=raw_digest)

    obj = parsed_proposals[0]
    if not isinstance(obj, dict):
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='proposal must be a JSON object', raw_digest=raw_digest)

    forged = sorted(FORBIDDEN_PROPOSAL_IDENTITY_FIELDS.intersection(obj.keys()))
    if forged:
        return dict(ok=False, code='PROPOSAL_FORGED_IDENTITY_FIELD',
                    detail=f'model payload must not supply trusted identity/scope/approval fields: {forged}',
                    raw_digest=raw_digest)

    unknown = sorted(set(obj.keys()) - ALLOWED_PROPOSAL_FIELDS)
    if unknown:
        return dict(ok=False, code='PROPOSAL_UNKNOWN_FIELDS',
                    detail=f'unexpected proposal fields: {unknown}', raw_digest=raw_digest)

    if obj.get('schema_version') != 1:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='schema_version must be 1', raw_digest=raw_digest)
    if obj.get('kind') != 'DECISION_PROPOSAL':
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='kind must be DECISION_PROPOSAL', raw_digest=raw_digest)

    disp = str(obj.get('disposition') or '').strip()
    if disp != 'PROPOSED':
        return dict(ok=False, code='PROPOSAL_INVALID_DISPOSITION',
                    detail=f'disposition must be PROPOSED (got {disp!r}); DE proposal cannot self-approve',
                    raw_digest=raw_digest)

    did = obj.get('decision_id')
    if not isinstance(did, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', did.strip()):
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='invalid decision_id', raw_digest=raw_digest)
    did = did.strip()

    req_rev = obj.get('requested_revision', 1)
    if isinstance(req_rev, bool) or not isinstance(req_rev, int) or req_rev < 1 or req_rev > 10000:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='requested_revision must be positive integer', raw_digest=raw_digest)

    def _req_str(key, max_len):
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            return None, f'missing or empty string field: {key}'
        s = val.strip()
        if len(s) > max_len:
            return None, f'field {key} exceeds {max_len} chars'
        return s, None

    selected, err = _req_str('selected', MAX_PROPOSAL_TEXT_FIELD_CHARS)
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)
    operation, err = _req_str('operation', 128)
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)
    summary, err = _req_str('decision_summary', MAX_PROPOSAL_SUMMARY_CHARS)
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)

    ev_refs = obj.get('evidence_refs')
    if not isinstance(ev_refs, list) or len(ev_refs) > MAX_PROPOSAL_EVIDENCE_REFS:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA',
                    detail=f'evidence_refs must be a list with <= {MAX_PROPOSAL_EVIDENCE_REFS} items',
                    raw_digest=raw_digest)
    norm_ev = []
    for item in ev_refs:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > MAX_PROPOSAL_LIST_ITEM_CHARS:
            return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail='invalid evidence_refs entry', raw_digest=raw_digest)
        norm_ev.append(item.strip())

    def _opt_str(key):
        v = obj.get(key)
        if v is None:
            return None, None
        if not isinstance(v, str):
            return None, f'{key} must be string'
        s = v.strip()
        if len(s) > MAX_PROPOSAL_TEXT_FIELD_CHARS:
            return None, f'{key} exceeds {MAX_PROPOSAL_TEXT_FIELD_CHARS} chars'
        return s or None, None

    alternative, err = _opt_str('alternative')
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)
    crux, err = _opt_str('crux')
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)

    def _opt_list(key):
        v = obj.get(key, [])
        if v is None:
            return [], None
        if not isinstance(v, list) or len(v) > MAX_PROPOSAL_LIST_ITEMS:
            return None, f'{key} must be a list with <= {MAX_PROPOSAL_LIST_ITEMS} items'
        out = []
        for it in v:
            if not isinstance(it, str) or not it.strip() or len(it.strip()) > MAX_PROPOSAL_LIST_ITEM_CHARS:
                return None, f'invalid item in {key}'
            out.append(it.strip())
        return out, None

    flip_conditions, err = _opt_list('flip_conditions')
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)
    residual_risks, err = _opt_list('residual_risks')
    if err:
        return dict(ok=False, code='PROPOSAL_INVALID_SCHEMA', detail=err, raw_digest=raw_digest)

    canonical = {
        'schema_version': 1,
        'kind': 'DECISION_PROPOSAL',
        'decision_id': did,
        'requested_revision': req_rev,
        'selected': selected,
        'operation': operation,
        'decision_summary': summary,
        'evidence_refs': norm_ev,
        'alternative': alternative,
        'crux': crux,
        'flip_conditions': flip_conditions,
        'residual_risks': residual_risks,
        'disposition': 'PROPOSED',
    }
    payload_digest = sha256_bytes(_canonical_bytes(canonical))
    return dict(ok=True, proposal=canonical, payload_digest=payload_digest, raw_digest=raw_digest)


def _verify_trusted_raw_evidence_file(raw_evidence_path, expected_raw_digest, *, worktree_root=None):
    """Verify raw_evidence_path is a private 0600 file inside 0700 TT_STATE_HOME (or runtime-v2 dir) matching raw_digest."""
    ep = Path(raw_evidence_path)
    require(ep.is_absolute() and not ep.is_symlink(),
            'PROPOSAL_EVIDENCE_UNTRUSTED: raw_evidence_path must be canonical non-symlink absolute path')
    require(ep.is_file(), f'PROPOSAL_EVIDENCE_UNTRUSTED: raw_evidence_path does not exist: {ep}')
    st = os.lstat(ep)
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and (st.st_mode & 0o077) == 0,
            'PROPOSAL_EVIDENCE_UNTRUSTED: raw_evidence_path must be owned regular file with 0600 permissions')
    parent_st = os.lstat(ep.parent)
    require(stat.S_ISDIR(parent_st.st_mode) and parent_st.st_uid == os.getuid() and (parent_st.st_mode & 0o077) == 0,
            'PROPOSAL_EVIDENCE_UNTRUSTED: raw_evidence_path parent dir must be private 0700 owned')
    # Must reside inside local private TT_STATE_HOME or a runtime-v2 directory under bound worktree!
    in_trusted_root = False
    sh_env = os.environ.get('TT_STATE_HOME', '').strip()
    if sh_env:
        sh = Path(sh_env)
        if sh.is_absolute() and sh.is_dir() and not sh.is_symlink():
            try:
                private(sh)
                local(sh)
                assert_no_symlink_components(sh, ep)
                in_trusted_root = True
            except ValueError:
                pass
    if not in_trusted_root and worktree_root:
        rt_dir = Path(worktree_root) / '.thinktank' / 'runtime-v2'
        if rt_dir.is_dir() and not rt_dir.is_symlink():
            try:
                private(rt_dir)
                assert_no_symlink_components(rt_dir, ep)
                in_trusted_root = True
            except ValueError:
                pass
    require(in_trusted_root,
            'PROPOSAL_EVIDENCE_UNTRUSTED: raw_evidence_path must reside inside private 0700 TT_STATE_HOME or .thinktank/runtime-v2')
    actual_digest = sha256_bytes(ep.read_bytes())
    require(actual_digest == expected_raw_digest,
            'PROPOSAL_EVIDENCE_DIGEST_MISMATCH: raw_evidence_path bytes do not match captured raw_digest')


def capture_decision_proposal(
    home,
    project_id,
    *,
    raw_output,
    parent_session_id,
    decider_session,
    dispatch_id=None,
    attempt_no=1,
    host_instance_id=None,
    call_id=None,
    goal_id=None,
    task_id=None,
    worktree_id=None,
    scope_level=None,
    scope_ref=None,
    candidate_ref=None,
    completion_status='COMPLETED',
    raw_evidence_path=None,
    captured_by='runtime_hook',
    require_trusted_evidence=False,
    now_iso=None,
):
    """Capture an immutable DE Decision Proposal with trusted host/SQLite provenance."""
    pid = stable_id(project_id, 'project_id')
    psess = stable_id(parent_session_id, 'parent_session_id')
    dsess = stable_id(decider_session, 'decider_session')
    if psess == dsess:
        return dict(status='REJECTED', code='PROPOSAL_SELF_DECIDER_FORBIDDEN',
                    detail='parent_session_id and decider_session must be distinct',
                    schema_version=SCHEMA_VERSION)
    if str(completion_status or '').upper() != 'COMPLETED':
        return dict(status='REJECTED', code='DE_NOT_COMPLETED',
                    detail=f'cannot capture proposal from non-completed DE status={completion_status}',
                    schema_version=SCHEMA_VERSION)

    parsed = parse_decision_proposal_block(raw_output)
    if not parsed.get('ok'):
        return dict(status='REJECTED', code=parsed.get('code', 'PROPOSAL_INVALID'),
                    detail=parsed.get('detail'), raw_digest=parsed.get('raw_digest'),
                    schema_version=SCHEMA_VERSION)

    prop = parsed['proposal']
    payload_digest = parsed['payload_digest']
    raw_digest = parsed['raw_digest']
    att_no = int(attempt_no or 1)
    require(att_no >= 1, 'attempt_no must be >= 1')
    now = now_iso or utc_now()

    # Derive trusted scope from bound goal/task/project (never from untrusted model JSON)
    if scope_level and scope_ref:
        eff_scope_level = str(scope_level)
        eff_scope_ref = str(scope_ref)
    elif goal_id:
        eff_scope_level = 'goal'
        eff_scope_ref = str(goal_id)
    elif task_id:
        eff_scope_level = 'task'
        eff_scope_ref = str(task_id)
    else:
        eff_scope_level = 'project'
        eff_scope_ref = pid

    if require_trusted_evidence:
        require(raw_evidence_path is not None,
                'PROPOSAL_EVIDENCE_UNTRUSTED: trusted runtime capture requires --raw-evidence-path in private 0700 runtime dir')

    con = connect(home, readonly=False)
    try:
        _require_schema_v2(con)

        def op(c):
            prow = c.execute('SELECT canonical_root FROM projects WHERE project_id=?', (pid,)).fetchone()
            require(prow is not None, f'unknown project_id: {pid}')
            wt_root = prow['canonical_root']
            if worktree_id:
                wrow = c.execute(
                    'SELECT canonical_root FROM worktrees WHERE project_id=? AND worktree_id=?',
                    (pid, str(worktree_id)),
                ).fetchone()
                if wrow is not None:
                    wt_root = wrow['canonical_root']
            if raw_evidence_path is not None:
                _verify_trusted_raw_evidence_file(raw_evidence_path, raw_digest, worktree_root=wt_root)
            ag = c.execute(
                'SELECT role, role_status, role_revision, activation_epoch, status '
                'FROM agents WHERE project_id=? AND agent_instance_id=?',
                (pid, dsess),
            ).fetchone()
            if not ag:
                return dict(status='REJECTED', code='DECIDER_SESSION_NOT_REGISTERED',
                            detail=f'decider session {dsess} is not registered in project {pid}',
                            schema_version=SCHEMA_VERSION)
            if ag['role'] != 'decision-expert' or ag['role_status'] != 'VERIFIED':
                return dict(status='REJECTED', code='DECIDER_ROLE_NOT_VERIFIED',
                            detail=f'decider session {dsess} has role={ag["role"]} status={ag["role_status"]}',
                            schema_version=SCHEMA_VERSION)
            # P0-1: Cross-check dispatch_attempts identity binding when dispatch_id is already synced!
            if dispatch_id:
                d_row = c.execute(
                    'SELECT parent_session_id, child_session_id, agent, state '
                    'FROM dispatch_attempts WHERE project_id=? AND dispatch_id=? AND attempt_no=? LIMIT 1',
                    (pid, str(dispatch_id), att_no),
                ).fetchone()
                if d_row is not None:
                    if (
                        (d_row['parent_session_id'] and d_row['parent_session_id'] != psess)
                        or (d_row['child_session_id'] and d_row['child_session_id'] != dsess)
                        or (d_row['agent'] and d_row['agent'] != 'decision-expert')
                    ):
                        return dict(status='REJECTED', code='PROPOSAL_DISPATCH_MISMATCH',
                                    detail=f'dispatch {dispatch_id}#{att_no} identity does not match parent/decider',
                                    schema_version=SCHEMA_VERSION)
            dec_rev = int(ag['role_revision'] or 0)
            dec_epoch = int(ag['activation_epoch'] or 1)

            # Check active policy snapshot (optional at capture time; re-verified strictly at activation time!)
            pol = c.execute(
                "SELECT policy_id, policy_revision, policy_digest FROM decision_policies "
                "WHERE project_id=? AND status='ACTIVE' ORDER BY activated_at DESC LIMIT 1",
                (pid,),
            ).fetchone()
            pol_id = pol['policy_id'] if pol else None
            pol_rev = int(pol['policy_revision']) if pol else None
            pol_dig = pol['policy_digest'] if pol else None

            # Idempotency & immutability check on (dispatch_id, attempt_no, call_id) or deterministic proposal_id
            if dispatch_id:
                ex_disp = c.execute(
                    'SELECT * FROM decision_proposals WHERE project_id=? AND dispatch_id=? AND attempt_no=? '
                    'AND COALESCE(call_id, "")=COALESCE(?, "")',
                    (pid, str(dispatch_id), att_no, call_id),
                ).fetchone()
                if ex_disp:
                    if ex_disp['payload_digest'] == payload_digest and ex_disp['decider_session'] == dsess:
                        return dict(status='IDEMPOTENT_REPLAY', proposal=_row_to_proposal(ex_disp),
                                    schema_version=SCHEMA_VERSION)
                    return dict(status='REJECTED', code='PROPOSAL_IMMUTABLE_CONFLICT',
                                detail=f'dispatch {dispatch_id}#{att_no} already captured immutable proposal {ex_disp["proposal_id"]}',
                                existing_proposal_id=ex_disp['proposal_id'],
                                schema_version=SCHEMA_VERSION)

            id_seed = json.dumps([
                pid, psess, dsess, dispatch_id or '', att_no, call_id or '',
                prop['decision_id'], prop['requested_revision'], payload_digest,
            ], sort_keys=True).encode('utf-8')
            proposal_id = 'PROP-' + hashlib.sha256(id_seed).hexdigest()[:12].upper()

            ex_id = c.execute(
                'SELECT * FROM decision_proposals WHERE project_id=? AND proposal_id=?',
                (pid, proposal_id),
            ).fetchone()
            if ex_id:
                if ex_id['payload_digest'] == payload_digest:
                    return dict(status='IDEMPOTENT_REPLAY', proposal=_row_to_proposal(ex_id),
                                schema_version=SCHEMA_VERSION)
                return dict(status='REJECTED', code='PROPOSAL_IMMUTABLE_CONFLICT',
                            detail=f'proposal_id collision with different payload_digest: {proposal_id}',
                            schema_version=SCHEMA_VERSION)

            reason_code = None if dispatch_id else 'DISPATCH_LEDGER_DISABLED'
            c.execute(
                'INSERT INTO decision_proposals('
                'project_id, proposal_id, decision_id, requested_revision, scope_level, scope_ref, '
                'goal_id, task_id, worktree_id, candidate_ref, operation, selected, decision_summary, '
                'alternative, crux, flip_conditions_json, residual_risks_json, evidence_refs_json, '
                'proposal_json, payload_digest, raw_digest, raw_evidence_path, parent_session_id, '
                'decider_session, decider_role, decider_role_revision, decider_activation_epoch, '
                'dispatch_id, attempt_no, host_instance_id, call_id, policy_id, policy_revision, '
                'policy_digest, completion_status, status, captured_by, captured_at, reason_code, updated_at'
                ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    pid, proposal_id, prop['decision_id'], prop['requested_revision'],
                    eff_scope_level, eff_scope_ref, goal_id, task_id, worktree_id, candidate_ref,
                    prop['operation'], prop['selected'], prop['decision_summary'],
                    prop.get('alternative'), prop.get('crux'),
                    json.dumps(prop.get('flip_conditions') or [], ensure_ascii=False),
                    json.dumps(prop.get('residual_risks') or [], ensure_ascii=False),
                    json.dumps(prop.get('evidence_refs') or [], ensure_ascii=False),
                    json.dumps(prop, sort_keys=True, ensure_ascii=False),
                    payload_digest, raw_digest, str(raw_evidence_path) if raw_evidence_path else None,
                    psess, dsess, 'decision-expert', dec_rev, dec_epoch,
                    str(dispatch_id) if dispatch_id else None, att_no,
                    str(host_instance_id) if host_instance_id else None,
                    str(call_id) if call_id else None,
                    pol_id, pol_rev, pol_dig, 'COMPLETED', 'CAPTURED',
                    str(captured_by or 'runtime_hook'), now, reason_code, now,
                ),
            )
            row = c.execute(
                'SELECT * FROM decision_proposals WHERE project_id=? AND proposal_id=?',
                (pid, proposal_id),
            ).fetchone()
            return dict(status='CAPTURED', proposal=_row_to_proposal(row), schema_version=SCHEMA_VERSION)

        return write_tx(con, op)
    finally:
        con.close()


def _row_to_proposal(row):
    d = dict(row)
    for k, out_k in (
        ('flip_conditions_json', 'flip_conditions'),
        ('residual_risks_json', 'residual_risks'),
        ('evidence_refs_json', 'evidence_refs'),
    ):
        try:
            d[out_k] = json.loads(d.get(k) or '[]')
        except ValueError:
            d[out_k] = []
    try:
        d['proposal'] = json.loads(d.get('proposal_json') or '{}')
    except ValueError:
        d['proposal'] = {}
    return d


def get_decision_proposal(home, project_id, proposal_id):
    pid = stable_id(project_id, 'project_id')
    prid = stable_id(proposal_id, 'proposal_id')
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        row = con.execute(
            'SELECT * FROM decision_proposals WHERE project_id=? AND proposal_id=?',
            (pid, prid),
        ).fetchone()
        if not row:
            return dict(status='NOT_FOUND', code='PROPOSAL_NOT_FOUND', proposal_id=prid, schema_version=SCHEMA_VERSION)
        return dict(status='OK', proposal=_row_to_proposal(row), schema_version=SCHEMA_VERSION)
    finally:
        con.close()


def list_decision_proposals(home, project_id, *, decision_id=None, status=None, limit=50):
    pid = stable_id(project_id, 'project_id')
    lim = max(1, min(int(limit or 50), 200))
    con = connect(home, readonly=True)
    try:
        _require_schema_v2(con)
        sql = 'SELECT * FROM decision_proposals WHERE project_id=?'
        params = [pid]
        if decision_id:
            sql += ' AND decision_id=?'
            params.append(str(decision_id))
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        sql += ' ORDER BY captured_at DESC LIMIT ?'
        params.append(lim)
        rows = [_row_to_proposal(r) for r in con.execute(sql, params).fetchall()]
        return dict(status='OK', project_id=pid, proposals=rows, total=len(rows), schema_version=SCHEMA_VERSION)
    finally:
        con.close()
