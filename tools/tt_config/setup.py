"""Two-phase bootstrap (`tt setup`, `tt configure`, `tt start`) per v1.0 §3.2 & §4.1.

Guarantees:
  - `--plan` (default dry-run) performs ZERO filesystem mutations.
  - `--apply` requires a verified local (non-NFS) root, creates `0700` private dirs,
    never overwrites/clobbers existing foreign-owned dirs or older DB schemas,
    and is idempotent on repeat execution.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat

from tt_build.project import require
from tt_coord.store import connect, init_db, register_project
from .config import (
    VALID_CHIEF_MODES,
    check_local_parent_dir,
    check_private_local_dir,
    detect_opencode_host,
    resolve_effective_config,
    utc_now,
)


def _plan_layout(local_root, *, uid=None):
    root = Path(local_root)
    u = os.getuid() if uid is None else int(uid)
    base = root / f'thinktank-{u}'
    return {
        'base': str(base),
        'coord': str(base / 'coord'),
        'runtime': str(base / 'runtime'),
        'build': str(base / 'build'),
        'archive': str(base / 'archive'),
        'backups': str(base / 'backups'),
    }


def _safe_mkdir_private(path: Path, *, _override_fstype=None):
    """Create a 0700 private directory and verify via lstat without chmodding any parent."""
    if not path.exists():
        path.mkdir(mode=0o700, parents=False, exist_ok=False)
    st = os.lstat(path)
    require(stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode), f'unsafe non-dir or symlink: {path}')
    require(st.st_uid == os.getuid() and not (st.st_mode & 0o077), f'private dir ownership/mode invalid: {path}')
    chk = check_private_local_dir(path, _override_fstype=_override_fstype)
    require(chk['ok'], f"unsafe private dir {path}: {chk['issues']}")


def _lookup_registered_project_id(coord_dir: Path, workspace_root: Path):
    """Read-only lookup of an already registered project_id matching workspace git common-dir or root."""
    db = coord_dir / 'coord.sqlite'
    if not db.is_file():
        return None
    try:
        con = connect(coord_dir, readonly=True)
        try:
            ws_str = str(workspace_root.resolve())
            row = con.execute(
                'SELECT project_id FROM worktrees WHERE canonical_root=? LIMIT 1', (ws_str,)
            ).fetchone()
            if row:
                return row['project_id']
            row = con.execute(
                'SELECT project_id FROM projects WHERE canonical_root=? LIMIT 1', (ws_str,)
            ).fetchone()
            return row['project_id'] if row else None
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None


def setup_bootstrap(local_root, *, workspace=None, project_id=None, alias=None,
                    apply=False, cli_path=None, _override_fstype=None):
    """Plan or apply private local directory layout + coord SQLite init + optional project registration.

    Accepts either a self-owned private parent dir OR a verified sticky public local parent (e.g. /var/tmp, 1777).
    Never chmods or modifies the parent directory; always creates a private 0700 `thinktank-<uid>` state root.
    """
    parent_chk = check_local_parent_dir(local_root, _override_fstype=_override_fstype)
    host = detect_opencode_host(cli_path)
    layout = _plan_layout(local_root)
    actions = []
    if not parent_chk['ok'] or not parent_chk['exists']:
        issues = list(parent_chk['issues'])
        if not parent_chk['exists']:
            issues.append('LOCAL_ROOT_DOES_NOT_EXIST')
        parent_chk = {**parent_chk, 'ok': False, 'issues': issues}
        return dict(
            status='BLOCKED',
            applied=False,
            reason='local_root failed safety/filesystem check',
            local_root_check=parent_chk,
            host=host,
            layout=layout,
            actions=[],
        )

    eff_cfg = resolve_effective_config(
        workspace=workspace,
        cli_overrides={'project_id': project_id} if project_id else None,
        env={},
    ) if workspace else None
    resolved_pid = project_id or (eff_cfg['project_id'] if eff_cfg else None)

    for key, p_str in layout.items():
        p = Path(p_str)
        if not p.exists():
            actions.append({'op': 'mkdir_0700', 'key': key, 'path': p_str})
        else:
            sub_chk = check_private_local_dir(p, _override_fstype=_override_fstype)
            if not sub_chk['ok']:
                return dict(
                    status='BLOCKED',
                    applied=False,
                    reason=f'existing {key} directory failed safety check',
                    local_root_check=sub_chk,
                    host=host,
                    layout=layout,
                    actions=[],
                )
            actions.append({'op': 'verify_existing_dir', 'key': key, 'path': p_str})

    coord_db = Path(layout['coord']) / 'coord.sqlite'
    actions.append({
        'op': 'verify_or_init_coord_db' if coord_db.exists() else 'init_coord_db',
        'path': str(coord_db),
    })
    if workspace:
        actions.append({
            'op': 'register_project',
            'workspace': str(Path(workspace).resolve()),
            'project_id': resolved_pid,
            'alias': alias,
        })

    env_exports = {
        'TT_COORD_HOME': layout['coord'],
        'TT_STATE_HOME': layout['runtime'],
        'TT_BUILD_HOME': layout['build'],
    }
    if resolved_pid:
        env_exports['TT_COORD_PROJECT'] = resolved_pid

    if not apply:
        return dict(
            status='PLAN_READY',
            applied=False,
            local_root_check=parent_chk,
            host=host,
            layout=layout,
            actions=actions,
            env_exports=env_exports,
            note='Dry-run plan only; zero files written. Re-run with --apply to execute.',
        )

    os.umask(0o077)
    for key in ('base', 'coord', 'runtime', 'build', 'archive', 'backups'):
        _safe_mkdir_private(Path(layout[key]), _override_fstype=_override_fstype)

    init_res = init_db(Path(layout['coord']))
    if init_res.get('status') == 'MIGRATION_REQUIRED':
        return dict(
            status='MIGRATION_REQUIRED',
            applied=False,
            coord_init=init_res,
            layout=layout,
            note='Existing older schema detected; run `tt coord migrate` explicitly after backup.',
        )

    reg_res = None
    if workspace:
        reg_res = register_project(
            Path(layout['coord']), str(Path(workspace).resolve()),
            project_id=resolved_pid, alias=alias,
        )
        resolved_pid = reg_res['project']['project_id']
        env_exports['TT_COORD_PROJECT'] = resolved_pid

    manifest_path = Path(layout['base']) / 'bootstrap.json'
    manifest = dict(
        schema_version=2,
        updated_at=utc_now(),
        local_parent_kind=parent_chk['kind'],
        layout=layout,
        host=host,
        coord_status=init_res.get('status'),
        project_id=resolved_pid,
    )
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.chmod(manifest_path, 0o600)

    return dict(
        status='APPLIED',
        applied=True,
        local_root_check=parent_chk,
        layout=layout,
        coord_init=init_res,
        project_registration=reg_res,
        manifest=str(manifest_path),
        env_exports=env_exports,
        note='Local layout initialized (READY). Does NOT claim OpenCode host LOADED/ACTIVE until host starts.',
    )


def start_plan(local_root, *, workspace=None, project_id=None, chief_mode='execution',
               cli_path=None, env=None, _override_fstype=None):
    """Generate reproducible bash & csh/tcsh launch plans without claiming the host process started."""
    require(chief_mode in VALID_CHIEF_MODES, f'invalid chief_mode: {chief_mode}')
    parent_chk = check_local_parent_dir(local_root, _override_fstype=_override_fstype)
    layout = _plan_layout(local_root)
    host = detect_opencode_host(cli_path)
    if not parent_chk['ok'] or not parent_chk['exists']:
        return dict(status='BLOCKED', reason='invalid local_root', local_root_check=parent_chk, host=host)

    ws_path = Path(workspace).resolve() if workspace else Path.cwd().resolve()
    eff = resolve_effective_config(
        workspace=str(ws_path),
        cli_overrides={'project_id': project_id, 'chief_mode': chief_mode},
        env=env,
    )
    if not eff['ok']:
        return dict(status='BLOCKED', reason='config_conflict', conflicts=eff['conflicts'], host=host)

    resolved_pid = eff['project_id']
    if not resolved_pid:
        resolved_pid = _lookup_registered_project_id(Path(layout['coord']), ws_path)
    if not resolved_pid:
        mf_path = Path(layout['base']) / 'bootstrap.json'
        if mf_path.is_file() and not mf_path.is_symlink():
            try:
                resolved_pid = json.loads(mf_path.read_text(encoding='utf-8')).get('project_id')
            except (OSError, ValueError):
                pass

    bin_path = host['path'] or '/tools/dk/tools/opencode/2.5.0/opencode.bin'
    env_map = {
        'TT_COORD_HOME': layout['coord'],
        'TT_STATE_HOME': layout['runtime'],
        'TT_BUILD_HOME': layout['build'],
        'THINKTANK_RUNTIME_MODE': 'enforce' if eff['modes']['runtime'] == 'disabled' else eff['modes']['runtime'],
        'THINKTANK_OWNERSHIP_MODE': eff['modes']['ownership'],
        'THINKTANK_DISPATCH_GUARD_MODE': eff['modes']['dispatch_guard'],
        'THINKTANK_RECOVERY_MODE': eff['modes']['recovery'],
        'THINKTANK_REVIEW_MODE': eff['modes']['review'],
        'THINKTANK_CODE_MODE': eff['modes']['code_mode'],
        'THINKTANK_CHIEF_MODE': chief_mode,
    }
    if resolved_pid:
        env_map['TT_COORD_PROJECT'] = resolved_pid
    if eff['worktree_id']:
        env_map['TT_WORKTREE_ID'] = eff['worktree_id']

    quoted_pairs = [f'{k}={shlex.quote(str(v))}' for k, v in env_map.items()]
    cmd = f"env {' '.join(quoted_pairs)} {shlex.quote(bin_path)}"
    bash_lines = [f"export {k}={shlex.quote(str(v))}" for k, v in env_map.items()] + [shlex.quote(bin_path)]
    csh_lines = [f"setenv {k} {shlex.quote(str(v))}" for k, v in env_map.items()] + [shlex.quote(bin_path)]

    return dict(
        status='READY' if host['is_target_250_cli'] else 'HOST_MISMATCH_PLAN_ONLY',
        plan_only=True,
        workspace=str(ws_path),
        project_id=resolved_pid,
        worktree_id=eff['worktree_id'],
        chief_mode=chief_mode,
        host=host,
        layout=layout,
        env_exports=env_map,
        launch_command_posix_and_csh=cmd,
        bash_commands=bash_lines,
        csh_commands=csh_lines,
        missing_project_warning=None if resolved_pid else 'TT_COORD_PROJECT not resolved; register project or pass --project-id to activate coord bridge',
        note='Launch plan ONLY (no host process started). Run inside a clean shell so OpenCode inherits TT_COORD_HOME/TT_COORD_PROJECT/TT_STATE_HOME.',
    )
