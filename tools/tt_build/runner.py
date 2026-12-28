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

from .project import MetadataError, checksum, ident, plan, require, verify_dirs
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
            row.update(child_pid=proc.pid, started=now(), argv=argv,
                       status='RUNNING', execution_status='RUNNING')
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


def verify_evidence(home, row):
    """Verify log file existence, canonical binding to run_id, and SHA-256 digest."""
    run_id = row.get('run_id')
    if not run_id:
        return 'UNKNOWN', None, 'missing run_id'
    try:
        rid = ident(run_id)
    except ValueError:
        return 'MISMATCH', None, 'invalid run_id'
    log_ref = row.get('log')
    if not log_ref:
        return 'MISSING', None, 'no log reference recorded'
    try:
        expected_log = (home / 'runs' / (rid + '.log')).resolve(strict=False)
        raw_path = Path(log_ref)
        if raw_path != expected_log or not raw_path.is_relative_to(home / 'runs'):
            return 'MISMATCH', None, 'log path does not match receipt run_id'
        if raw_path.is_symlink():
            return 'MISMATCH', None, 'log path is a symlink'
        if not raw_path.exists():
            return 'MISSING', None, 'log file missing'
        if raw_path.resolve(strict=True) != expected_log or not raw_path.is_file():
            return 'MISMATCH', None, 'log path is not a regular canonical file'
        expected_sha = row.get('log_sha256')
        if not expected_sha:
            return 'UNKNOWN', None, 'receipt lacks log_sha256'
        actual_sha = checksum(raw_path)
        if actual_sha != expected_sha:
            return 'MISMATCH', actual_sha, 'log sha256 mismatch'
        extra_refs = row.get('evidence_refs')
        is_v2 = int(row.get('schema_version') or 1) >= 2
        if is_v2:
            if not isinstance(extra_refs, list):
                return 'MISMATCH', actual_sha, 'evidence_refs must be a list for v2 receipts'
            matched_log_ref = False
            for ref in extra_refs:
                if isinstance(ref, dict) and ref.get('kind') == 'filtered_log':
                    if ref.get('ref') != log_ref or ref.get('sha256') != expected_sha:
                        return 'MISMATCH', actual_sha, 'evidence_refs disagrees with receipt log'
                    matched_log_ref = True
            if not matched_log_ref:
                return 'MISMATCH', actual_sha, 'v2 receipt missing matching filtered_log entry in evidence_refs'
        elif isinstance(extra_refs, list):
            for ref in extra_refs:
                if isinstance(ref, dict) and ref.get('kind') == 'filtered_log':
                    if ref.get('ref') != log_ref or ref.get('sha256') != expected_sha:
                        return 'MISMATCH', actual_sha, 'evidence_refs disagrees with receipt log'
        return 'VERIFIED', actual_sha, None
    except OSError as exc:
        return 'UNKNOWN', None, str(exc)


def execute(home, registry, args):
    cmd = args.command
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]
    if not cmd and args.action == 'claim':
        cmd = ['cargo', 'check', '--locked']
    require(not os.environ.get('TT_BUILD_ACTIVE'), 'nested cargo wrapper rejected')
    require(0 < args.jobs <= registry['cpu'] - registry['reserve'], 'request exceeds total CPU budget')
    require(0 < args.timeout <= 86400, 'invalid timeout')
    binding = registry['tasks'][args.task]
    row, root, env, cargo = plan(home, args.task, binding, cmd)
    run = uuid.uuid4().hex
    receipt = home / 'runs' / (run + '.json')
    row.update(schema_version=2, run_id=run, requested=cmd, jobs=args.jobs,
               test_threads=1, pid=os.getpid(), status='QUEUED', execution_status='QUEUED',
               candidate_status='UNKNOWN', evidence_status='UNKNOWN', acceptance_eligible=False,
               evidence_refs=[], queued=now(), wait_reasons=[],
               log=str(home / 'runs' / (run + '.log')), exit_code=None, reasons=[],
               action=args.action)
    if getattr(args, 'memory_mib', None) is not None:
        row['deprecated_ignored'] = ['--memory-mib']
    save(receipt, row)
    if args.action == 'run':
        save(home / 'latest' / (args.task + '.json'), dict(run_id=run))
    start = time.monotonic()
    fd = None
    try:
        require(not row.get('declared_inputs_missing'),
                'missing required declared inputs: ' + ', '.join(row.get('declared_inputs_missing', [])))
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
        require(not current.get('declared_inputs_missing'),
                'missing required declared inputs while queued')
        cmp_keys = [k for k in current if k not in ('build_dir',)]
        require(all(row[k] == current[k] for k in cmp_keys), 'inputs changed while queued')
        verify_dirs(root, env, cargo, row)
        if args.action == 'claim':
            row.update(status='AVAILABLE', execution_status='AVAILABLE', candidate_status='MATCH',
                       evidence_status='UNKNOWN', acceptance_eligible=False, reserved=False, log=None)
            return row
        argv = [cargo, *cmd[1:], '-j', str(args.jobs), '--message-format=json']
        if '--offline' not in cmd:
            argv.append('--offline')
        supervise(argv, root, env, fd, row, receipt, args.timeout)
        row.update(disk_bytes=disk(slot))
        final, *_ = plan(home, args.task, binding, cmd)
        missing_after = bool(final.get('declared_inputs_missing'))
        changed = any(v != final[k] for k, v in current.items())
        row['inputs_changed'] = changed
        exec_status = 'UNKNOWN' if (changed or missing_after) else 'FAIL' if row['exit_code'] else 'PASS'
        row['execution_status'] = exec_status
        row['candidate_status'] = 'UNKNOWN' if missing_after else 'STALE' if changed else 'MATCH'
        row['status'] = exec_status
    except MetadataError as err:
        row.update(status='BLOCKED', execution_status='BLOCKED',
                   reasons=sorted(classify(err.detail)), error=str(err))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as err:
        st = 'BLOCKED' if 'child_pid' not in row else 'UNKNOWN'
        row.update(status=st, execution_status=st, error=str(err))
    finally:
        try:
            if row['log'] and Path(row['log']).is_file():
                row.update(diagnose(Path(row['log'])))
                row['evidence_refs'] = [
                    {'kind': 'filtered_log', 'ref': row['log'], 'sha256': row['log_sha256']}
                ]
                ev_status, _, _ = verify_evidence(home, row)
                row['evidence_status'] = ev_status
            else:
                row['log'] = None
                row['evidence_refs'] = []
                row['evidence_status'] = 'UNKNOWN' if row.get('execution_status') in ('AVAILABLE', 'BLOCKED') else 'MISSING'
            row['acceptance_eligible'] = (
                row.get('execution_status') == 'PASS'
                and row.get('candidate_status') == 'MATCH'
                and row.get('evidence_status') == 'VERIFIED'
                and not row.get('inputs_changed', False)
                and not row.get('declared_inputs_missing')
            )
            row.update(ended=now(), elapsed_s=time.monotonic() - start)
            save(receipt, row)
        finally:
            if fd is not None:
                os.close(fd)
    return row
