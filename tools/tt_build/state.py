"""Single Linux host, one private local home. Kernel-owned locks, never unlink them."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from .project import digest, environment, ident, load_inputs_manifest, require

CONTROL_DIRS = ('slots', 'locks', 'active', 'runs', 'latest')


def local(path):
    mounts = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        name = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4])
        if path.is_relative_to(name):
            mounts.append((len(name), line.split(' - ')[1].split()[0]))
    require(mounts and max(mounts)[1] in {'ext4', 'xfs', 'btrfs', 'tmpfs', 'overlay', 'zfs'},
            'private local filesystem required')


def private(path):
    require(path.is_absolute() and path == path.resolve(), 'require canonical path without symlinks')
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            'require user-owned mode 0700 directory')
    return path


def load(path):
    require(not path.is_symlink(), 'unexpected symlink')
    return json.loads(path.read_bytes())


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as out:
        json.dump(data, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def take(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


@contextlib.contextmanager
def gate(home):
    end = time.monotonic() + 5
    while (fd := take(home / 'gate.lock')) is None:
        require(time.monotonic() < end, 'admission gate busy')
        time.sleep(.025)
    try:
        yield
    finally:
        os.close(fd)


def host_cpu_info():
    """Return (available_cpu_count, cpu_source).

    Memory is intentionally NOT read or enforced as an admission limit (v1.1 spec 0.1).
    """
    cpu = len(os.sched_getaffinity(0))
    source = 'affinity'
    cpu_max = Path('/sys/fs/cgroup/cpu.max')
    if cpu_max.exists():
        try:
            raw = cpu_max.read_text().split()
            if len(raw) >= 2 and raw[0] != 'max':
                cgroup_cpu = max(1, int(raw[0]) // int(raw[1]))
                if cgroup_cpu < cpu:
                    cpu = cgroup_cpu
                    source = 'affinity+cgroup_v2'
                else:
                    source = 'affinity (cgroup_v2>=affinity)'
            else:
                source = 'affinity (cgroup_v2=max)'
        except (OSError, ValueError, ZeroDivisionError):
            source = 'affinity (cgroup_v2_unreadable)'
    return cpu, source


def host_limits():
    return host_cpu_info()[0]


def initialize(home, args):
    cpu, cpu_source = host_cpu_info()
    require(0 <= args.reserve < args.cpu <= cpu and args.disk_mib > 0,
            'invalid budget or exceeds host capacity')
    require(not (home / 'registry.json').exists(), 'already initialized')
    for entry in CONTROL_DIRS:
        private(home / entry)
    save(home / 'registry.json', dict(version=1, cpu=args.cpu, reserve=args.reserve,
                                     disk_mib=args.disk_mib, cpu_source=cpu_source, tasks={}))
    result = dict(status='READY', home=str(home), jobs=args.cpu - args.reserve,
                  host_cpu=cpu, cpu_source=cpu_source)
    if getattr(args, 'memory_mib', None) is not None:
        result['deprecated_ignored'] = ['--memory-mib']
    return result


def register(home, registry, args, row):
    task = ident(args.task)
    root = Path(row['root'])
    require(not root.is_relative_to(home) and not home.is_relative_to(root), 'keep home outside projects')
    require(not args.candidate or re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', args.candidate),
            'candidate must be full commit ID')
    project = ident(args.project)
    row['trusted_env'] = digest(environment(root))
    row.update(project=project, candidate=args.candidate)
    manifest_arg = getattr(args, 'inputs_manifest', None)
    if manifest_arg is not None:
        declared = load_inputs_manifest(manifest_arg, root, project)
        row['inputs_manifest'] = declared['inputs_manifest']
    for other in registry['tasks'].values():
        require((row['project'] == other['project']) == (row['common'] == other['common']),
                'inconsistent project identity')
    require(registry['tasks'].setdefault(task, row) == row, 'task already bound')
    save(home / 'registry.json', registry)
    return dict(status='REGISTERED', task=task, **row)


def active(home):
    rows = []
    for path in (home / 'active').glob('*.json'):
        fd = take(home / 'locks' / path.stem)
        if fd is None:
            rows.append(load(path))
        else:
            os.close(fd)
    return rows


def admit(home, registry, row):
    key = digest(row['slot'])
    with gate(home):
        used = active(home)
        if any(r['slot'] == row['slot'] for r in used):
            return None, 'slot_busy'
        cpu = host_limits()
        if sum(r['jobs'] for r in used) + row['jobs'] > min(cpu, registry['cpu']) - registry['reserve']:
            return None, 'cpu_budget'
        if shutil.disk_usage(home).free < registry['disk_mib'] * 1048576:
            return None, 'low_disk'
        fd = take(home / 'locks' / key)
        if fd is None:
            return None, 'slot_busy'
        try:
            save(home / 'active' / (key + '.json'), {k: row[k] for k in
                 ('slot', 'task', 'run_id', 'jobs', 'project')})
        except BaseException:
            os.close(fd)
            raise
        return fd, None


def create_slot(home, row):
    path = home / 'slots'
    for part in Path(row['slot']).parts:
        path = private(path / part)
    for child in ('target', 'build', 'tmp'):
        private(path / child)
    return path


def status(home, task, receipt_id=None):
    running = active(home)
    if receipt_id is not None:
        rid = ident(receipt_id)
        receipt_path = home / 'runs' / (rid + '.json')
        require(receipt_path.is_file() and not receipt_path.is_symlink(), 'unknown receipt')
        row = load(receipt_path)
        require(row.get('task') == task, 'receipt does not belong to requested task')
        run_id = rid
    else:
        latest = home / 'latest' / (task + '.json')
        if not latest.exists():
            return dict(task=task, status='REGISTERED', execution_status='REGISTERED',
                        candidate_status='UNKNOWN', evidence_status='UNKNOWN',
                        acceptance_eligible=False)
        run_id = ident(load(latest)['run_id'])
        receipt_path = home / 'runs' / (run_id + '.json')
        require(receipt_path.is_file() and not receipt_path.is_symlink(), 'missing receipt record')
        row = load(receipt_path)
    recorded = row.get('execution_status') or row.get('status')
    row['recorded_status'] = recorded
    exec_status = recorded
    if exec_status == 'RUNNING' and not any(r['run_id'] == run_id for r in running):
        exec_status = 'UNKNOWN'
    if exec_status == 'QUEUED' and not Path(f"/proc/{row.get('pid')}").exists():
        exec_status = 'UNKNOWN'
    row['execution_status'] = exec_status
    row['status'] = exec_status
    row['active'] = [r for r in running if r['task'] == task]
    return row


def reclaim(home):
    # Report only. No automatic deletion, even for completed slots.
    busy = {r['slot'] for r in active(home)}
    result = {}
    for marker in (home / 'active').glob('*.json'):
        r = load(marker)
        slot = r['slot']
        receipt = home / 'runs' / (ident(r['run_id']) + '.json')
        state = load(receipt)['status'] if receipt.exists() else 'UNKNOWN'
        result[slot] = ('ACTIVE' if slot in busy else
                        'REVIEW' if state in {'PASS', 'FAIL'} else 'UNKNOWN')
    return dict(dry_run=True, slots=result, deleted=0)
