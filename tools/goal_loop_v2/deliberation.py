"""Deterministic Goal V2 review policy and bounded, versioned evidence references."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import time
from pathlib import Path

REQUIRED_ROLES = ('decision-expert', 'challenger')
DISPOSITIONS = {'CONTINUE', 'RETHINK', 'REPLAN_REQUIRED', 'BLOCKED'}
RESPONSES = {'ACCEPTED', 'PARTIALLY_ACCEPTED', 'REJECTED', 'DEFERRED'}


def review_causes(previous, required, stall):
    regressed = sorted(key for key, value in required.items()
                       if previous and previous.get(key) == 'PASS' and value != 'PASS')
    triggers = (['REGRESSION'] if regressed else []) + (['NO_IMPROVEMENT'] if stall else [])
    return {'triggers': triggers, 'regressed_ac': regressed}


def canonical_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def candidate_fingerprint(root: Path, timeout: float) -> str:
    """Hash candidate contents, including tracked changes and visible new files."""
    started = time.monotonic()
    git_env = {**os.environ, 'LC_ALL': 'C', 'LANG': 'C'}
    try:
        revision = subprocess.run(
            ['git', 'rev-parse', '--show-toplevel'],
            cwd=root, capture_output=True, timeout=timeout, env=git_env,
        )
    except FileNotFoundError:
        revision = None
    if revision is not None and revision.returncode == 0:
        if Path(os.fsdecode(revision.stdout.rstrip(b'\n'))).resolve() != root:
            raise ValueError('review workspace must be the repository root')
        listing = subprocess.run(
            ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
            cwd=root, capture_output=True, check=True, timeout=timeout, env=git_env,
        )
        names = {os.fsdecode(name) for name in listing.stdout.split(b'\0') if name}
    elif revision is None or b'not a git repository' in revision.stderr:
        names = set()
        for directory, dirs, files in os.walk(root, followlinks=False):
            here = Path(directory)
            dirs[:] = [name for name in dirs if name not in {'.git', '.thinktank', '__pycache__'}]
            names.update(str((here / name).relative_to(root)) for name in files)
            names.update(str((here / name).relative_to(root)) for name in dirs if (here / name).is_symlink())
    else:
        raise ValueError('cannot establish review candidate')
    items = []
    for name in sorted(names):
        if time.monotonic() - started >= timeout:
            raise TimeoutError('candidate fingerprint deadline exceeded')
        path = root / name
        if path.parts[len(root.parts)] in {'.git', '.thinktank'}:
            continue
        if not path.parent.resolve().is_relative_to(root):
            raise ValueError('candidate path escapes review workspace')
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue  # Deletion is represented by the absence of the former content.
        if stat.S_ISLNK(mode):
            target = path.resolve()
            if not target.is_relative_to(root) or not target.is_file():
                raise ValueError('review candidate has an external or unresolved link')
            with target.open('rb') as stream:
                content = canonical_digest([os.readlink(path), hashlib.file_digest(stream, 'sha256').hexdigest()])
        elif stat.S_ISREG(mode):
            with path.open('rb') as stream:
                content = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            raise ValueError('candidate contains an unsupported file or submodule')
        items.append((name, stat.S_IFMT(mode), bool(mode & 0o111), content))
    return canonical_digest(items)


def bounded_text(value, limit=1024):
    return isinstance(value, str) and bool(value.strip()) and len(value.encode('utf-8')) <= limit


def matches(request, record):
    return isinstance(record, dict) and all(
        record.get(key) == request[key] for key in ('review_id', 'candidate', 'scope')
    )


def valid_completion(request, receipt):
    if not matches(request, receipt) or receipt.get('status') != 'COMPLETED':
        return False
    if receipt.get('isolated_read_only') is not True or receipt.get('quiescent') is not True:
        return False
    if not isinstance(receipt.get('disposition'), str) or receipt['disposition'] not in DISPOSITIONS or not bounded_text(receipt.get('recommendation'), 4096):
        return False
    participants = receipt.get('participants')
    sessions = receipt.get('sessions')
    if not isinstance(participants, list) or not isinstance(sessions, list) or not 3 <= len(participants) <= 16:
        return False
    confirmed = {}
    for row in participants:
        if not isinstance(row, dict) or not all(bounded_text(row.get(k)) for k in
                                                ('role', 'session_id', 'result_ref', 'evidence_ref')):
            return False
        role, sid = row['role'], row['session_id']
        if role == 'builder' or sid in confirmed or row.get('status') != 'COMPLETED':
            return False
        confirmed[sid] = role
    chief = receipt.get('chief_session_id')
    if (not isinstance(chief, str) or confirmed.get(chief) != 'chief'
            or not bounded_text(receipt.get('chief_evidence_ref'))
            or not set(request['required_roles']) <= set(confirmed.values())):
        return False
    reported = {}
    for row in sessions:
        if not isinstance(row, dict) or not bounded_text(row.get('session_id')) or not bounded_text(row.get('role')):
            return False
        sid, usage = row['session_id'], row.get('recorded_input')
        if sid in reported or type(usage) is not int or usage < 0:
            return False
        reported[sid] = row['role']
    if reported != confirmed:
        return False
    objections, responses = receipt.get('objections'), receipt.get('chief_response')
    if not isinstance(objections, list) or len(objections) > 32 or not isinstance(responses, dict):
        return False
    seen = set()
    for objection in objections:
        if not isinstance(objection, dict) or not bounded_text(objection.get('id'), 128):
            return False
        oid = objection['id']
        if oid in seen or type(objection.get('material')) is not bool:
            return False
        seen.add(oid)
        if not objection['material']:
            continue
        response = responses.get(oid)
        if (not isinstance(response, dict) or not isinstance(response.get('disposition'), str)
                or response['disposition'] not in RESPONSES
                or not bounded_text(response.get('reason'), 2048)):
            return False
        if receipt['disposition'] == 'CONTINUE' and response['disposition'] == 'DEFERRED':
            return False
    return set(responses) <= seen


def status_summary(state):
    review = state.get('review')
    if not review:
        due = state.get('review_due') or {}
        if due.get('triggers'):
            return {**due, 'status': 'DUE', 'reason': state.get('reason')}
        return {'status': 'NOT_TRIGGERED'} if 'review_due' in state else {'status': 'NOT_EVALUATED'}
    return {key: review[key] for key in (
        'review_id', 'mode', 'status', 'triggers', 'regressed_ac', 'reason', 'disposition',
        'minutes_status', 'minutes_ref', 'minutes_reason', 'supersedes', 'sessions'
    ) if key in review}
