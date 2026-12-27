"""Bounded admission, child supervision, and evidence. No raw Cargo echo."""
import datetime
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from contextlib import contextmanager
import time
import uuid

from .project import MetadataError, checksum, plan, require, verify_dirs
from .state import admit, create_slot, save


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def classify(line):
    rules = {
        'build_lock': r'waiting for file lock on (?:the )?(?:build|target|artifact) directory',
        'cache_lock': r'waiting for file lock on (?:the )?(?:package cache|registry|cargo cache|shared package cache)',
        'lockfile': r'lock file .*needs to be updated|cannot update the lock file|Cargo\.lock.*--locked',
        'nested_build_suspected': r'build\.rs.*cargo (?:build|check|test)|nested cargo',
        'guard': r'ThinkTank (?:POLICY_REJECTION|STATE_UNAVAILABLE|TASK_)|task.guard.*blocked',
        'low_disk': r'no space left on device',
        'memory_pressure': r'out of memory|cannot allocate memory',
    }
    return {k for k, rule in rules.items() if re.search(rule, line, re.I)}


def diagnose(path):
    reasons = set()
    fresh = rebuilt = 0
    with path.open(errors='replace') as stream:
        for line in stream:
            if line.startswith('{'):
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict) and msg.get('reason') == 'compiler-artifact':
                        if msg.get('fresh') is True:
                            fresh += 1
                        elif msg.get('fresh') is False:
                            rebuilt += 1
                        continue
                except ValueError:
                    pass
            reasons.update(classify(line))
    return dict(reasons=sorted(reasons), fresh=fresh, rebuilt=rebuilt, log_sha256=checksum(path))


def disk(slot):
    return sum((Path(d) / name).lstat().st_blocks * 512 for d, _, files in os.walk(slot)
               for name in files)


@contextmanager
def private_log(path):
    # Raw bytes have no directory entry. Publish only a filtered local log.
    secret = re.compile(r'(?i)(?:authorization|cookie|password|(?:api[_-]?)?token|api[_-]?key)["\s]*[:=]|bearer\s+|://[^/ ]+:[^/ ]+@')
    with tempfile.TemporaryFile(dir=Path(path).parent) as raw:
        try:
            yield raw
        finally:
            raw.seek(0)
            with open(path, 'x', encoding='utf-8') as log:
                for line in raw:
                    text = line.decode(errors='replace')
                    log.write('[REDACTED]\n' if secret.search(text) else text)


def supervise(argv, root, env, fd, row, receipt, timeout):
    # The open file description is inherited so killing the wrapper does
    # not immediately release admission while Cargo is still running.
    with private_log(row['log']) as log:
        proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True, pass_fds=(fd,))
        def cancel(signum, frame):
            raise InterruptedError(f'interrupted by signal {signum}')
        previous = {s: signal.signal(s, cancel) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            row.update(child_pid=proc.pid, started=now(), argv=argv, status='RUNNING')
            save(receipt, row)
            end = time.monotonic() + timeout
            while True:
                pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    row.update(exit_code=proc.returncode, cpu_s=usage.ru_utime+usage.ru_stime,
                               max_rss_kib=usage.ru_maxrss)
                    return
                if time.monotonic() >= end:
                    raise TimeoutError('execution timeout')
                time.sleep(.04)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                row['exit_code'] = proc.returncode


def execute(home, registry, args):
    cmd = args.command
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]
    if not cmd and args.action == 'claim':
        cmd = ['cargo', 'check', '--locked']
    require(not os.environ.get('TT_BUILD_ACTIVE'), 'nested cargo wrapper rejected')
    require(0 < args.jobs <= registry['cpu'] - registry['reserve']
            and 0 < args.memory_mib <= registry['memory_mib'], 'request exceeds total budget')
    require(0 < args.timeout <= 86400, 'invalid timeout')
    binding = registry['tasks'][args.task]
    row, root, env, cargo = plan(home, args.task, binding, cmd)
    run = uuid.uuid4().hex
    receipt = home / 'runs' / (run + '.json')
    row.update(run_id=run, requested=cmd, jobs=args.jobs, memory_mib=args.memory_mib,
               test_threads=1, pid=os.getpid(), status='QUEUED', queued=now(), wait_reasons=[],
               log=str(home / 'runs' / (run + '.log')), exit_code=None, reasons=[],
               action=args.action)
    save(receipt, row)
    if args.action == 'run':
        save(home / 'latest' / (args.task + '.json'), dict(run_id=run))
    start = time.monotonic()
    fd = None
    try:
        while True:
            fd, reason = admit(home, registry, row)
            row['queue_s'] = time.monotonic() - start
            if fd is not None:
                break
            if reason not in row['wait_reasons']:
                row['wait_reasons'].append(reason)
                save(receipt, row)
            if row['queue_s'] >= args.timeout or args.action == 'claim':
                raise TimeoutError('waiting for ' + reason)
            time.sleep(.08)
        slot = create_slot(home, row)
        env['TMPDIR'] = str(slot / 'tmp')
        current, *_ = plan(home, args.task, binding, cmd)
        require(all(row[k] == v for k, v in current.items()), 'inputs changed while queued')
        verify_dirs(root, env, cargo, row)
        if args.action == 'claim':
            row.update(status='AVAILABLE', reserved=False, log=None)
            return row
        argv = [cargo, *cmd[1:], '-j', str(args.jobs), '--message-format=json']
        if '--offline' not in cmd:
            argv.append('--offline')
        supervise(argv, root, env, fd, row, receipt, args.timeout)
        row.update(disk_bytes=disk(slot))
        final, *_ = plan(home, args.task, binding, cmd)
        row['inputs_changed'] = any(v != final[k] for k, v in current.items())
        row['status'] = 'UNKNOWN' if row['inputs_changed'] else 'FAIL' if row['exit_code'] else 'PASS'
    except MetadataError as err:
        row.update(status='BLOCKED', reasons=sorted(classify(err.detail)), error=str(err))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as err:
        row.update(status='BLOCKED' if 'child_pid' not in row else 'UNKNOWN', error=str(err))
    finally:
        try:
            if row['log'] and Path(row['log']).is_file():
                row.update(diagnose(Path(row['log'])))
            else:
                row['log'] = None
            row.update(ended=now(), elapsed_s=time.monotonic()-start)
            save(receipt, row)
        finally:
            if fd is not None:
                os.close(fd)
    return row
