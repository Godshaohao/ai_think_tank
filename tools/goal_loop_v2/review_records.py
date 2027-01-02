"""Persist scoped deliberation records in an operator-authorized task directory."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile


_SCHEMA = 1
AUTHORIZATION_ENV = 'THINKTANK_REVIEW_AUTHORIZATION'
_SYSTEM_UID = Path('/').stat().st_uid
_TRUSTED_UIDS = {0, _SYSTEM_UID, os.geteuid()}
_MAX_ITEM = 128 * 1024
_MAX_STATE = 16 * 1024 * 1024
_SCOPE = {'project', 'principal', 'goal_id', 'version'}
_MINUTES_TEXT = {'review_id', 'question', 'next_step'}
_MINUTES_LIST = {'participants', 'objections', 'rejected_options', 'pending'}
_MINUTES_OPTIONAL = {'status', 'candidate', 'chief_response', 'disposition', 'evidence_refs', 'refs', 'observed_at'}
_DECISION_TEXT = {'decision_id', 'decision', 'review_id', 'approver', 'approval_ref', 'rereview'}
_DECISION_LIST = {'goal_ids', 'ac_ids', 'evidence_refs'}


class Conflict(ValueError):
    """A concurrent change or reused record ID requires reconciliation."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode('utf-8')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(value):
    return isinstance(value, list) and all(_text(item) for item in value)


def _revision(value):
    return type(value) is int and value > 0


def _version(value):
    return _text(value) or _revision(value)


def _validate_scope(scope):
    _require(isinstance(scope, dict) and scope.keys() == _SCOPE, 'incomplete recording scope')
    _require(_text(scope['project']) and _text(scope['principal']), 'invalid project or principal')
    _require(scope['goal_id'] is None or _text(scope['goal_id']), 'invalid goal ID')
    _require(_version(scope['version']), 'invalid scope version')


def _object(pairs):
    obj = {}
    for key, value in pairs:
        _require(key not in obj, 'duplicate key in protected record')
        obj[key] = value
    return obj


def _protected_path(path, workspace):
    value = Path(path)
    _require(value.is_absolute() and value == value.resolve(), 'protected path must be absolute and canonical')
    _require(not value.is_relative_to(workspace), 'protected path must be outside the candidate workspace')
    for parent in value.parents:
        info = parent.stat()
        sticky_root = info.st_uid in {0, _SYSTEM_UID} and info.st_mode & stat.S_ISVTX
        _require(info.st_uid in _TRUSTED_UIDS and (not info.st_mode & 0o022 or sticky_root),
                 'protected path has an untrusted parent')
    return value


