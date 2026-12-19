"""Verified OpenCode V2 host bridge for the Runtime recovery executor.

The site supplies a trusted evidence reader for inspect/created/confirm. These
operations need independent writer and causal execution evidence. The two
mutating operations use the same verified loopback API as Goal Loop V2.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

from .opencode_adapter import Adapter

MAX_BYTES = 128 * 1024


def read_object(stream):
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('document exceeds bridge limit')
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError('expected JSON object')
    return result


def observer(config, request):
    argv = config.get('recovery_evidence_argv')
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise ValueError('trusted recovery evidence reader is required')
    command = Path(argv[0])
    if not command.is_absolute() or command.resolve().is_relative_to(request['workspace']):
        raise ValueError('trusted reader must be outside the candidate workspace')
    result = subprocess.run(argv, input=json.dumps(request).encode(), capture_output=True,
                            check=True, cwd=Path(config['workspace']).parent, timeout=7)
    if len(result.stdout) > MAX_BYTES:
        raise ValueError('evidence receipt exceeds bridge limit')
    return json.loads(result.stdout)


def handle(adapter, config, request):
    if request.get('version') != 2 or request.get('workspace') != str(adapter.root):
        raise ValueError('request does not match the verified workspace')
    operation = request.get('operation')
    if operation in {'inspect', 'created', 'confirm'}:
        return observer(config, request)

    tag = {key: request[key] for key in ('taskId', 'recoveryId', 'ownerRole', 'planVersion')}
    if operation == 'create':
        parent = request.get('parentSession')
        if not parent:
            raise ValueError('replacement requires a trusted parent')
        session = adapter.create_session('ThinkTank Recovery ' + tag['recoveryId'],
                                         tag['ownerRole'], parent=parent)
        if session in adapter.active():
            raise RuntimeError('replacement is not idle')
        return {**tag, 'session': session, 'idle': True, 'evidenceId': session}
    if operation == 'submit':
        session = request['newSession']
        if adapter.session_info(session).get('agent') != tag['ownerRole']:
            raise RuntimeError('continuation session role is unverified')
        if session in adapter.active():
            raise RuntimeError('continuation session is already active')
        payload = {
            **tag, 'checkpoint': request['checkpoint'],
            'recordedInput': request['recordedInput'], 'elapsedMs': request['elapsedMs'],
        }
        adapter.call(adapter.path(session) + '/prompt', {
            'text': 'Resume only the unfinished scope of the approved task. Verify checkpoint evidence. '
                    + json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
        })
        return {'accepted': True}
    raise ValueError('unknown recovery operation')


def main():
    try:
        config_path = Path(os.environ['THINKTANK_HOST_CONFIG'])
        with config_path.open('rb') as stream:
            config = read_object(stream)
        adapter = Adapter(config)
        if (not config_path.is_absolute() or config_path.resolve() != config_path
                or config_path.is_relative_to(adapter.root)):
            raise ValueError('host config must be outside the candidate workspace')
        result = handle(adapter, config, read_object(sys.stdin.buffer))
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        print('recovery bridge: operation or evidence unavailable', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
