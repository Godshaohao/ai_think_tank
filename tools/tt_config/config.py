"""Project config (.thinktank/config.toml), filesystem mount probes, and host CLI detection."""
from __future__ import annotations

import datetime
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tomllib

from tt_build.project import require
from tt_build.state import local

NETWORK_FS_TYPES = frozenset({
    'nfs', 'nfs4', 'cifs', 'smb', 'smb3', 'smbfs', 'sshfs', 'fuse.sshfs',
    'glusterfs', 'ceph', 'lustre', 'gpfs', 'afs', '9p', 'davfs', 'fuse.rclone',
})

SAFE_ENV_WHITELIST = (
    'TT_COORD_HOME',
    'TT_STATE_HOME',
    'TT_BUILD_HOME',
    'THINKTANK_RUNTIME_MODE',
    'THINKTANK_TASK_GUARD_MODE',
    'THINKTANK_TASK_UNBOUND_POLICY',
    'THINKTANK_STRICT_ORCHESTRATION',
    'THINKTANK_OWNERSHIP_MODE',
    'THINKTANK_DISPATCH_GUARD_MODE',
    'THINKTANK_RECOVERY_MODE',
    'THINKTANK_REVIEW_MODE',
    'THINKTANK_CODE_MODE',
    'THINKTANK_MODEL_PROFILE',
    'THINKTANK_TRANSPORT_ENABLED',
    'THINKTANK_TOOL_STREAM_PROXY',
    'THINKTANK_RUNTIME_HOST_VERSION',
    'THINKTANK_RECOVERY_CONFIG',
    'THINKTANK_REVIEW_BRIDGE_CONFIG',
    'THINKTANK_REVIEW_AUTHORIZATION',
    'THINKTANK_OPENCODE_CLI',
    'RUSTC_WRAPPER',
    'SCCACHE_DIR',
)

VALID_RUNTIME_MODES = ('disabled', 'observe', 'enforce')
VALID_GUARD_MODES = ('observe', 'enforce')
VALID_TASK_MODES = ('light', 'strict', 'disabled', 'observe', 'enforce')
VALID_RECOVERY_MODES = ('off', 'observe', 'manual', 'auto')
VALID_REVIEW_MODES = ('observe', 'manual', 'auto', 'enforce')
VALID_CODE_MODES = ('off', 'readonly', 'controlled')


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def stable_host_instance_id():
    host = os.uname().nodename if hasattr(os, 'uname') else 'unknown-host'
    raw = f'{host}:{os.getuid()}'
    return f'host-{hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]}'


def detect_mount(path, *, _override_fstype=None):
    """Detect filesystem mount type for path (or nearest existing ancestor) without modifying disk."""
    p = Path(path)
    probe = p
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if _override_fstype is not None:
        fstype = str(_override_fstype).lower()
        return dict(
            path=str(p),
            probed_ancestor=str(probe),
            fstype=fstype,
            target=str(probe),
            is_local=fstype not in NETWORK_FS_TYPES,
        )
    fstype = 'unknown'
    target = str(probe)
    try:
        out = subprocess.check_output(
            ['findmnt', '-n', '-o', 'FSTYPE,TARGET', '-T', str(probe)],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        ).strip()
        if out:
            parts = out.split(None, 1)
            fstype = parts[0].lower()
            if len(parts) > 1:
                target = parts[1].strip()
    except (OSError, subprocess.SubprocessError):
        try:
            local(probe)
            fstype = 'local_verified'
        except ValueError:
            fstype = 'network_or_rejected'
    is_local = fstype not in NETWORK_FS_TYPES and fstype != 'network_or_rejected'
    if is_local and probe.exists():
        try:
            local(probe)
        except ValueError:
            is_local = False
            if fstype == 'unknown':
                fstype = 'network_or_rejected'
    return dict(
        path=str(p),
        probed_ancestor=str(probe),
        fstype=fstype,
        target=target,
        is_local=is_local,
    )


def detect_opencode_host(cli_path=None):
    """Probe the real OpenCode binary; never conflates desktop opencode-rune 2.6.4 with CLI v2.5.0."""
    candidate = cli_path or os.environ.get('THINKTANK_OPENCODE_CLI')
    candidates = [candidate] if candidate else [
        '/tools/dk/tools/opencode/2.5.0/opencode.bin',
        'opencode-cli',
        'opencode',
    ]
    resolved = None
    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.is_absolute():
            if p.is_file() and os.access(p, os.X_OK):
                resolved = str(p)
                break
        else:
            import shutil
            found = shutil.which(item)
            if found:
                resolved = found
                break
    if not resolved:
        return dict(
            found=False, path=None, version=None, kind='MISSING',
            is_target_250_cli=False, reason_code='HOST_CLI_MISSING',
        )
    try:
        out = subprocess.check_output(
            [resolved, '--version'], stderr=subprocess.STDOUT, text=True, timeout=5
        ).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return dict(
            found=True, path=resolved, version=None, kind='UNEXECUTABLE',
            is_target_250_cli=False, reason_code=f'HOST_CLI_ERROR:{exc.__class__.__name__}',
        )
    lower = out.lower()
    if 'opencode-rune' in lower:
        kind = 'DESKTOP_RUNE'
        is_250 = False
        reason = 'DESKTOP_RUNE_NOT_TARGET_CLI_2_5_0'
    elif re.search(r'\b2\.5\.\d+\b', out):
        kind = 'OPENCODE_CLI_2_5'
        is_250 = True
        reason = 'TARGET_CLI_2_5_FOUND'
    else:
        kind = 'OPENCODE_OTHER'
        is_250 = False
        reason = 'NON_2_5_HOST_VERSION'
    return dict(
        found=True,
        path=resolved,
        version=out.splitlines()[0][:120] if out else None,
        kind=kind,
        is_target_250_cli=is_250,
        reason_code=reason,
    )


