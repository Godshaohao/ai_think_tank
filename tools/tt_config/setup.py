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
import signal
import stat
import subprocess
import time
import uuid

from tt_build.project import require
from tt_build.state import local
from tt_coord.policy import active_decision_policy
from tt_coord.store import connect, doctor as coord_doctor, init_db, register_project
from tt_terminal.wezterm_adapter import VALID_WORKBENCH_LAYOUTS, execute_workbench_layout, plan_workbench_layout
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
        execution_surface='plan_only',
        formal_goal_v2=False,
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


def _find_events_files(runtime_dir: Path):
    if not runtime_dir.is_dir():
        return []
    out = []
    for p in runtime_dir.rglob('events.jsonl'):
        if p.is_file() and not p.is_symlink():
            out.append(p)
    return out


def _poll_runtime_handshake(runtime_dir: Path, initial_offsets: dict[str, int], *, proc, timeout_s: float, expected_launch_id: str | None = None):
    """Wait for REAL ThinkTank Runtime V2 `loaded` + `coordEnabled: true` handshake event (LAUNCH-03).

    Binds handshake strictly to `expected_launch_id` (TT_LAUNCH_ID) so concurrently starting Chiefs
    never misread each other's `loaded` event. NEVER treats bare process existence as READY.
    """
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    loaded_ev = None
    verified_identity = False
    while time.monotonic() < deadline:
        for ev_file in _find_events_files(runtime_dir):
            key = str(ev_file)
            offset = initial_offsets.get(key, 0)
            try:
                size = ev_file.stat().st_size
                if size <= offset:
                    continue
                with ev_file.open('rb') as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                initial_offsets[key] = offset + len(chunk)
                for raw_line in chunk.decode('utf-8', errors='replace').splitlines():
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except ValueError:
                        continue
                    if obj.get('kind') == 'loaded':
                        ev_lid = obj.get('launchId')
                        if expected_launch_id and ev_lid != expected_launch_id:
                            continue
                        loaded_ev = obj
                    if obj.get('kind') == 'identity_resolved' and obj.get('status') == 'VERIFIED':
                        verified_identity = True
            except OSError:
                continue

        if loaded_ev is not None:
            coord_ok = bool(loaded_ev.get('coordEnabled'))
            if not coord_ok:
                return dict(
                    ok=False,
                    code='HANDSHAKE_COORD_DISABLED',
                    loaded=True,
                    coord_enabled=False,
                    launch_id=expected_launch_id,
                    identity_state='UNAVAILABLE',
                    loaded_event=loaded_ev,
                    reason='Runtime loaded without coordEnabled=true; refusing fake READY.',
                )
            return dict(
                ok=True,
                code='HANDSHAKE_OK',
                loaded=True,
                coord_enabled=True,
                launch_id=expected_launch_id,
                identity_state='VERIFIED' if verified_identity else 'WAIT_IDENTITY',
                loaded_event=loaded_ev,
            )

        if proc.poll() is not None:
            return dict(
                ok=False,
                code='HOST_EXITED_BEFORE_HANDSHAKE',
                loaded=False,
                coord_enabled=False,
                exit_code=proc.returncode,
                reason=f'Host process exited with code {proc.returncode} before emitting Runtime V2 loaded event.',
            )
        time.sleep(0.05)

    return dict(
        ok=False,
        code='HANDSHAKE_TIMEOUT',
        loaded=False,
        coord_enabled=False,
        reason=f'Timed out after {timeout_s}s waiting for ThinkTank Runtime V2 loaded+coordEnabled event.',
    )


