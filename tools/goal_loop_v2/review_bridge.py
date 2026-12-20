"""Goal V2 adapter for an explicitly verified, independent read-only host."""

import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from .deliberation import bounded_text, valid_completion

MAX_BYTES = 128 * 1024
SYSTEM_UID = Path('/').stat().st_uid  # May be remapped by the host user namespace.
TRUSTED_UIDS = {SYSTEM_UID, os.geteuid()}
READ_ONLY_ROLES = frozenset({
    'chief', 'decision-expert', 'challenger', 'system-architect', 'communication-expert',
    'information-designer', 'data-knowledge', 'math-algorithm', 'verifier',
    'knowledge-architect', 'philosopher', 'information-architect', 'product-expert',
})


def unique_object(items):
    value = dict(items)
    if len(value) != len(items):
        raise ValueError('duplicate review bridge key')
    return value


def object_at(stream):
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('review bridge document exceeds limit')
    value = json.loads(data.decode('utf-8'), object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError('review bridge expects an object')
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
    return value


def trusted_path(root, value):
    if not isinstance(value, str):
        raise ValueError('review bridge requires a trusted absolute path')
    path = Path(value)
    if not path.is_absolute() or path.resolve() != path or path.is_relative_to(root):
        raise ValueError('review bridge path must be canonical and outside the workspace')
    for directory in path.parents:
        info = directory.stat()
        sticky_root = info.st_uid == SYSTEM_UID and info.st_mode & stat.S_ISVTX
        if info.st_uid not in TRUSTED_UIDS or (info.st_mode & 0o022 and not sticky_root):
            raise ValueError('review bridge path has an untrusted parent')
    return path


def private_config(root, value):
    path = trusted_path(root, value)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in TRUSTED_UIDS
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('untrusted review bridge configuration')
        return path, object_at(stream)


def required_roles(request):
    roles = request.get('required_roles')
    if (not isinstance(roles, list) or not 1 <= len(roles) <= 16
            or any(not isinstance(role, str) or role not in READ_ONLY_ROLES for role in roles)
            or len(set(roles)) != len(roles)):
        raise ValueError('review requires explicit read-only roles')
    return roles


def matches_binding(record, binding):
    if not isinstance(record, dict) or any(record.get(key) != value for key, value in binding.items()):
        return False
    return type(record['scope']['version']) is type(binding['scope']['version'])


def session_entries(entries):
    if not isinstance(entries, list) or len(entries) > 16:
        return None
    sessions = {}
    for row in entries:
        if not isinstance(row, dict):
            return None
        sid, role, usage = (row.get(k) for k in ('session_id', 'role', 'recorded_input'))
        if (not bounded_text(sid) or sid in sessions
                or not isinstance(role, str) or role not in READ_ONLY_ROLES
                or (usage is not None and (type(usage) is not int or usage < 0))):
            return None
        sessions[sid] = {'session_id': sid, 'role': role, 'recorded_input': usage}
    return list(sessions.values())


def review_receipt(reply, binding, required, *, allow_not_created):
    if reply is None:
        return None
    status = reply.get('status')
    sessions = session_entries(reply.get('sessions'))
    if sessions is None:
        return None
    receipt = {**binding, 'status': status, 'isolated_read_only': True, 'sessions': sessions}
    inputs = [row['recorded_input'] for row in sessions]
    receipt['recorded_input'] = sum(inputs) if inputs and None not in inputs else None
    if status == 'NOT_CREATED':
        return receipt if allow_not_created and not sessions else None
    if status == 'PENDING':
        return receipt
    if status != 'COMPLETED':
        return None
    completed = {**receipt, **{key: reply.get(key) for key in (
        'participants', 'objections', 'chief_response', 'chief_session_id', 'chief_evidence_ref',
        'quiescent', 'disposition', 'recommendation',
    )}}
    try:
        valid = valid_completion({**binding, 'required_roles': required}, completed)
    except (TypeError, UnicodeError):
        valid = False
    if not valid:
        return {**receipt, 'status': 'PENDING'}
    completed['participants'] = [
        {key: row[key] for key in ('role', 'session_id', 'status', 'result_ref', 'evidence_ref')}
        for row in completed['participants']
    ]
    completed['objections'] = [
        {'id': row['id'], 'material': row['material'],
         **{key: row[key] for key in ('detail', 'evidence_ref')
            if bounded_text(row.get(key), 2048)}}
        for row in completed['objections']
    ]
    material_ids = {row['id'] for row in completed['objections'] if row['material']}
    completed['chief_response'] = {
        key: {name: response[name] for name in ('disposition', 'reason')}
        for key, response in completed['chief_response'].items()
        if key in material_ids
    }
    for key in ('consensus', 'rejected_options', 'pending'):
        values = reply.get(key)
        if (isinstance(values, list) and len(values) <= 16
                and all(bounded_text(value, 2048) for value in values)):
            completed[key] = values
    return completed


class ReviewBridge:
    def __init__(self, root, manifest):
        self.root = root
        try:
            config_path, config = private_config(root, manifest)
            executable = trusted_path(root, config.get('executable'))
            info = executable.stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in TRUSTED_UIDS
                    or info.st_mode & 0o022 or not os.access(executable, os.X_OK)):
                raise ValueError('untrusted review bridge executable')
            if (type(config.get('version')) is not int or config['version'] != 2
                    or config.get('workspace') != str(root)
                    or config.get('read_only_verified') is not True
                    or not bounded_text(config.get('host_scope'), 256)):
                raise ValueError('read-only host is not verified for this workspace')
        except (KeyError, OSError, ValueError, RecursionError) as exc:
            raise RuntimeError('verified read-only review bridge unavailable') from exc
        self.executable = executable
        self.directory = config_path.parent
        self.host_scope = config['host_scope']

    def binding(self, request):
        review_id, candidate, scope = (request.get(k) for k in ('review_id', 'candidate', 'scope'))
        if (not bounded_text(review_id, 256) or not bounded_text(candidate, 4096)
                or not isinstance(scope, dict) or not bounded_text(scope.get('project'), 4096)
                or not bounded_text(scope.get('goal_id'), 256)
                or type(scope.get('version')) not in {int, str}):
            raise ValueError('review identity, candidate and project scope are required')
        return {'review_id': review_id, 'candidate': candidate, 'scope': scope,
                'host_scope': self.host_scope}

    def invoke(self, operation, binding, *, max_seconds=30, on_prepared=None, **fields):
        message = {'version': 2, 'operation': operation, 'workspace': str(self.root),
                   **binding, **fields}
        if type(max_seconds) not in {int, float} or not (0 < max_seconds):
            return None
        try:
            data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode('utf-8')
        except (ValueError, TypeError, RecursionError):
            return None
        if len(data) > MAX_BYTES:
            return None
        if on_prepared is not None:
            on_prepared({**binding, 'state': 'INTENT'})
        try:
            with tempfile.TemporaryFile() as output:
                subprocess.run([str(self.executable)], input=data, stdout=output,
                               stderr=subprocess.DEVNULL, check=True, cwd=self.directory,
                               env={'PATH': os.defpath, 'LANG': 'C.UTF-8'}, timeout=min(max_seconds, 30))
                output.seek(0)
                reply = object_at(output)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            return None
        if (type(reply.get('version')) is int and reply['version'] == 2
                and reply.get('isolated_read_only') is True
                and reply.get('workspace') == str(self.root)
                and matches_binding(reply, binding)):
            return reply

    def start(self, request, on_prepared):
        binding = self.binding(request)
        required = required_roles(request)
        reply = self.invoke('START', binding, max_seconds=request.get('max_seconds', 30),
                            on_prepared=on_prepared, request=request)
        return review_receipt(reply, binding, required, allow_not_created=False)

    def reconcile(self, request, intent):
        binding = self.binding(request)
        if not matches_binding(intent, binding) or intent.get('state') != 'INTENT':
            return None
        required = required_roles(request)
        reply = self.invoke('RECONCILE', binding, max_seconds=request.get('max_seconds', 30), request=request)
        return review_receipt(reply, binding, required, allow_not_created=True)

    def quiescent(self, receipt):
        if (not isinstance(receipt, dict) or receipt.get('status') != 'COMPLETED'
                or receipt.get('host_scope') != self.host_scope):
            return False
        binding = self.binding(receipt)
        sessions = session_entries(receipt.get('sessions'))
        if not sessions:
            return False
        ids = [session['session_id'] for session in sessions]
        reply = self.invoke('QUIESCENCE', binding, max_seconds=receipt.get('max_seconds', 30),
                            session_ids=ids)
        return (reply is not None and reply.get('quiescent') is True
                and reply.get('session_ids') == ids)