def redact_env_snapshot(env=None):
    """Return ONLY whitelisted env keys with secret-bearing values redacted."""
    src = env if env is not None else os.environ
    secret_re = re.compile(r'(?:token|secret|key|pass|auth|bearer|cookie|sk-|ghp_)', re.I)
    out = {}
    for k in SAFE_ENV_WHITELIST:
        if k in src and src[k] != '':
            val = src[k]
            if secret_re.search(val):
                out[k] = '[REDACTED]'
            else:
                out[k] = val
    return out


def default_project_config():
    return {
        'version': 1,
        'project': {'id': None},
        'coordination': {'enabled': False, 'backend': 'sqlite'},
        'storage': {
            'active_project_budget_mib': 512,
            'warn_pct': 70,
            'soft_limit_pct': 85,
            'critical_pct': 95,
            'warm_retention_days': 30,
        },
        'runtime': {'mode': 'enforce'},
        'ownership': {'mode': 'observe'},
        'task_guard': {'mode': 'light'},
        'dispatch_guard': {'mode': 'observe'},
        'recovery': {'mode': 'manual'},
        'code_mode': {'mode': 'readonly'},
        'review': {'mode': 'observe', 'interval_active_minutes': 45, 'min_interval_minutes': 20},
    }


def load_project_config(workspace_root):
    """Load optional `.thinktank/config.toml` safely; forbids overriding trusted host/local paths."""
    root = Path(workspace_root).resolve(strict=True)
    cfg_path = root / '.thinktank' / 'config.toml'
    base = default_project_config()
    if not cfg_path.exists():
        return dict(found=False, path=str(cfg_path), config=base)
    require(not cfg_path.is_symlink() and cfg_path.is_file(), 'project config.toml must be a regular non-symlink file')
    raw = tomllib.loads(cfg_path.read_text(encoding='utf-8'))
    require(isinstance(raw, dict) and raw.get('version') == 1, 'project config.toml requires version = 1')

    # SECURITY (§4.1): Project config MUST NOT inject trusted host/approval/absolute local roots!
    forbidden_top = {'trusted_host', 'approval_dir', 'host_cli', 'local_root', 'tt_coord_home', 'tt_state_home', 'tt_build_home'}
    bad_keys = forbidden_top.intersection(k.lower() for k in raw.keys())
    require(not bad_keys, f'project config.toml cannot specify host-trusted keys: {sorted(bad_keys)}')
    for sec_name, sec_val in raw.items():
        if isinstance(sec_val, dict):
            nested_bad = forbidden_top.intersection(k.lower() for k in sec_val.keys())
            require(not nested_bad, f'project config.toml [{sec_name}] cannot specify host-trusted keys: {sorted(nested_bad)}')

    merged = default_project_config()
    for sec in ('project', 'coordination', 'storage', 'runtime', 'ownership',
                'task_guard', 'dispatch_guard', 'recovery', 'code_mode', 'review'):
        if isinstance(raw.get(sec), dict):
            merged[sec].update(raw[sec])

    require(merged['runtime']['mode'] in VALID_RUNTIME_MODES, f"invalid runtime.mode: {merged['runtime']['mode']}")
    require(merged['ownership']['mode'] in VALID_GUARD_MODES, f"invalid ownership.mode: {merged['ownership']['mode']}")
    require(merged['task_guard']['mode'] in VALID_TASK_MODES, f"invalid task_guard.mode: {merged['task_guard']['mode']}")
    require(merged['dispatch_guard']['mode'] in VALID_GUARD_MODES, f"invalid dispatch_guard.mode: {merged['dispatch_guard']['mode']}")
    require(merged['recovery']['mode'] in VALID_RECOVERY_MODES, f"invalid recovery.mode: {merged['recovery']['mode']}")
    require(merged['code_mode']['mode'] in VALID_CODE_MODES, f"invalid code_mode.mode: {merged['code_mode']['mode']}")
    require(merged['review']['mode'] in VALID_REVIEW_MODES, f"invalid review.mode: {merged['review']['mode']}")
    budget = int(merged['storage']['active_project_budget_mib'])
    require(1 <= budget <= 102400, 'storage.active_project_budget_mib out of safe bounds [1, 102400]')
    return dict(found=True, path=str(cfg_path), config=merged)


def check_private_local_dir(path, *, _override_fstype=None):
    """Inspect a candidate local root without modifying it (read-only)."""
    p = Path(path)
    issues = []
    if not p.is_absolute():
        issues.append('NOT_ABSOLUTE')
    if '..' in p.parts:
        issues.append('PATH_TRAVERSAL')
    if p.is_symlink():
        issues.append('IS_SYMLINK')
    mount = detect_mount(p, _override_fstype=_override_fstype)
    if not mount['is_local']:
        issues.append(f"NETWORK_OR_UNTRUSTED_FS:{mount['fstype']}")
    exists = p.exists()
    uid_ok = True
    mode_ok = True
    if exists:
        st = os.lstat(p)
        if not stat.S_ISDIR(st.st_mode):
            issues.append('NOT_A_DIRECTORY')
        if st.st_uid != os.getuid():
            uid_ok = False
            issues.append(f'FOREIGN_OWNER_UID:{st.st_uid}')
        if st.st_mode & 0o077:
            mode_ok = False
            issues.append(f'PERMISSIONS_TOO_OPEN:{oct(st.st_mode & 0o777)}')
    return dict(
        path=str(p),
        exists=exists,
        mount=mount,
        uid_ok=uid_ok,
        mode_ok=mode_ok,
        ok=len(issues) == 0,
        issues=issues,
    )
