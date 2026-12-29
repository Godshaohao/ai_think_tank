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

from tt_build.project import require
from tt_coord.store import init_db, register_project
from .config import check_private_local_dir, detect_opencode_host, utc_now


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


def setup_bootstrap(local_root, *, workspace=None, project_id=None, alias=None,
                    apply=False, cli_path=None, _override_fstype=None):
    """Plan or apply private local directory layout + coord SQLite init + optional project registration."""
    chk = check_private_local_dir(local_root, _override_fstype=_override_fstype)
    host = detect_opencode_host(cli_path)
    layout = _plan_layout(local_root)
    actions = []
    if not chk['ok']:
        return dict(
            status='BLOCKED',
            applied=False,
            reason='local_root failed safety/filesystem check',
            local_root_check=chk,
            host=host,
            layout=layout,
            actions=[],
        )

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
            'project_id': project_id,
            'alias': alias,
        })

    if not apply:
        return dict(
            status='PLAN_READY',
            applied=False,
            local_root_check=chk,
            host=host,
            layout=layout,
            actions=actions,
            env_exports={
                'TT_COORD_HOME': layout['coord'],
                'TT_STATE_HOME': layout['runtime'],
                'TT_BUILD_HOME': layout['build'],
            },
            note='Dry-run plan only; zero files written. Re-run with --apply to execute.',
        )

    os.umask(0o077)
    for key in ('base', 'coord', 'runtime', 'build', 'archive', 'backups'):
        p = Path(layout[key])
        if not p.exists():
            p.mkdir(mode=0o700, parents=False, exist_ok=False)
        else:
            st_chk = check_private_local_dir(p, _override_fstype=_override_fstype)
            require(st_chk['ok'], f"unsafe existing dir {p}: {st_chk['issues']}")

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
            project_id=project_id, alias=alias,
        )

    manifest_path = Path(layout['base']) / 'bootstrap.json'
    manifest = dict(
        schema_version=1,
        updated_at=utc_now(),
        layout=layout,
        host=host,
        coord_status=init_res.get('status'),
        project_id=reg_res['project']['project_id'] if reg_res else project_id,
    )
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.chmod(manifest_path, 0o600)

    return dict(
        status='APPLIED',
        applied=True,
        layout=layout,
        coord_init=init_res,
        project_registration=reg_res,
        manifest=str(manifest_path),
        env_exports={
            'TT_COORD_HOME': layout['coord'],
            'TT_STATE_HOME': layout['runtime'],
            'TT_BUILD_HOME': layout['build'],
        },
        note='Local layout initialized (READY). Does NOT claim OpenCode host LOADED/ACTIVE until host starts.',
    )


def start_plan(local_root, *, workspace=None, cli_path=None, _override_fstype=None):
    """Generate a reproducible bash & csh/tcsh launch command without mutating running host services."""
    chk = check_private_local_dir(local_root, _override_fstype=_override_fstype)
    layout = _plan_layout(local_root)
    host = detect_opencode_host(cli_path)
    if not chk['ok']:
        return dict(status='BLOCKED', reason='invalid local_root', local_root_check=chk, host=host)
    bin_path = host['path'] or '/tools/dk/tools/opencode/2.5.0/opencode.bin'
    ws = str(Path(workspace).resolve()) if workspace else str(Path.cwd().resolve())
    env_pairs = [
        f"TT_COORD_HOME={layout['coord']}",
        f"TT_STATE_HOME={layout['runtime']}",
        f"TT_BUILD_HOME={layout['build']}",
        'THINKTANK_RUNTIME_MODE=enforce',
    ]
    cmd = f"env {' '.join(env_pairs)} {bin_path}"
    return dict(
        status='READY' if host['is_target_250_cli'] else 'HOST_MISMATCH_PLAN_ONLY',
        workspace=ws,
        host=host,
        layout=layout,
        launch_command_posix_and_csh=cmd,
        note='Launch inside a clean shell so the OpenCode process inherits TT_COORD_HOME/TT_STATE_HOME; never mutate env of an already-running background service.',
    )
