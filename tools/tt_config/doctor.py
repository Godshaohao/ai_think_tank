"""Unified layered diagnostics (`tt doctor` / `tt status`) per v1.0 §3.3.

Every capability reports:
  capability, desired_mode, effective_mode, status, reason_code, source,
  observed_at, host_instance_id, evidence_ref, verification_level.

Status taxonomy:
  DISABLED | CONFIGURED | LOADED | READY | ACTIVE | VERIFIED | DEGRADED | BLOCKED | NOT_TESTED | UNKNOWN.
Setting environment variables alone NEVER claims LOADED/ACTIVE/VERIFIED.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from tt_coord.store import SCHEMA_VERSION, coord_home, db_path, doctor as coord_db_doctor, project_status
from .config import (
    check_private_local_dir,
    detect_mount,
    detect_opencode_host,
    load_project_config,
    redact_env_snapshot,
    stable_host_instance_id,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _entry(capability, *, desired_mode, effective_mode, status, reason_code, source,
           host_id, evidence_ref=None, verification_level='NONE'):
    return dict(
        capability=capability,
        desired_mode=desired_mode,
        effective_mode=effective_mode,
        status=status,
        reason_code=reason_code,
        source=source,
        observed_at=utc_now(),
        host_instance_id=host_id,
        evidence_ref=evidence_ref,
        verification_level=verification_level,
    )


def _read_latest_loaded_event(runtime_dir):
    ev_path = Path(runtime_dir) / 'events.jsonl'
    if not ev_path.is_file() or ev_path.is_symlink():
        return None
    latest = None
    try:
        with ev_path.open('rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            for raw in f.read().splitlines():
                try:
                    obj = json.loads(raw.decode('utf-8'))
                    if isinstance(obj, dict) and obj.get('kind') == 'loaded':
                        latest = obj
                except (UnicodeDecodeError, ValueError):
                    continue
    except OSError:
        return None
    return latest


def unified_doctor(*, project_id=None, workspace=None, cli_path=None, env=None,
                   _override_coord_fstype=None, _override_home_fstype=None):
    """Run read-only layered diagnostics across host, storage, coord DB, runtime, and 7 capabilities."""
    e = dict(os.environ) if env is None else dict(env)
    host_id = stable_host_instance_id()
    ws = Path(workspace).resolve() if workspace else Path.cwd().resolve()
    proj_cfg_info = {'found': False, 'path': str(ws / '.thinktank' / 'config.toml'), 'config': None}
    cfg_error = None
    try:
        proj_cfg_info = load_project_config(ws)
    except Exception as exc:  # noqa: BLE001
        cfg_error = str(exc)
    cfg = proj_cfg_info['config'] or {}

    entries = []

    # 1. Host CLI detection
    host = detect_opencode_host(cli_path or e.get('THINKTANK_OPENCODE_CLI'))
    if not host['found']:
        entries.append(_entry(
            'host_cli', desired_mode='opencode-2.5.0', effective_mode='missing',
            status='BLOCKED', reason_code=host['reason_code'], source='host_probe', host_id=host_id,
        ))
    elif host['is_target_250_cli']:
        entries.append(_entry(
            'host_cli', desired_mode='opencode-2.5.0', effective_mode=host['version'] or '2.5.x',
            status='READY', reason_code=host['reason_code'], source=host['path'],
            host_id=host_id, evidence_ref=host['path'], verification_level='HOST',
        ))
    else:
        entries.append(_entry(
            'host_cli', desired_mode='opencode-2.5.0', effective_mode=host['version'] or host['kind'],
            status='BLOCKED', reason_code=host['reason_code'], source=host['path'],
            host_id=host_id, evidence_ref=host['path'], verification_level='NONE',
        ))

    # 2. Filesystem & TT_COORD_HOME check
    raw_coord = e.get('TT_COORD_HOME') or str(Path.home() / '.tt-coord')
    coord_dir_chk = check_private_local_dir(raw_coord, _override_fstype=_override_coord_fstype)
    home_mount = detect_mount(Path.home(), _override_fstype=_override_home_fstype)
    db_info = None
    if not coord_dir_chk['ok']:
        entries.append(_entry(
            'coord_db', desired_mode='sqlite_wal_local', effective_mode='unavailable',
            status='BLOCKED', reason_code=';'.join(coord_dir_chk['issues']),
            source=raw_coord, host_id=host_id,
        ))
    else:
        cpath = Path(raw_coord)
        if not (cpath / 'coord.sqlite').is_file():
            entries.append(_entry(
                'coord_db', desired_mode='sqlite_wal_local', effective_mode='uninitialized',
                status='CONFIGURED' if e.get('TT_COORD_HOME') else 'DISABLED',
                reason_code='COORD_DB_NOT_INITIALIZED', source=raw_coord, host_id=host_id,
            ))
        else:
            try:
                db_info = coord_db_doctor(cpath)
                st = 'READY' if db_info.get('status') == 'OK' else 'DEGRADED'
                entries.append(_entry(
                    'coord_db', desired_mode=f'schema_v{SCHEMA_VERSION}_wal',
                    effective_mode=f"schema_v{db_info.get('schema_version')}_{db_info.get('journal_mode')}",
                    status=st, reason_code='OK' if st == 'READY' else db_info.get('status', 'DEGRADED'),
                    source=db_info.get('db', raw_coord), host_id=host_id,
                    evidence_ref=db_info.get('db'), verification_level='OFFLINE',
                ))
            except Exception as exc:  # noqa: BLE001
                entries.append(_entry(
                    'coord_db', desired_mode='sqlite_wal_local', effective_mode='error',
                    status='BLOCKED', reason_code=f'COORD_DB_ERROR:{exc}', source=raw_coord, host_id=host_id,
                ))

    # 3. Project registration check (if project_id provided or found in config.toml)
    eff_project = project_id or (cfg.get('project', {}).get('id') if isinstance(cfg, dict) else None)
    if eff_project and db_info and db_info.get('db_health') == 'OK':
        try:
            ps = project_status(Path(raw_coord), eff_project)
            entries.append(_entry(
                'project_registration', desired_mode=eff_project, effective_mode=eff_project,
                status='READY', reason_code='PROJECT_REGISTERED',
                source=raw_coord, host_id=host_id,
                evidence_ref=f"worktrees={len(ps.get('worktrees', []))},sources={len(ps.get('sources', []))}",
                verification_level='OFFLINE',
            ))
        except Exception as exc:  # noqa: BLE001
            entries.append(_entry(
                'project_registration', desired_mode=eff_project, effective_mode='unregistered',
                status='BLOCKED', reason_code=f'PROJECT_NOT_REGISTERED:{exc}',
                source=raw_coord, host_id=host_id,
            ))
    else:
        entries.append(_entry(
            'project_registration', desired_mode=eff_project or 'unspecified', effective_mode='unknown',
            status='NOT_TESTED' if not eff_project else 'BLOCKED',
            reason_code='NO_PROJECT_SPECIFIED' if not eff_project else 'COORD_DB_UNAVAILABLE',
            source=proj_cfg_info['path'], host_id=host_id,
        ))

    # 4. Runtime plugin & local state path
    rt_mode = e.get('THINKTANK_RUNTIME_MODE') or (cfg.get('runtime', {}).get('mode') if proj_cfg_info['found'] else 'disabled')
    state_home = e.get('TT_STATE_HOME')
    rt_dir = (Path(state_home) / 'runtime') if state_home else (ws / '.thinktank' / 'runtime-v2')
    loaded_ev = _read_latest_loaded_event(rt_dir)
    if rt_mode == 'disabled':
        rt_status, rt_reason = 'DISABLED', 'RUNTIME_MODE_DISABLED'
    elif loaded_ev is not None:
        # Only report LOADED when an actual plugin loaded event exists on disk!
        rt_status, rt_reason = 'LOADED', f"LOADED_AT:{loaded_ev.get('at', 'unknown')}"
    else:
        # Setting env var alone NEVER reports ACTIVE or LOADED!
        rt_status, rt_reason = 'CONFIGURED', 'ENV_OR_CONFIG_SET_NO_HOST_LOADED_EVENT'
    entries.append(_entry(
        'runtime_v2', desired_mode=rt_mode,
        effective_mode=loaded_ev.get('mode', 'unobserved') if loaded_ev else 'unobserved',
        status=rt_status, reason_code=rt_reason,
        source=str(rt_dir), host_id=host_id,
        evidence_ref=str(rt_dir / 'events.jsonl') if loaded_ev else None,
        verification_level='HOST' if loaded_ev else 'NONE',
    ))

    # 5. Decoupled governance switches (ownership / recovery / review / code_mode)
    strict_legacy = e.get('THINKTANK_STRICT_ORCHESTRATION', '').lower() in ('1', 'true')
    own_mode = e.get('THINKTANK_OWNERSHIP_MODE') or ('enforce' if strict_legacy else cfg.get('ownership', {}).get('mode', 'observe'))
    rec_mode = e.get('THINKTANK_RECOVERY_MODE') or ('auto' if strict_legacy and e.get('THINKTANK_RECOVERY_CONFIG') else cfg.get('recovery', {}).get('mode', 'manual'))
    rev_mode = e.get('THINKTANK_REVIEW_MODE') or cfg.get('review', {}).get('mode', 'observe')
    cm_mode = e.get('THINKTANK_CODE_MODE') or cfg.get('code_mode', {}).get('mode', 'readonly')

    entries.append(_entry(
        'ownership_guard', desired_mode=own_mode, effective_mode='unobserved' if not loaded_ev else own_mode,
        status='LOADED' if loaded_ev else 'CONFIGURED',
        reason_code='STRICT_LEGACY_FLAG' if strict_legacy else 'POLICY_MODE',
        source='env/config', host_id=host_id,
    ))
    rec_cfg = e.get('THINKTANK_RECOVERY_CONFIG')
    rec_status = 'DISABLED' if rec_mode == 'off' else (
        'BLOCKED' if rec_mode == 'auto' and not (rec_cfg and Path(rec_cfg).is_file()) else 'CONFIGURED'
    )
    entries.append(_entry(
        'recovery', desired_mode=rec_mode, effective_mode='blocked_missing_bridge' if rec_status == 'BLOCKED' else rec_mode,
        status=rec_status,
        reason_code='MISSING_RECOVERY_BRIDGE_CONFIG' if rec_status == 'BLOCKED' else 'DECOUPLED_RECOVERY_POLICY',
        source=rec_cfg or 'env/config', host_id=host_id,
    ))
    entries.append(_entry(
        'review_scheduler', desired_mode=rev_mode, effective_mode=rev_mode,
        status='READY' if (db_info and db_info.get('db_health') == 'OK') else 'CONFIGURED',
        reason_code='OBSERVE_DEFAULT_NO_MODEL_SPAWN' if rev_mode == 'observe' else 'CONFIGURED_AWAITING_HOST_BRIDGE',
        source='tt_coord.review_scheduler', host_id=host_id,
    ))
    entries.append(_entry(
        'code_mode', desired_mode=cm_mode, effective_mode=cm_mode,
        status='DISABLED' if cm_mode == 'off' else 'CONFIGURED',
        reason_code='READONLY_DEFAULT_FAIL_CLOSED' if cm_mode == 'readonly' else f'CODE_MODE:{cm_mode}',
        source='policy/config', host_id=host_id,
    ))

    # 6. Build / sccache / MCP / Slash commands
    sccache_path = shutil.which('sccache')
    entries.append(_entry(
        'build_sccache', desired_mode='optional_ab', effective_mode='installed' if sccache_path else 'absent',
        status='READY' if sccache_path else 'NOT_TESTED',
        reason_code='SCCACHE_INSTALLED_AB_NOT_RUN' if sccache_path else 'SCCACHE_NOT_INSTALLED',
        source=sccache_path or 'PATH', host_id=host_id,
    ))
    cmd_dir = REPO_ROOT / '.opencode' / 'commands'
    cmd_files = sorted(cmd_dir.glob('tt-*.md')) if cmd_dir.is_dir() else []
    entries.append(_entry(
        'slash_commands', desired_mode='tt-*.md', effective_mode=f'{len(cmd_files)}_commands',
        status='READY' if cmd_files else 'DISABLED',
        reason_code='COMMANDS_PRESENT_HOST_DISCOVERY_UNVERIFIED' if cmd_files else 'NO_COMMANDS_DIR',
        source=str(cmd_dir), host_id=host_id, evidence_ref=str(cmd_dir) if cmd_files else None,
    ))

    overall = 'OK'
    if cfg_error or any(x['status'] == 'BLOCKED' for x in entries if x['capability'] in ('coord_db',)):
        overall = 'BLOCKED'
    elif any(x['status'] in ('DEGRADED', 'BLOCKED') for x in entries):
        overall = 'DEGRADED'

    return dict(
        status=overall,
        schema_version=1,
        host_instance_id=host_id,
        workspace=str(ws),
        project_config=dict(found=proj_cfg_info['found'], path=proj_cfg_info['path'], error=cfg_error),
        home_mount=home_mount,
        coord_dir=coord_dir_chk,
        env_whitelist=redact_env_snapshot(e),
        capabilities=entries,
    )
