"""Unified layered diagnostics (`tt doctor` / `tt status`) per v1.0 §3.3.

Every capability reports:
  capability, desired_mode, effective_mode, status, reason_code, source,
  observed_at, host_instance_id, evidence_ref, verification_level.

Status taxonomy:
  DISABLED | CONFIGURED | LOADED | READY | ACTIVE | VERIFIED | DEGRADED | BLOCKED | NOT_TESTED | UNKNOWN.
Setting environment variables alone NEVER claims LOADED/ACTIVE/VERIFIED.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import shutil
import sys

from tt_coord.store import SCHEMA_VERSION, connect, coord_home, db_path, doctor as coord_db_doctor, project_status
from .config import (
    check_private_local_dir,
    detect_mount,
    detect_opencode_host,
    redact_env_snapshot,
    resolve_effective_config,
    stable_host_instance_id,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _entry(capability, *, desired_mode, effective_mode, status, reason_code, source,
           host_id, evidence_ref=None, verification_level='NONE', age_seconds=None, detail=None):
    row = dict(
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
    if age_seconds is not None:
        row['age_seconds'] = age_seconds
    if detail is not None:
        row['detail'] = detail
    return row


def _event_age_seconds(at_str):
    if not isinstance(at_str, str) or not at_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(at_str.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return max(0, int((datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds()))
    except ValueError:
        return None


def _read_latest_loaded_event(runtime_dir):
    ev_path = Path(runtime_dir) / 'events.jsonl'
    if not ev_path.is_file() or ev_path.is_symlink():
        return None, None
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
        return latest, {'path': str(ev_path), 'size': size, 'age_seconds': _event_age_seconds(latest.get('at')) if latest else None}
    except OSError:
        return None, None


def _check_unimported_lag(coord_dir: Path, project_id: str | None):
    """Detect registered events sources with pending unimported bytes or stale cursors."""
    if not project_id or not (coord_dir / 'coord.sqlite').is_file():
        return []
    lags = []
    try:
        con = connect(coord_dir, readonly=True)
        try:
            rows = con.execute(
                "SELECT s.source_id, s.canonical_path, c.byte_offset, c.status, c.conflict_flag, c.updated_at "
                "FROM sources s LEFT JOIN import_cursors c ON c.project_id=s.project_id AND c.source_id=s.source_id "
                "WHERE s.project_id=? AND s.source_kind='events' AND s.status='ACTIVE'",
                (project_id,),
            ).fetchall()
            for r in rows:
                p = Path(r['canonical_path'])
                file_size = p.stat().st_size if p.is_file() and not p.is_symlink() else None
                offset = r['byte_offset'] if r['byte_offset'] is not None else 0
                pending = max(0, file_size - offset) if file_size is not None else None
                lags.append(dict(
                    source_id=r['source_id'],
                    path=r['canonical_path'],
                    file_size=file_size,
                    imported_offset=offset,
                    unimported_bytes=pending,
                    cursor_status=r['status'] or 'UNIMPORTED',
                    conflict_flag=r['conflict_flag'] or 0,
                    cursor_age_seconds=_event_age_seconds(r['updated_at']),
                ))
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return []
    return lags


def unified_doctor(*, project_id=None, workspace=None, cli_path=None, env=None,
                   _override_coord_fstype=None, _override_home_fstype=None):
    """Run read-only layered diagnostics across host, storage, coord DB, runtime, and 7 capabilities."""
    e = dict(os.environ) if env is None else dict(env)
    host_id = stable_host_instance_id()
    eff = resolve_effective_config(
        workspace=workspace,
        cli_overrides={'project_id': project_id} if project_id else None,
        env=e,
        _override_fstype=_override_coord_fstype,
    )
    ws = Path(eff['workspace'])
    proj_cfg_info = eff['project_config']
    cfg_error = '; '.join(eff['conflicts']) if eff['conflicts'] else None
    modes = eff['modes']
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
    raw_coord = eff['homes']['coord_home']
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

    # 2b. TT_STATE_HOME private 0700 preflight & PYTHONHOME cross-version conflict check
    raw_state = eff['homes'].get('state_home')
    if raw_state:
        st_chk = check_private_local_dir(raw_state)
        if not st_chk['ok']:
            entries.append(_entry(
                'state_home', desired_mode='private_0700_local', effective_mode='invalid',
                status='BLOCKED', reason_code=';'.join(st_chk['issues']),
                source=raw_state, host_id=host_id,
                detail={'remediation': f'mkdir -p "{raw_state}" && chmod 700 "{raw_state}"'},
            ))
        else:
            entries.append(_entry(
                'state_home', desired_mode='private_0700_local', effective_mode='private_0700_local',
                status='READY', reason_code='OK', source=raw_state, host_id=host_id,
                verification_level='OFFLINE',
            ))

    py_home = e.get('PYTHONHOME')
    if py_home:
        cur_prefix = str(Path(sys.prefix).resolve())
        try:
            ph_norm = str(Path(py_home).resolve())
        except OSError:
            ph_norm = str(py_home)
        mismatch = ph_norm != cur_prefix
        entries.append(_entry(
            'python_env', desired_mode='clean_python_env',
            effective_mode=f'PYTHONHOME={py_home}',
            status='DEGRADED' if mismatch else 'READY',
            reason_code='PYTHONHOME_MISMATCH_WITH_INTERPRETER' if mismatch else 'PYTHONHOME_MATCHES_INTERPRETER',
            source='env:PYTHONHOME', host_id=host_id,
            detail={
                'pythonhome': py_home,
                'sys_prefix': cur_prefix,
                'sys_executable': sys.executable,
                'note': 'coord-client.mjs, tui.mjs, and recovery-executor.mjs strip PYTHONHOME automatically; unset PYTHONHOME before running manual python3 CLI commands if versions differ.',
            },
        ))

    # 3. Project registration check
    eff_project = eff['project_id']
    source_lags = _check_unimported_lag(Path(raw_coord), eff_project) if (db_info and db_info.get('db_health') == 'OK') else []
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

    # 4. Runtime plugin & EXACT local state path (matches runtime.mjs resolveRuntimeStatePath!)
    rt_mode = modes['runtime']
    rt_dir = Path(eff['homes']['runtime_dir'])
    loaded_ev, ev_meta = _read_latest_loaded_event(rt_dir)
    matched_rt_dir = rt_dir
    if loaded_ev is None and source_lags:
        # Also probe registered events sources in coord DB (e.g. when worktree_id differs or linked worktree).
        for sl in source_lags:
            cand_dir = Path(sl['path']).parent
            cand_ev, cand_meta = _read_latest_loaded_event(cand_dir)
            if cand_ev is not None:
                loaded_ev, ev_meta, matched_rt_dir = cand_ev, cand_meta, cand_dir
                break

    if rt_mode == 'disabled':
        rt_status, rt_reason = 'DISABLED', 'RUNTIME_MODE_DISABLED'
    elif loaded_ev is not None:
        rt_status, rt_reason = 'LOADED', f"LOADED_AT:{loaded_ev.get('at', 'unknown')}"
    else:
        rt_status, rt_reason = 'CONFIGURED', 'ENV_OR_CONFIG_SET_NO_HOST_LOADED_EVENT'
    entries.append(_entry(
        'runtime_v2', desired_mode=rt_mode,
        effective_mode=loaded_ev.get('mode', 'unobserved') if loaded_ev else 'unobserved',
        status=rt_status, reason_code=rt_reason,
        source=str(matched_rt_dir), host_id=host_id,
        evidence_ref=str(matched_rt_dir / 'events.jsonl') if loaded_ev else None,
        verification_level='HOST' if loaded_ev else 'NONE',
        age_seconds=ev_meta.get('age_seconds') if ev_meta else None,
        detail={'expected_runtime_dir': str(rt_dir), 'source_lags': source_lags},
    ))

    # 5. Decoupled governance switches (ownership / dispatch / recovery / review / code_mode / chief_mode)
    own_mode = modes['ownership']
    rec_mode = modes['recovery']
    rev_mode = modes['review']
    cm_mode = modes['code_mode']
    chief_mode = modes['chief_mode']

    entries.append(_entry(
        'ownership_guard', desired_mode=own_mode,
        effective_mode=loaded_ev.get('ownershipMode', own_mode) if loaded_ev else 'unobserved',
        status='LOADED' if loaded_ev else 'CONFIGURED',
        reason_code='STRICT_LEGACY_FLAG' if modes['strict_legacy'] else 'POLICY_MODE',
        source='effective_config', host_id=host_id,
    ))
    entries.append(_entry(
        'chief_mode', desired_mode=chief_mode,
        effective_mode=loaded_ev.get('chiefMode', 'unobserved') if loaded_ev else 'unobserved',
        status='LOADED' if loaded_ev else ('CONFIGURED' if chief_mode != 'execution' else 'READY'),
        reason_code=f'CHIEF_MODE:{chief_mode}',
        source='effective_config', host_id=host_id,
    ))
    rec_cfg = e.get('THINKTANK_RECOVERY_CONFIG')
    rec_status = 'DISABLED' if rec_mode == 'off' else (
        'BLOCKED' if rec_mode == 'auto' and not (rec_cfg and Path(rec_cfg).is_file()) else 'CONFIGURED'
    )
    entries.append(_entry(
        'recovery', desired_mode=rec_mode, effective_mode='blocked_missing_bridge' if rec_status == 'BLOCKED' else rec_mode,
        status=rec_status,
        reason_code='MISSING_RECOVERY_BRIDGE_CONFIG' if rec_status == 'BLOCKED' else 'DECOUPLED_RECOVERY_POLICY',
        source=rec_cfg or 'effective_config', host_id=host_id,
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
        source='effective_config', host_id=host_id,
    ))

    # 6. Build / sccache / Slash commands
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

    unimported_any = any((sl.get('unimported_bytes') or 0) > 0 for sl in source_lags)
    overall = 'OK'
    if cfg_error or any(x['status'] == 'BLOCKED' for x in entries if x['capability'] in ('coord_db',)):
        overall = 'BLOCKED'
    elif unimported_any or any(x['status'] in ('DEGRADED', 'BLOCKED') for x in entries):
        overall = 'DEGRADED'

    return dict(
        status=overall,
        schema_version=2,
        host_instance_id=host_id,
        workspace=str(ws),
        project_id=eff_project,
        worktree_id=eff['worktree_id'],
        effective_config=dict(homes=eff['homes'], modes=modes, conflicts=eff['conflicts']),
        project_config=dict(found=proj_cfg_info['found'], path=proj_cfg_info['path'], error=cfg_error),
        home_mount=home_mount,
        coord_dir=coord_dir_chk,
        source_lags=source_lags,
        env_whitelist=redact_env_snapshot(e),
        capabilities=entries,
    )
