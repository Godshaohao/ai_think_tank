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


def _protected_json(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'protected JSON must be a regular file without aliases')
        _require(info.st_uid in _TRUSTED_UIDS and not info.st_mode & 0o077, 'unsafe protected JSON ownership or permissions')
        payload = stream.read(limit + 1)
    _require(len(payload) <= limit, 'protected JSON exceeds byte limit')
    data = json.loads(payload, object_pairs_hook=_object)
    _require(isinstance(data, dict), 'protected JSON must be an object')
    return data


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
        receipt = _protected_json(target, _MAX_ITEM)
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
        if derived_scope_level == 'goal' and expected_scope_level == 'project':
            raise ValueError('SCOPE_ESCALATION_REJECTED: cannot expand goal-scoped approval to project scope')
        if expected_scope_level not in ('goal', 'project', 'task'):
            raise ValueError(f'invalid scope_level: {expected_scope_level}')
        if expected_scope_level == 'task' and derived_scope_level == 'goal':
            derived_scope_level = 'task'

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