def _protected_json_and_digest(path, limit):
    """Single-descriptor protected read + parse + SHA-256 hash (eliminates verify/hash TOCTOU)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'protected JSON must be a regular file without aliases')
        _require(info.st_uid in _TRUSTED_UIDS and not info.st_mode & 0o077, 'unsafe protected JSON ownership or permissions')
        payload = stream.read(limit + 1)
    _require(len(payload) <= limit, 'protected JSON exceeds byte limit')
    data = json.loads(payload, object_pairs_hook=_object)
    _require(isinstance(data, dict), 'protected JSON must be an object')
    return data, hashlib.sha256(payload).hexdigest()


def _protected_json(path, limit):
    data, _ = _protected_json_and_digest(path, limit)
    return data


def _assert_scope_authorized(config, *, expected_project, expected_goal=None,
                             expected_version=None, required_actions=(),
                             code='UNVERIFIED_AUTHORIZATION'):
    """Enforce unified operator authorization scope binding (V15R-01 / V15R-02).

    - Rejects cross-project authorizations.
    - Rejects cross-goal authorizations (e.g. G2 auth verifying G1 task).
    - Project-level auth (`goal_id=None`) only drills down into a specific goal when
      `allow_project_drilldown=true` is explicitly set in the operator authorization.
    - Aligns scope version when `expected_version` is provided.
    - Verifies required permission action(s) in `config['permissions']`.
    """
    scope = config['scope']
    _require(scope['project'] == expected_project,
             f"{code}: cross-project authorization ({scope['project']!r} != {expected_project!r})")
    permissions = config.get('permissions')
    _require(_strings(permissions), f'{code}: authorization permissions are malformed')
    if required_actions:
        _require(any(act in permissions for act in required_actions),
                 f"{code}: authorization lacks required permission ({'/'.join(required_actions)})")
    auth_goal = scope['goal_id']
    if auth_goal is not None:
        _require(expected_goal is not None and auth_goal == expected_goal,
                 f"{code}: cross-goal authorization rejected (auth goal={auth_goal!r}, target goal={expected_goal!r})")
    elif expected_goal is not None:
        _require(config.get('allow_project_drilldown') is True,
                 f"{code}: project-level authorization cannot drill down into goal={expected_goal!r} without allow_project_drilldown=true")
    if expected_version is not None:
        _require(type(scope['version']) is type(expected_version) and scope['version'] == expected_version,
                 f"{code}: authorization version mismatch (auth={scope['version']!r}, expected={expected_version!r})")


def _scope_config(workspace, authorization):
    workspace = Path(workspace).resolve(strict=True)
    _require(workspace.is_dir(), 'candidate workspace must be a directory')
    authorization = _protected_path(authorization, workspace)
    config = _protected_json(authorization, _MAX_ITEM)
    _require(type(config.get('schema_version')) is int and config['schema_version'] == _SCHEMA,
             'unsupported authorization schema')
    _validate_scope(config.get('scope'))
    _require(config.get('workspace') == str(workspace), 'recording workspace is unauthorized')
    return workspace, authorization, config


def _authorized(workspace, authorization, scope, action):
    _validate_scope(scope)
    workspace, authorization, config = _scope_config(workspace, authorization)
    _require(config['scope'] == scope, 'recording scope is unauthorized')
    permissions = config.get('permissions')
    _require(_strings(permissions), 'recording permissions are malformed')
    if action not in permissions:
        raise PermissionError('recording action is unauthorized')
    directory = _protected_path(config['records_dir'], workspace)
    _require(not authorization.is_relative_to(directory), 'authorization cannot be located among task records')
    info = directory.stat()
    _require(stat.S_ISDIR(info.st_mode), 'authorized task record directory must already exist')
    _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, 'authorized task record directory must be private')
    scope_key = hashlib.sha256(_json({'workspace': str(workspace), 'scope': scope})).hexdigest()
    return workspace, config, directory / f'review-{scope_key}.json'


def record_authority_from_environment(workspace, goal_id, version):
    """Resolve a scope from launcher-owned configuration, never from agent output."""
    authorization = os.environ.get(AUTHORIZATION_ENV)
    if not authorization:
        return None, None
    try:
        _, _, config = _scope_config(workspace, authorization)
        scope = config['scope']
        _require(scope['goal_id'] == goal_id and type(scope['version']) is type(version)
                 and scope['version'] == version, 'configured recording scope does not match this Goal')
    except (OSError, ValueError, TypeError):
        return authorization, None
    return authorization, scope


def _load(destination, workspace, scope):
    try:
        state = _protected_json(destination, _MAX_STATE)
    except FileNotFoundError:
        return {'schema_version': _SCHEMA, 'workspace': str(workspace), 'scope': scope,
                'minutes': {}, 'decisions': {}}
    _require(state.get('schema_version') == _SCHEMA and state.get('workspace') == str(workspace)
             and state.get('scope') == scope, 'stored recording scope does not match')
    _require(isinstance(state.get('minutes'), dict) and isinstance(state.get('decisions'), dict),
             'stored records are invalid')
    return state


@contextmanager
def _write_lock(destination):
    _require(destination.parent.stat().st_mode & stat.S_IWUSR, 'authorized task record directory is read-only')
    path = destination.with_suffix('.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        info = os.fstat(lock.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                 and not info.st_mode & 0o077, 'task record lock is not private')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Conflict('task record has an active writer; retry only the save') from error
        yield


def _persist(destination, state):
    payload = _json(state) + b'\n'
    _require(len(payload) <= _MAX_STATE, 'task records exceed byte limit')
    fd, temp = tempfile.mkstemp(prefix='.review-', suffix='.tmp', dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, destination)
        _sync_directory(destination.parent)
    finally:
        Path(temp).unlink(missing_ok=True)


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _minutes(review):
    _require(isinstance(review, dict), 'minutes must be an object')
    _require(all(_text(review.get(key)) for key in _MINUTES_TEXT), 'minutes require ID, question and next step')
    _require(all(isinstance(review.get(key), list) for key in _MINUTES_LIST), 'minutes require structured lists')
    _require(isinstance(review.get('consensus'), (str, list)), 'minutes require a consensus field')
    fields = _MINUTES_TEXT | _MINUTES_LIST | _MINUTES_OPTIONAL | {'consensus'}
    _require(review.keys() <= fields, 'minutes contain unsupported fields')
    refs = review.get('evidence_refs', review.get('refs', []))
    _require(_strings(refs), 'minutes evidence references must be non-empty strings')
    refs = list(refs)
    for participant in review['participants']:
        if isinstance(participant, dict):
            refs.extend(participant[field] for field in ('result_ref', 'evidence_ref') if _text(participant.get(field)))
    normalized = {key: value for key, value in review.items() if key not in {'evidence_refs', 'refs'}}
    normalized['evidence_refs'] = list(dict.fromkeys(refs))
    _require(len(_json(normalized)) <= _MAX_ITEM, 'minutes exceed byte limit')
    return normalized


def _result(status, record_id, entry, destination):
    return {'status': status, 'id': record_id, 'revision': entry['revision'], 'ref': str(destination)}


def save_review(*, workspace, authorization, scope, review, expected_revision=None, read_only=False):
    """Upsert one minutes record. Explicit readonly or missing permission preserves a draft."""
    if read_only or not authorization:
        return {'status': 'DRAFT', 'reason': 'read-only or no recording authorization', 'draft': review}
    try:
        normalized = _minutes(review)
        _require(expected_revision is None or _revision(expected_revision), 'invalid minutes baseline revision')
        review_id = normalized['review_id']
        workspace, _, destination = _authorized(workspace, authorization, scope, 'minutes')
        if not destination.parent.stat().st_mode & stat.S_IWUSR:
            return {'status': 'DRAFT', 'reason': 'authorized task record directory is read-only', 'draft': review}
        with _write_lock(destination):
            state = _load(destination, workspace, scope)
            previous = state['minutes'].get(review_id)
            if previous and previous['content'] == normalized:
                _sync_directory(destination.parent)
                return _result('SAVED', review_id, previous, destination)
            baseline = previous['revision'] if previous else None
            if expected_revision != baseline:
                raise Conflict(f'minutes baseline changed to {baseline}')
            entry = {'revision': (baseline or 0) + 1, 'content': normalized, 'updated_at': _now()}
            state['minutes'][review_id] = entry
            _persist(destination, state)
            restored = _load(destination, workspace, scope)['minutes'].get(review_id)
            _require(restored == entry, 'saved minutes did not match on readback')
        return _result('SAVED', review_id, restored, destination)
    except Conflict as error:
        return {'status': 'CONFLICT', 'reason': str(error), 'draft': review}
    except PermissionError as error:
        return {'status': 'DRAFT', 'reason': str(error), 'draft': review}
    except OSError as error:
        status = 'DRAFT' if error.errno == errno.EROFS else 'FAILED'
        return {'status': status, 'reason': str(error), 'draft': review}
    except (ValueError, TypeError, KeyError) as error:
        return {'status': 'FAILED', 'reason': str(error), 'draft': review}


def _approved(receipt, config, workspace, scope):
    _require(type(receipt.get('schema_version')) is int and receipt['schema_version'] == _SCHEMA
             and receipt.get('approved') is True,
             'decision requires an explicit approval receipt')
    _validate_scope(receipt.get('scope'))
    _require(receipt.get('workspace') == str(workspace) and receipt.get('scope') == scope,
             'approval receipt belongs to a different scope')
    _require(_revision(receipt.get('minutes_revision')), 'approval requires the minutes revision')
    decision = receipt.get('decision')
    _require(isinstance(decision, dict), 'approval requires a specific decision')
    fields = _DECISION_TEXT | _DECISION_LIST | {'effective_version', 'supersedes'}
    _require(decision.keys() == fields, 'approved decision fields are incomplete')
    _require(all(_text(decision.get(key)) for key in _DECISION_TEXT), 'approved decision text fields are incomplete')
    _require(all(_strings(decision.get(key)) for key in _DECISION_LIST), 'approved decision references must be lists')
    _require(type(decision['effective_version']) is type(scope['version'])
             and decision['effective_version'] == scope['version'], 'decision effective version must match its scope')
    if scope['goal_id'] is not None:
        _require(scope['goal_id'] in decision['goal_ids'], 'decision must include the scoped goal ID')
    replaced = decision.get('supersedes')
    _require(replaced is None or _text(replaced), 'invalid superseded decision ID')
    approvers = config.get('approvers')
    _require(_strings(approvers) and decision['approver'] in approvers, 'decision approver is unauthorized')
    return {**decision, 'evidence_refs': list(dict.fromkeys(decision['evidence_refs'])),
            'minutes_revision': receipt['minutes_revision']}


def approve_decision(*, workspace, authorization, scope, approval, read_only=False):
    """Activate the exact decision carried in a trusted operator approval receipt."""
    if read_only or not authorization or not approval:
        return {'status': 'DRAFT', 'reason': 'read-only or missing explicit approval'}
    try:
        workspace, config, destination = _authorized(workspace, authorization, scope, 'decision')
        approval_dir = _protected_path(config['approval_dir'], workspace)
        _require(not approval_dir.is_relative_to(destination.parent)
                 and not destination.parent.is_relative_to(approval_dir),
                 'approval directory must be separate from the task records')
        info = approval_dir.stat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid in _TRUSTED_UIDS and not info.st_mode & 0o022,
                 'approval directory is not operator-controlled')
        receipt_path = _protected_path(approval, workspace)
        _require(receipt_path.parent == approval_dir, 'approval receipt is outside the protected approval directory')
        receipt = _protected_json(receipt_path, _MAX_ITEM)
        decision = _approved(receipt, config, workspace, scope)
        decision_id = decision['decision_id']
        if not destination.parent.stat().st_mode & stat.S_IWUSR:
            return {'status': 'DRAFT', 'reason': 'authorized task record directory is read-only', 'draft': decision}
        with _write_lock(destination):
            state = _load(destination, workspace, scope)
            records = state['decisions']
            previous = records.get(decision_id)
            if previous:
                if previous['content'] != decision:
                    raise Conflict('decision ID was already approved with different content')
                _sync_directory(destination.parent)
                return _result('SAVED', decision_id, previous, destination)
            minutes = state['minutes'].get(decision['review_id'])
            if not minutes or minutes['revision'] != decision['minutes_revision']:
                raise Conflict('approved minutes revision is no longer current')
            supersedes = decision['supersedes']
            if supersedes:
                replaced = records.get(supersedes)
                if not replaced or replaced['replaced_by']:
                    raise Conflict('superseded decision is outside the scope or already replaced')
                replaced['replaced_by'] = decision_id
            entry = {'revision': 1, 'content': decision, 'approved_at': _now(), 'replaced_by': None}
            records[decision_id] = entry
            _persist(destination, state)
            restored = _load(destination, workspace, scope)['decisions']
            _require(restored.get(decision_id) == entry and
                     (not supersedes or restored[supersedes]['replaced_by'] == decision_id),
                     'approved decision did not match on readback')
        return _result('SAVED', decision_id, restored[decision_id], destination)
    except Conflict as error:
        return {'status': 'CONFLICT', 'reason': str(error)}
    except PermissionError as error:
        return {'status': 'DRAFT', 'reason': str(error)}
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {'status': 'FAILED', 'reason': str(error)}


def read_handoff(*, workspace, authorization, scope, decision_id=None):
    """Read active decisions, pending matters and evidence, or one historical decision by ID."""
    if not authorization:
        return {'status': 'UNAVAILABLE', 'reason': 'no recording authorization'}
    try:
        workspace, _, destination = _authorized(workspace, authorization, scope, 'read')
        state = _load(destination, workspace, scope)
        decisions = state['decisions']
        if decision_id is not None:
            record = decisions.get(decision_id)
            if record is None:
                return {'status': 'NOT_FOUND', 'id': decision_id}
            return {'status': 'LOADED', 'scope': scope, 'decision': record, 'ref': str(destination)}
        active = [record for record in decisions.values() if record['replaced_by'] is None]
        pending = []
        refs = []
        for review_id, entry in state['minutes'].items():
            content = entry['content']
            if content['pending']:
                pending.append({'review_id': review_id, 'revision': entry['revision'], 'items': content['pending']})
            refs.extend(content['evidence_refs'])
        for record in active:
            refs.extend(record['content']['evidence_refs'])
        return {'status': 'LOADED', 'scope': scope, 'active_decisions': active, 'pending': pending,
                'evidence_refs': list(dict.fromkeys(refs)), 'ref': str(destination) if destination.exists() else None}
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {'status': 'FAILED', 'reason': str(error)}


def verify_approved_decision_record(*, approval_file, expected_project, authorization=None,
                                    workspace=None, decision_id=None, expected_scope_level=None):
    """Verify a trusted operator approval receipt or persisted review_records store against authorization.

    Rejects forged standalone JSON, cross-project receipts, unauthorized approvers, and scope escalation.
    Derives scope_level/scope_ref strictly from the authoritative scope (never caller-expanded).
    """
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    _require(_text(auth_path), 'UNVERIFIED_APPROVAL: missing trusted operator authorization')
    _require(_text(expected_project), 'UNVERIFIED_APPROVAL: expected_project required')
    _require(_text(workspace), 'UNVERIFIED_APPROVAL: workspace required')

    ws, _, config = _scope_config(workspace, auth_path)
    scope = config['scope']
    _require(scope['project'] == expected_project,
             f"CROSS_PROJECT_APPROVAL_REJECTED: scope project {scope['project']!r} != {expected_project!r}")

    records_dir = _protected_path(config['records_dir'], ws)
    approval_dir = _protected_path(config['approval_dir'], ws)
    _require(not approval_dir.is_relative_to(records_dir) and not records_dir.is_relative_to(approval_dir),
             'UNVERIFIED_APPROVAL: approval_dir must be separate from records_dir')
    ap_info = approval_dir.stat()
    _require(stat.S_ISDIR(ap_info.st_mode) and ap_info.st_uid in _TRUSTED_UIDS and not ap_info.st_mode & 0o022,
             'UNVERIFIED_APPROVAL: approval_dir is not operator-controlled')

    target = _protected_path(approval_file, ws)
    scope_key = hashlib.sha256(_json({'workspace': str(ws), 'scope': scope})).hexdigest()
    expected_store = records_dir / f'review-{scope_key}.json'

    raw_bytes = Path(target).read_bytes()
    content_sha = hashlib.sha256(raw_bytes).hexdigest()

    if target.parent == approval_dir:
        receipt, content_sha = _protected_json_and_digest(target, _MAX_ITEM)
        decision = _approved(receipt, config, ws, scope)
        did = decision['decision_id']
        if decision_id is not None:
            _require(did == decision_id, f'UNVERIFIED_APPROVAL: decision_id mismatch ({did} != {decision_id})')
        revision = int(decision['effective_version']) if isinstance(decision['effective_version'], int) else int(receipt['minutes_revision'])
        status = 'APPROVED'
    elif target == expected_store:
        state = _load(target, ws, scope)
        decisions = state['decisions']
        _require(decisions, 'UNVERIFIED_APPROVAL: persisted review_records store has no approved decisions')
        if decision_id is not None:
            _require(decision_id in decisions, f'UNVERIFIED_APPROVAL: decision_id {decision_id!r} not in store')
            entry = decisions[decision_id]
        else:
            active = [(k, v) for k, v in decisions.items() if v.get('replaced_by') is None]
            _require(len(active) == 1, 'UNVERIFIED_APPROVAL: specify decision_id when multiple active decisions exist')
            _, entry = active[0]
        decision = entry['content']
        approvers = config.get('approvers')
        _require(_strings(approvers) and decision.get('approver') in approvers,
                 'UNVERIFIED_APPROVAL: persisted decision approver is unauthorized')
        _require(_text(decision.get('approval_ref')), 'UNVERIFIED_APPROVAL: missing approval_ref')
        did = decision['decision_id']
        ev = decision.get('effective_version')
        revision = int(ev) if isinstance(ev, int) else int(entry.get('revision') or 1)
        status = 'SUPERSEDED' if entry.get('replaced_by') else 'APPROVED'
        content_sha = hashlib.sha256(_json({'scope': scope, 'decision': decision, 'revision': revision})).hexdigest()
    else:
        raise ValueError(
            'UNTRUSTED_APPROVAL_SOURCE: approval_file must reside in operator-controlled approval_dir '
            'or be the canonical authorized review_records store'
        )

    derived_scope_level = 'project' if scope['goal_id'] is None else 'goal'
    derived_scope_ref = scope['project'] if scope['goal_id'] is None else scope['goal_id']
    if expected_scope_level is not None:
        if expected_scope_level not in ('goal', 'project', 'task'):
            raise ValueError(f'invalid scope_level: {expected_scope_level}')
        if derived_scope_level == 'goal' and expected_scope_level == 'project':
            raise ValueError('SCOPE_ESCALATION_REJECTED: cannot expand goal-scoped approval to project scope')
        if derived_scope_level == 'project' and expected_scope_level in ('goal', 'task'):
            raise ValueError('SCOPE_RELABEL_REJECTED: project-scoped approval cannot be relabeled to goal/task without explicit target')
        if expected_scope_level == 'task':
            explicit_tid = decision.get('task_id') or scope.get('task_id')
            _require(_text(explicit_tid),
                     'SCOPE_RELABEL_REJECTED: cannot relabel goal-scoped approval as task without an explicit task_id')
            derived_scope_level = 'task'
            derived_scope_ref = explicit_tid.strip()

    return dict(
        verified=True,
        trust_status='VERIFIED_HUMAN',
        project_id=scope['project'],
        principal=scope['principal'],
        goal_id=scope['goal_id'],
        scope_version=scope['version'],
        scope_level=derived_scope_level,
        scope_ref=str(derived_scope_ref),
        decision_id=did,
        decision_summary=str(decision.get('decision', ''))[:512],
        revision=revision,
        status=status,
        approver=decision['approver'],
        approval_ref=decision['approval_ref'],
        review_id=decision.get('review_id'),
        supersedes=decision.get('supersedes'),
        evidence_refs=list(decision.get('evidence_refs') or []),
        content_sha256=content_sha,
        authority_path=str(target),
    )


def verify_verifier_acceptance_receipt(*, receipt_file, expected_project, expected_task,
                                       expected_goal=None, expected_epoch, expected_candidate=None,
                                       expected_ac_version=None, owner_session,
                                       authorization=None, workspace=None):
    """Verify an independent Verifier / Goal V2 acceptance receipt against operator authorization (CL-02 / H1).

    Rejects plain arbitrary JSON on disk, missing operator authorization, untrusted directories,
    symlinks/hardlinks, self-verification, missing mandatory fields (goal_id/owner_epoch/candidate_ref/ac_version/evidence_digest),
    and cross-project/cross-task/stale receipts.
    """
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    _require(_text(auth_path), 'UNVERIFIED_COMPLETION_EVIDENCE: missing trusted operator authorization')
    _require(_text(expected_project), 'UNVERIFIED_COMPLETION_EVIDENCE: expected_project required')
    _require(_text(expected_task), 'UNVERIFIED_COMPLETION_EVIDENCE: expected_task required')
    _require(_text(workspace), 'UNVERIFIED_COMPLETION_EVIDENCE: workspace required')
    _require(type(expected_epoch) is int and expected_epoch > 0, 'UNVERIFIED_COMPLETION_EVIDENCE: expected_epoch required')

    ws, _, config = _scope_config(workspace, auth_path)
    scope = config['scope']
    _assert_scope_authorized(
        config,
        expected_project=expected_project,
        expected_goal=expected_goal,
        expected_version=expected_ac_version,
        required_actions=('verify', 'decision'),
        code='UNVERIFIED_COMPLETION_EVIDENCE',
    )

    records_dir = _protected_path(config['records_dir'], ws)
    trusted_dir_raw = config.get('verifier_dir') or config.get('approval_dir')
    _require(_text(trusted_dir_raw), 'UNVERIFIED_COMPLETION_EVIDENCE: authorization missing verifier_dir/approval_dir')
    trusted_dir = _protected_path(trusted_dir_raw, ws)
    _require(not trusted_dir.is_relative_to(records_dir) and not records_dir.is_relative_to(trusted_dir),
             'UNVERIFIED_COMPLETION_EVIDENCE: verifier_dir must be separate from records_dir')
    td_info = trusted_dir.stat()
    _require(stat.S_ISDIR(td_info.st_mode) and td_info.st_uid in _TRUSTED_UIDS and not td_info.st_mode & 0o022,
             'UNVERIFIED_COMPLETION_EVIDENCE: verifier directory is not operator-controlled')

    target = _protected_path(receipt_file, ws)
    _require(target.parent == trusted_dir,
             'UNVERIFIED_COMPLETION_EVIDENCE: receipt resides outside operator-controlled verifier directory')
    doc, digest = _protected_json_and_digest(target, _MAX_ITEM)

    _require(doc.get('receipt_type') in ('verifier_acceptance', 'goal_v2_verify'),
             f"UNVERIFIED_COMPLETION_EVIDENCE: unsupported receipt_type={doc.get('receipt_type')!r}")
    verdict = doc.get('verdict') or doc.get('status')
    _require(verdict == 'PASS', f'UNVERIFIED_COMPLETION_EVIDENCE: receipt verdict={verdict!r} != PASS')
    _require(doc.get('project_id') == expected_project,
             f"UNVERIFIED_COMPLETION_EVIDENCE: cross-project receipt ({doc.get('project_id')!r} != {expected_project!r})")
    _require(doc.get('task_id') == expected_task,
             f"UNVERIFIED_COMPLETION_EVIDENCE: task mismatch ({doc.get('task_id')!r} != {expected_task!r})")

    # Mandatory goal binding when task belongs to a goal (missing field NEVER passes by omission!)
    if expected_goal is not None:
        _require(_text(doc.get('goal_id')) and doc.get('goal_id') == expected_goal,
                 f"UNVERIFIED_COMPLETION_EVIDENCE: missing or mismatched goal_id ({doc.get('goal_id')!r} != {expected_goal!r})")
    elif doc.get('goal_id') is not None:
        _require(_text(doc.get('goal_id')), 'UNVERIFIED_COMPLETION_EVIDENCE: invalid goal_id')

    # Mandatory owner_epoch binding
    _require(type(doc.get('owner_epoch')) is int and doc['owner_epoch'] == expected_epoch,
             f"UNVERIFIED_COMPLETION_EVIDENCE: missing or stale owner_epoch ({doc.get('owner_epoch')!r} != {expected_epoch})")

    # Mandatory candidate_ref binding
    cand = doc.get('candidate_ref')
    _require(_text(cand), 'UNVERIFIED_COMPLETION_EVIDENCE: receipt missing candidate_ref')
    if expected_candidate is not None:
        _require(cand == expected_candidate,
                 f"UNVERIFIED_COMPLETION_EVIDENCE: stale candidate_ref ({cand!r} != {expected_candidate!r})")

    # Mandatory ac_version binding
    ac_v = doc.get('ac_version')
    _require(type(ac_v) is int and ac_v > 0, 'UNVERIFIED_COMPLETION_EVIDENCE: receipt missing integer ac_version')
    if expected_ac_version is not None:
        _require(ac_v == int(expected_ac_version),
                 f"UNVERIFIED_COMPLETION_EVIDENCE: ac_version mismatch ({ac_v} != {expected_ac_version})")

    # Mandatory independent verifier allowlist, role, session, host binding & evidence digest (never skippable!)
    v_role = doc.get('verifier_role')
    v_sess = doc.get('verifier_session')
    _require(v_role == 'verifier',
             f"UNVERIFIED_COMPLETION_EVIDENCE: verifier_role must be 'verifier' (got {v_role!r})")
    _require(_text(v_sess) and v_sess != owner_session,
             'UNVERIFIED_COMPLETION_EVIDENCE: self-verification by task owner session is forbidden')
    verifiers_allow = config.get('verifiers')
    _require(_strings(verifiers_allow) and len(verifiers_allow) > 0 and v_sess in verifiers_allow,
             f"UNVERIFIED_COMPLETION_EVIDENCE: verifier_session {v_sess!r} is not in mandatory authorized verifiers allowlist")
    expected_host_scope = config.get('host_scope')
    _require(_text(expected_host_scope),
             'UNVERIFIED_COMPLETION_EVIDENCE: authorization missing mandatory host_scope')
    host_binding = doc.get('host_scope') or doc.get('host_instance_id')
    _require(_text(host_binding) and host_binding == expected_host_scope,
             f"UNVERIFIED_COMPLETION_EVIDENCE: host_scope mismatch ({host_binding!r} != {expected_host_scope!r})")
    ev_digest = doc.get('evidence_digest')
    _require(_text(ev_digest), 'UNVERIFIED_COMPLETION_EVIDENCE: receipt missing evidence_digest')

    return dict(
        verified=True,
        provenance='operator_authorized_verifier_receipt',
        principal=scope['principal'],
        kind=doc['receipt_type'],
        ref=str(target),
        digest=digest,
        evidence_digest=ev_digest.strip(),
        candidate_ref=cand.strip(),
        owner_epoch=doc['owner_epoch'],
        ac_version=ac_v,
        goal_id=doc.get('goal_id'),
        verifier_role=v_role,
        verifier_session=v_sess.strip(),
        host_binding=host_binding.strip(),
        verified_by=f'{v_role}:{v_sess.strip()}',
    )


def verify_recovery_approval_receipt(*, approval_file, expected_project, expected_recovery_id,
                                     expected_session_id, expected_owner_epoch,
                                     expected_task_id=None, expected_goal_id=None,
                                     expected_strategy=None, authorization=None, workspace=None):
    """Verify a trusted operator recovery approval receipt against authorization (CL-03 / H2 / V15R-02)."""
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    _require(_text(auth_path), 'UNVERIFIED_RECOVERY_APPROVAL: missing trusted operator authorization')
    _require(_text(approval_file), 'UNVERIFIED_RECOVERY_APPROVAL: trusted operator approval_file required')
    _require(_text(expected_project), 'UNVERIFIED_RECOVERY_APPROVAL: expected_project required')
    _require(_text(workspace), 'UNVERIFIED_RECOVERY_APPROVAL: workspace required')

    ws, _, config = _scope_config(workspace, auth_path)
    _assert_scope_authorized(
        config,
        expected_project=expected_project,
        expected_goal=expected_goal_id,
        required_actions=('recovery', 'decision'),
        code='UNVERIFIED_RECOVERY_APPROVAL',
    )

    records_dir = _protected_path(config['records_dir'], ws)
    approval_dir = _protected_path(config['approval_dir'], ws)
    _require(not approval_dir.is_relative_to(records_dir) and not records_dir.is_relative_to(approval_dir),
             'UNVERIFIED_RECOVERY_APPROVAL: approval_dir must be separate from records_dir')
    ap_info = approval_dir.stat()
    _require(stat.S_ISDIR(ap_info.st_mode) and ap_info.st_uid in _TRUSTED_UIDS and not ap_info.st_mode & 0o022,
             'UNVERIFIED_RECOVERY_APPROVAL: approval_dir is not operator-controlled')

    target = _protected_path(approval_file, ws)
    _require(target.parent == approval_dir,
             'UNVERIFIED_RECOVERY_APPROVAL: approval receipt must reside in operator-controlled approval_dir')
    receipt, digest = _protected_json_and_digest(target, _MAX_ITEM)

    _require(type(receipt.get('schema_version')) is int and receipt['schema_version'] == _SCHEMA,
             'UNVERIFIED_RECOVERY_APPROVAL: unsupported schema_version')
    _require(receipt.get('receipt_type') == 'recovery_approval' and receipt.get('approved') is True,
             'UNVERIFIED_RECOVERY_APPROVAL: receipt must be an explicit recovery_approval with approved=true')
    _require(receipt.get('workspace') == str(ws), 'UNVERIFIED_RECOVERY_APPROVAL: workspace mismatch')
    _require(receipt.get('project_id') == expected_project,
             f"CROSS_PROJECT_APPROVAL_REJECTED: receipt project {receipt.get('project_id')!r} != {expected_project!r}")
    _require(receipt.get('recovery_id') == expected_recovery_id,
             f"UNVERIFIED_RECOVERY_APPROVAL: recovery_id mismatch ({receipt.get('recovery_id')!r} != {expected_recovery_id!r})")
    _require(receipt.get('session_id') == expected_session_id,
             f"UNVERIFIED_RECOVERY_APPROVAL: session_id mismatch ({receipt.get('session_id')!r} != {expected_session_id!r})")
    _require(type(receipt.get('owner_epoch')) is int and receipt['owner_epoch'] == int(expected_owner_epoch),
             f"UNVERIFIED_RECOVERY_APPROVAL: owner_epoch mismatch ({receipt.get('owner_epoch')!r} != {expected_owner_epoch})")
    if expected_task_id is not None:
        _require(receipt.get('task_id') == expected_task_id,
                 f"UNVERIFIED_RECOVERY_APPROVAL: task_id mismatch ({receipt.get('task_id')!r} != {expected_task_id!r})")
    if expected_goal_id is not None:
        _require(receipt.get('goal_id') == expected_goal_id,
                 f"UNVERIFIED_RECOVERY_APPROVAL: goal_id mismatch ({receipt.get('goal_id')!r} != {expected_goal_id!r})")
    strategy = receipt.get('strategy')
    _require(_text(strategy), 'UNVERIFIED_RECOVERY_APPROVAL: receipt missing strategy')
    if expected_strategy is not None:
        _require(strategy == expected_strategy,
                 f"UNVERIFIED_RECOVERY_APPROVAL: strategy mismatch ({strategy!r} != {expected_strategy!r})")

    approvers = config.get('approvers')
    approver = receipt.get('approver')
    approval_ref = receipt.get('approval_ref')
    _require(_strings(approvers) and _text(approver) and approver in approvers,
             'UNVERIFIED_RECOVERY_APPROVAL: approver is unauthorized')
    _require(_text(approval_ref), 'UNVERIFIED_RECOVERY_APPROVAL: missing approval_ref')

    return dict(
        verified=True,
        trust_status='VERIFIED_HUMAN',
        recovery_id=expected_recovery_id,
        project_id=expected_project,
        approver=approver.strip(),
        approval_ref=approval_ref.strip(),
        strategy=strategy.strip(),
        approval_digest=digest,
        authority_path=str(target),
    )


VALID_AUTONOMY = ('consultative', 'delegated', 'autonomous')
VALID_RISK_APPETITE = ('conservative', 'balanced', 'aggressive')
VALID_ARCH_PRIORITIES = ('stability', 'balanced', 'performance', 'simplicity', 'evolution')
HARD_RESERVED_ACTIONS = frozenset({
    'change_approved_goal_or_mandatory_ac',
    'expand_permissions_or_policy_scope',
    'bypass_verification_or_owner_fencing',
    'destructive_or_external_production_effect',
    'trusted_recovery_takeover',
    'publish_or_merge_to_protected_branch_without_grant',
})


def _parse_iso_utc(raw):
    if not _text(raw):
        return None
    val = raw.strip()
    if val.endswith('Z'):
        val = val[:-1] + '+00:00'
    dt = datetime.fromisoformat(val)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def verify_decision_policy_record(policy_file, *, expected_project, authorization=None, workspace=None, now_iso=None):
    """Verify an operator-authorized Decision Policy JSON outside the candidate workspace (v1.6 AU-02/03/04).

    Enforces:
      - Canonical protected path outside workspace, owned by trusted UID, mode 0600, single-fd read+hash
      - Matching operator authorization with project scope and approver allowlist
      - 3 orthogonal variables: autonomy, risk_appetite, architecture.priority (+ optional scope_preferences)
      - Hard reserved actions CANNOT be placed in delegated_decisions even when autonomy='autonomous'
      - Non-expired valid_until (if supplied)
    """
    _require(_text(policy_file), 'UNVERIFIED_POLICY: policy file path required')
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    _require(_text(auth_path), 'UNVERIFIED_POLICY: trusted operator authorization required')
    ws, _, config = _scope_config(workspace, auth_path)
    _assert_scope_authorized(
        config,
        expected_project=expected_project,
        expected_goal=None,
        required_actions=('decision', 'policy'),
        code='UNVERIFIED_POLICY',
    )
    policy_dir_raw = config.get('policy_dir') or config.get('approval_dir')
    _require(_text(policy_dir_raw), 'UNVERIFIED_POLICY: authorization missing policy_dir/approval_dir')
    policy_dir = _protected_path(policy_dir_raw, ws)
    pdir_info = policy_dir.stat()
    _require(stat.S_ISDIR(pdir_info.st_mode) and pdir_info.st_uid in _TRUSTED_UIDS and not pdir_info.st_mode & 0o022,
             'UNVERIFIED_POLICY: policy directory is not operator-controlled')

    target = _protected_path(policy_file, ws)
    _require(target.parent == policy_dir, 'UNVERIFIED_POLICY: policy file must reside in operator-controlled policy_dir')
    doc, digest = _protected_json_and_digest(target, _MAX_ITEM)

    _require(doc.get('schema_version') == 1, 'UNVERIFIED_POLICY: unsupported policy schema_version')
    _require(doc.get('project_id') == expected_project,
             f"UNVERIFIED_POLICY: project_id mismatch ({doc.get('project_id')!r} != {expected_project!r})")
    policy_id = doc.get('policy_id')
    policy_rev = doc.get('policy_revision')
    _require(_text(policy_id), 'UNVERIFIED_POLICY: missing policy_id')
    _require(_revision(policy_rev), 'UNVERIFIED_POLICY: policy_revision must be positive int')

    autonomy = doc.get('autonomy')
    risk_appetite = doc.get('risk_appetite')
    arch = doc.get('architecture')
    _require(autonomy in VALID_AUTONOMY, f'UNVERIFIED_POLICY: invalid autonomy={autonomy!r}')
    _require(risk_appetite in VALID_RISK_APPETITE, f'UNVERIFIED_POLICY: invalid risk_appetite={risk_appetite!r}')
    _require(isinstance(arch, dict), 'UNVERIFIED_POLICY: architecture must be an object')
    arch_priority = arch.get('priority')
    _require(arch_priority in VALID_ARCH_PRIORITIES, f'UNVERIFIED_POLICY: invalid architecture.priority={arch_priority!r}')
    scope_prefs = arch.get('scope_preferences') or []
    _require(isinstance(scope_prefs, list), 'UNVERIFIED_POLICY: architecture.scope_preferences must be a list')
    for sp in scope_prefs:
        _require(isinstance(sp, dict) and _text(sp.get('scope')) and sp.get('priority') in VALID_ARCH_PRIORITIES,
                 'UNVERIFIED_POLICY: malformed architecture.scope_preferences entry')

    authority = doc.get('authority')
    _require(isinstance(authority, dict), 'UNVERIFIED_POLICY: authority block required')
    allowed_roles = authority.get('allowed_roles')
    delegated = authority.get('delegated_decisions')
    allowed_scope = authority.get('allowed_scope') or {}
    reserved = authority.get('reserved_actions') or []
    _require(_strings(allowed_roles), 'UNVERIFIED_POLICY: authority.allowed_roles must be non-empty string list')
    _require(_strings(delegated), 'UNVERIFIED_POLICY: authority.delegated_decisions must be string list')
    _require(isinstance(allowed_scope, dict), 'UNVERIFIED_POLICY: authority.allowed_scope must be an object')
    _require(isinstance(reserved, list) and all(_text(x) for x in reserved),
             'UNVERIFIED_POLICY: authority.reserved_actions must be string list')
    # Hard safety floor: reserved actions can NEVER be delegated even in autonomous mode!
    forbidden_overlap = sorted((set(delegated) & HARD_RESERVED_ACTIONS) | (set(delegated) & set(reserved)))
    _require(not forbidden_overlap,
             f'UNVERIFIED_POLICY: reserved actions cannot be delegated: {forbidden_overlap}')

    approvers = config.get('approvers')
    approver = doc.get('approver')
    _require(_strings(approvers) and _text(approver) and approver in approvers,
             'UNVERIFIED_POLICY: policy approver is unauthorized')

    valid_until = authority.get('valid_until') or doc.get('valid_until')
    if valid_until is not None:
        exp_dt = _parse_iso_utc(valid_until)
        _require(exp_dt is not None, 'UNVERIFIED_POLICY: invalid valid_until timestamp')
        now_dt = _parse_iso_utc(now_iso) if now_iso else datetime.now(timezone.utc)
        _require(exp_dt > now_dt, f'POLICY_EXPIRED: policy valid_until={valid_until} is in the past')

    return dict(
        verified=True,
        project_id=expected_project,
        policy_id=policy_id.strip(),
        policy_revision=int(policy_rev),
        autonomy=autonomy,
        risk_appetite=risk_appetite,
        arch_priority=arch_priority,
        scope_preferences=scope_prefs,
        authority=authority,
        approver=approver.strip(),
        principal=config['scope']['principal'],
        valid_until=valid_until,
        policy_digest=digest,
        authority_path=str(target),
    )


EVIDENCE_REF_PREFIXES = (
    'receipt:',
    'build:',
    'review:',
    'objection:',
    'message:',
    'mail:',
    'task:',
    'dispatch:',
    'decision:',
    'experiment:',
    'file:',
    'commit:',
)


def _valid_typed_evidence_ref(ref):
    if not _text(ref):
        return False
    s = ref.strip()
    for pfx in EVIDENCE_REF_PREFIXES:
        if s.startswith(pfx) and len(s) > len(pfx) and s[len(pfx):].strip():
            return True
    return False


def verify_policy_authorized_decision_record(decision_file, *, expected_project, policy_record,
                                             authorization=None, workspace=None, now_iso=None,
                                             trusted_scope=None):
    """Verify a Decision Expert formal decision record under an active operator-authorized policy (v1.6.1 Batch A/B).

    Produces `proof_kind='POLICY_AUTHORIZED'` (NEVER `'VERIFIED_HUMAN'`).
    Rejects:
      - files inside candidate workspace or non-private permissions
      - authorization lacking required `decision`/`approve` permission or mismatched project/goal scope
      - non-decision-expert caller claims or forged proof_kind='VERIFIED_HUMAN'
      - operations in HARD_RESERVED_ACTIONS or outside policy.delegated_decisions
      - expired/revoked policy or mismatched policy_id/policy_revision/policy_digest
      - cross-goal mismatch (`goal_id != scope_ref`), project-wide escalation under goal-restricted policy,
        missing `worktree_id` when policy restricts `worktree_ids`, or mismatch against trusted SQLite scope
      - untyped/placeholder `evidence_refs` (must carry verifiable typed prefix)
    """
    _require(_text(decision_file), 'UNVERIFIED_POLICY_DECISION: decision file path required')
    _require(isinstance(policy_record, dict) and policy_record.get('status') == 'ACTIVE',
             'POLICY_INACTIVE_OR_REVOKED: active policy required to verify delegated decision')
    auth_path = authorization or os.environ.get(AUTHORIZATION_ENV)
    _require(_text(auth_path), 'UNVERIFIED_POLICY_DECISION: trusted operator authorization required')
    ws, _, config = _scope_config(workspace, auth_path)

    # Check policy expiry at decision verification time
    valid_until = policy_record.get('valid_until')
    if valid_until:
        exp_dt = _parse_iso_utc(valid_until)
        now_dt = _parse_iso_utc(now_iso) if now_iso else datetime.now(timezone.utc)
        _require(exp_dt is not None and exp_dt > now_dt, 'POLICY_EXPIRED: delegated policy has expired')

    rec_dir_raw = config.get('records_dir') or config.get('approval_dir')
    _require(_text(rec_dir_raw), 'UNVERIFIED_POLICY_DECISION: authorization missing records_dir')
    rec_dir = _protected_path(rec_dir_raw, ws)
    target = _protected_path(decision_file, ws)
    _require(target.parent == rec_dir or (config.get('approval_dir') and target.parent == _protected_path(config['approval_dir'], ws)),
             'UNVERIFIED_POLICY_DECISION: decision file resides outside operator-controlled directory')
    doc, digest = _protected_json_and_digest(target, _MAX_ITEM)

    # Never allow a delegated decision file to forge VERIFIED_HUMAN!
    _require(doc.get('proof_kind', 'POLICY_AUTHORIZED') == 'POLICY_AUTHORIZED',
             'FORGED_PROVENANCE_REJECTED: delegated decision cannot claim proof_kind other than POLICY_AUTHORIZED')
    _require(doc.get('project_id') == expected_project,
             f"UNVERIFIED_POLICY_DECISION: project_id mismatch ({doc.get('project_id')!r} != {expected_project!r})")

    did = doc.get('decision_id')
    rev = doc.get('revision')
    scope_level = doc.get('scope_level')
    scope_ref = doc.get('scope_ref')
    operation = doc.get('operation')
    selected = doc.get('selected') or doc.get('decision')
    decider_session = doc.get('decider_session')
    decider_role = doc.get('decider_role')
    decider_role_rev = doc.get('decider_role_revision')
    decider_act_epoch = doc.get('decider_activation_epoch')
    dispatch_receipt_id = doc.get('dispatch_receipt_id')
    evidence_refs = doc.get('evidence_refs') or []

    _require(_text(did), 'UNVERIFIED_POLICY_DECISION: missing decision_id')
    _require(_revision(rev), 'UNVERIFIED_POLICY_DECISION: revision must be positive int')
    _require(scope_level in ('project', 'goal', 'task'), f'UNVERIFIED_POLICY_DECISION: invalid scope_level={scope_level!r}')
    _require(_text(scope_ref), 'UNVERIFIED_POLICY_DECISION: missing scope_ref')
    _require(_text(operation), 'UNVERIFIED_POLICY_DECISION: missing operation')
    _require(_text(selected), 'UNVERIFIED_POLICY_DECISION: missing selected decision text')
    _require(_text(decider_session), 'UNVERIFIED_POLICY_DECISION: missing decider_session')
    _require(decider_role == 'decision-expert',
             f'UNAUTHORIZED_DECIDER_ROLE: delegated formal decision requires decision-expert, got {decider_role!r}')
    _require(_revision(decider_role_rev), 'UNVERIFIED_POLICY_DECISION: decider_role_revision must be >= 1')
    if decider_act_epoch is not None:
        _require(_revision(decider_act_epoch), 'UNVERIFIED_POLICY_DECISION: decider_activation_epoch must be >= 1')
    _require(_text(dispatch_receipt_id), 'UNVERIFIED_POLICY_DECISION: missing dispatch_receipt_id proof')
    _require(_strings(evidence_refs) and len(evidence_refs) >= 1,
             'UNVERIFIED_POLICY_DECISION: at least one evidence_ref is required')
    for ev in evidence_refs:
        _require(_valid_typed_evidence_ref(ev),
                 f'UNVERIFIED_EVIDENCE_REF: evidence_ref {ev!r} lacks a valid verifiable prefix {EVIDENCE_REF_PREFIXES!r}')

    # Verify policy binding matches active policy
    _require(doc.get('policy_id') == policy_record['policy_id']
             and doc.get('policy_revision') == int(policy_record['policy_revision'])
             and doc.get('policy_digest') == policy_record['policy_digest'],
             'POLICY_BINDING_MISMATCH: decision policy_id/revision/digest does not match active policy')

    authority = json.loads(policy_record['authority_json']) if isinstance(policy_record.get('authority_json'), str) else (policy_record.get('authority') or {})
    allowed_roles = set(authority.get('allowed_roles') or [])
    delegated_ops = set(authority.get('delegated_decisions') or [])
    reserved_ops = HARD_RESERVED_ACTIONS | set(authority.get('reserved_actions') or [])
    _require('decision-expert' in allowed_roles, 'UNAUTHORIZED_DECIDER_ROLE: decision-expert not in policy allowed_roles')
    _require(operation not in reserved_ops, f'RESERVED_ACTION_DENIED: operation {operation!r} requires explicit human approval')
    _require(operation in delegated_ops, f'OPERATION_NOT_DELEGATED: operation {operation!r} is not in policy delegated_decisions')

    # Strict scope derivation & consistency (v1.6.1 Batch A: never trust conflicting self-declared scope!)
    scope_ref_s = scope_ref.strip()
    tscope = trusted_scope if isinstance(trusted_scope, dict) else {}
    allowed_scope = authority.get('allowed_scope') or {}
    goal_allow = allowed_scope.get('goal_ids')
    wt_allow = allowed_scope.get('worktree_ids')
    declared_goal = doc.get('goal_id').strip() if _text(doc.get('goal_id')) else None

    if scope_level == 'goal':
        if declared_goal is not None:
            _require(declared_goal == scope_ref_s,
                     f'SCOPE_MISMATCH: declared goal_id={declared_goal!r} conflicts with scope_ref={scope_ref_s!r}')
        derived_goal = scope_ref_s
    elif scope_level == 'project':
        _require(scope_ref_s == expected_project,
                 f'SCOPE_MISMATCH: project scope_ref={scope_ref_s!r} != expected_project={expected_project!r}')
        _require(goal_allow is None,
                 f'SCOPE_OUT_OF_POLICY: project-wide decision exceeds goal-restricted policy allowed_scope.goal_ids={goal_allow!r}')
        derived_goal = None
    else:  # scope_level == 'task'
        trusted_task_goal = tscope.get('goal_id')
        if trusted_task_goal is not None:
            if declared_goal is not None:
                _require(declared_goal == trusted_task_goal,
                         f'SCOPE_MISMATCH: declared goal_id={declared_goal!r} conflicts with trusted task goal_id={trusted_task_goal!r}')
            derived_goal = trusted_task_goal
        else:
            _require(goal_allow is None,
                     'SCOPE_OUT_OF_POLICY: task-level decision under goal-restricted policy requires trusted task scope derivation')
            derived_goal = declared_goal

    # Cross-check against trusted dispatch/review/task goal when available
    if tscope.get('goal_id') is not None:
        _require(derived_goal == tscope['goal_id'],
                 f"SCOPE_MISMATCH: decision goal={derived_goal!r} conflicts with trusted dispatch/task goal={tscope['goal_id']!r}")
    if goal_allow is not None:
        _require(derived_goal is not None and derived_goal in set(goal_allow),
                 f'SCOPE_OUT_OF_POLICY: derived goal_id={derived_goal!r} not in policy allowed_scope.goal_ids={goal_allow!r}')

    # Operator authorization file must explicitly grant decision/approve permission and match project/goal scope!
    _assert_scope_authorized(
        config,
        expected_project=expected_project,
        expected_goal=derived_goal,
        required_actions=('decision', 'approve'),
        code='UNVERIFIED_POLICY_DECISION',
    )

    # Worktree derivation & mandatory check when policy restricts worktree_ids
    declared_wt = doc.get('worktree_id').strip() if _text(doc.get('worktree_id')) else None
    trusted_wt = tscope.get('worktree_id')
    if trusted_wt is not None and declared_wt is not None:
        _require(declared_wt == trusted_wt,
                 f'SCOPE_MISMATCH: declared worktree_id={declared_wt!r} conflicts with trusted worktree_id={trusted_wt!r}')
    eff_wt = trusted_wt if trusted_wt is not None else declared_wt
    if wt_allow is not None:
        _require(_text(eff_wt),
                 f'SCOPE_OUT_OF_POLICY: worktree_id is required when policy restricts worktree_ids={wt_allow!r}')
        _require(eff_wt in set(wt_allow),
                 f'SCOPE_OUT_OF_POLICY: worktree_id={eff_wt!r} not in policy allowed_scope.worktree_ids={wt_allow!r}')

    # Candidate ref consistency when trusted scope carries a candidate_ref
    declared_cand = doc.get('candidate_ref').strip() if _text(doc.get('candidate_ref')) else None
    trusted_cand = tscope.get('candidate_ref')
    if trusted_cand is not None and declared_cand is not None:
        _require(declared_cand == trusted_cand,
                 f'CANDIDATE_MISMATCH: declared candidate_ref={declared_cand!r} != trusted candidate_ref={trusted_cand!r}')

    return dict(
        verified=True,
        proof_kind='POLICY_AUTHORIZED',
        trust_status='POLICY_AUTHORIZED',
        project_id=expected_project,
        decision_id=did.strip(),
        revision=int(rev),
        scope_level=scope_level,
        scope_ref=scope_ref_s,
        goal_id=derived_goal,
        worktree_id=eff_wt,
        candidate_ref=declared_cand or trusted_cand,
        operation=operation.strip(),
        decision_summary=selected.strip(),
        evidence_refs=[e.strip() for e in evidence_refs],
        supersedes=doc.get('supersedes'),
        decider_session=decider_session.strip(),
        decider_role='decision-expert',
        decider_role_revision=int(decider_role_rev),
        decider_activation_epoch=int(decider_act_epoch) if decider_act_epoch is not None else None,
        dispatch_receipt_id=dispatch_receipt_id.strip(),
        policy_id=policy_record['policy_id'],
        policy_revision=int(policy_record['policy_revision']),
        policy_digest=policy_record['policy_digest'],
        allow_supersede_human_technical=bool(authority.get('allow_supersede_human_technical', False)),
        approval_ref=f"policy:{policy_record['policy_id']}@r{policy_record['policy_revision']}:{dispatch_receipt_id.strip()}",
        approver=f"decision-expert:{decider_session.strip()}",
        principal=policy_record['principal'],
        content_sha256=digest,
        authority_path=str(target),
        status='APPROVED',
    )


def add_record_commands(sub):
    for name, help_text in (
            ('review-save', 'Save or retry minutes in the authorized task record'),
            ('review-approve', 'Apply an explicit operator decision receipt'),
            ('review-handoff', 'Read scoped active decisions and pending matters')):
        command = sub.add_parser(name, help=help_text)
        command.add_argument('--workspace', required=True)
        command.add_argument('--authorization', default=os.environ.get(AUTHORIZATION_ENV),
                             help='operator-selected protected authorization JSON')
        command.add_argument('--scope', required=True, help='JSON object for project, principal, goal_id and version')
        if name == 'review-save':
            command.add_argument('--draft', required=True, help='minutes JSON path')
            command.add_argument('--expected-revision', type=int)
            command.add_argument('--read-only', action='store_true')
        elif name == 'review-approve':
            command.add_argument('--approval', required=True, help='protected JSON approval receipt path')
            command.add_argument('--read-only', action='store_true')
        else:
            command.add_argument('--decision-id', help='read one historical decision by ID')


def run_record_command(args):
    try:
        options = {'workspace': args.workspace, 'authorization': args.authorization, 'scope': json.loads(args.scope)}
        if args.command == 'review-save':
            with Path(args.draft).open('rb') as stream:
                payload = stream.read(_MAX_ITEM + 1)
            _require(len(payload) <= _MAX_ITEM, 'minutes draft exceeds byte limit')
            result = save_review(**options, review=json.loads(payload), expected_revision=args.expected_revision,
                                 read_only=args.read_only)
        elif args.command == 'review-approve':
            result = approve_decision(**options, approval=args.approval, read_only=args.read_only)
        else:
            result = read_handoff(**options, decision_id=args.decision_id)
    except (OSError, ValueError, TypeError) as error:
        result = {'status': 'FAILED', 'reason': str(error)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['status'] in {'SAVED', 'LOADED'} else 2