def launch_session(
    local_root,
    *,
    workspace=None,
    project_id=None,
    chief_mode='execution',
    cli_path=None,
    layout=None,
    apply_layout=False,
    root_pane_id=None,
    worktree_cwds=None,
    handshake_timeout=15.0,
    wait_for_exit=True,
    extra_args=(),
    env=None,
    _override_fstype=None,
    _wezterm_cli=None,
    _layout_runner=None,
):
    """Opt-in unified launcher (`tt start --launch`, v1.6.3 P1 LAUNCH-01..07).

    Strict safety guarantees:
      - Preflights private 0700 non-NFS dirs, healthy SQLite schema (never silently auto-migrates),
        registered project, and executable host binary before spawning anything.
      - Uses safe argv list & env dict (NO shell eval; handles spaces; keeps user EDA env intact).
      - Requires REAL `loaded` + `coordEnabled: true` event handshake before reporting READY.
      - Never fabricates Goal V2 activation or operator policy approval.
      - Terminates ONLY its own spawned child PID on handshake failure/SIGINT (never touches other sessions).
    """
    plan = start_plan(
        local_root,
        workspace=workspace,
        project_id=project_id,
        chief_mode=chief_mode,
        cli_path=cli_path,
        env=env,
        _override_fstype=_override_fstype,
    )
    if plan.get('status') == 'BLOCKED':
        return dict(**plan, launched=False, plan_only=False)

    # Preflight 1: Verify private 0700 non-NFS directories exist (refuse 0755 / missing / NFS!)
    dir_layout = plan['layout']
    for label in ('base', 'coord', 'runtime', 'build'):
        p = Path(dir_layout[label])
        if not p.is_dir() or p.is_symlink():
            return dict(
                status='BLOCKED', code='PREFLIGHT_DIR_MISSING', launched=False, plan_only=False,
                reason=f'Required local directory missing or symlink ({label}={p}); run `tt setup --apply` first.',
                layout=dir_layout,
            )
        st = p.stat()
        if st.st_uid != os.getuid() or (st.st_mode & 0o077):
            return dict(
                status='BLOCKED', code='PREFLIGHT_DIR_UNSAFE_MODE', launched=False, plan_only=False,
                reason=f'Directory {label}={p} has unsafe permissions {oct(st.st_mode & 0o777)} (require 0700 private owned).',
                layout=dir_layout,
            )
        try:
            local(p)
        except ValueError as exc:
            return dict(
                status='BLOCKED', code='PREFLIGHT_NFS_REFUSED', launched=False, plan_only=False,
                reason=str(exc), layout=dir_layout,
            )

    # Preflight 2: Verify coord.sqlite health & schema (never silently auto-migrate!)
    coord_dir = Path(dir_layout['coord'])
    doc = coord_doctor(coord_dir)
    if doc.get('status') == 'MIGRATION_REQUIRED':
        return dict(
            status='MIGRATION_REQUIRED', code='MIGRATION_REQUIRED', launched=False, plan_only=False,
            coord_doctor=doc,
            reason='Coordination DB requires explicit backup-first `tt coord migrate` before launch.',
        )
    if doc.get('status') != 'OK':
        return dict(
            status='BLOCKED', code='PREFLIGHT_COORD_UNHEALTHY', launched=False, plan_only=False,
            coord_doctor=doc,
            reason=f"Coordination DB is not healthy (status={doc.get('status')}); run `tt doctor`.",
        )

    pid = plan.get('project_id')
    if not pid:
        return dict(
            status='BLOCKED', code='PREFLIGHT_PROJECT_UNREGISTERED', launched=False, plan_only=False,
            reason='Project is not registered in coord.sqlite; run `tt setup --apply` or pass --project-id.',
        )

    # Preflight 3: Read active policy (read-only; launcher NEVER activates policies itself!)
    pol_res = active_decision_policy(coord_dir, pid)
    active_pol = pol_res.get('policy') if pol_res.get('status') == 'ACTIVE' else None

    # Optional P2 WezTerm workbench layout plan (never blocks P1 core launch; graceful fallback!)
    tt_bin = str((Path(__file__).resolve().parents[1] / 'tt').resolve())
    layout_plan = None
    if layout is not None:
        require(layout in VALID_WORKBENCH_LAYOUTS, f'invalid --layout {layout!r}')
        layout_plan = plan_workbench_layout(
            layout,
            project_id=pid,
            coord_home=dir_layout['coord'],
            workspace_cwd=plan['workspace'],
            tt_path=tt_bin,
            env_exports=plan['env_exports'],
            opencode_bin=plan['host']['path'] or '/tools/dk/tools/opencode/2.5.0/opencode.bin',
            worktree_cwds=worktree_cwds,
            root_pane_id=root_pane_id if root_pane_id is not None else os.environ.get('WEZTERM_PANE'),
            cli_path=_wezterm_cli,
        )
        if str(layout_plan.get('status', '')).startswith('BLOCKED_'):
            return dict(
                status='BLOCKED', code=layout_plan['status'], launched=False, plan_only=False,
                layout_plan=layout_plan, reason=layout_plan.get('note'),
            )

    host_bin = plan['host'].get('path')
    if not host_bin or not Path(host_bin).is_file() or not os.access(host_bin, os.X_OK):
        return dict(
            status='BLOCKED', code='HOST_BINARY_UNAVAILABLE', launched=False, plan_only=False,
            host=plan['host'], layout_plan=layout_plan,
            reason=f'OpenCode host binary not found or not executable: {host_bin!r}',
        )

    # Prepare child environment: preserve user EDA environment, overlay TT_* / THINKTANK_* + unique TT_LAUNCH_ID!
    launch_id = f'launch-{uuid.uuid4().hex[:12]}'
    child_env = dict(os.environ if env is None else env)
    child_env.update({k: str(v) for k, v in plan['env_exports'].items()})
    child_env.setdefault('THINKTANK_TT_BIN', tt_bin)
    child_env['TT_LAUNCH_ID'] = launch_id
    argv = [str(host_bin), *[str(a) for a in extra_args]]

    runtime_dir = Path(dir_layout['runtime'])
    initial_offsets = {str(p): p.stat().st_size for p in _find_events_files(runtime_dir)}

    proc = subprocess.Popen(
        argv,
        cwd=plan['workspace'],
        env=child_env,
        stdin=None if wait_for_exit else subprocess.DEVNULL,
        stdout=None if wait_for_exit else subprocess.PIPE,
        stderr=subprocess.PIPE if not wait_for_exit else None,
        text=True,
    )

    hs = _poll_runtime_handshake(
        runtime_dir, initial_offsets, proc=proc, timeout_s=handshake_timeout, expected_launch_id=launch_id,
    )
    if not hs['ok']:
        # Clean up ONLY our own child PID — NEVER kill unrelated user sessions!
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            except OSError:
                pass
        return dict(
            status='BLOCKED',
            code=hs['code'],
            launched=False,
            plan_only=False,
            launch_id=launch_id,
            child_pid=proc.pid,
            handshake=hs,
            active_policy=active_pol,
            layout_plan=layout_plan,
            reason=hs.get('reason'),
        )

    layout_exec = None
    if layout_plan is not None and apply_layout:
        layout_exec = execute_workbench_layout(layout_plan, runner=_layout_runner)

    exit_code = None
    if wait_for_exit:
        try:
            exit_code = proc.wait()
        except KeyboardInterrupt:
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGINT)
                    exit_code = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    exit_code = proc.wait(timeout=3)

    return dict(
        status='EXITED' if wait_for_exit else 'LAUNCHED',
        launched=True,
        plan_only=False,
        launch_id=launch_id,
        execution_surface='ordinary_conversation_chief',
        formal_goal_v2=False,
        workspace=plan['workspace'],
        project_id=pid,
        worktree_id=plan['worktree_id'],
        chief_mode=chief_mode,
        child_pid=proc.pid,
        child_exit_code=exit_code,
        handshake=hs,
        active_policy={
            'policy_id': active_pol['policy_id'],
            'policy_revision': active_pol['policy_revision'],
            'autonomy': active_pol['autonomy'],
            'risk_appetite': active_pol['risk_appetite'],
            'arch_priority': active_pol['arch_priority'],
        } if active_pol else None,
        policy_notice=None if active_pol else 'NO_ACTIVE_POLICY: human confirmation required until operator activates a policy.',
        layout_plan=layout_plan,
        layout_execution=layout_exec,
        argv=argv,
    )
