"""Batch F: Optional, read-only WezTerm / Superhao terminal adapter (§8 F1–F2).

Strict boundaries:
  - Completely optional; absence of `wezterm` never blocks core OpenCode / CLI operation.
  - Separates UI identity (workspace, pane_id, cwd, PID) from trusted runtime identity
    (project_id, worktree_id, session_id, agent_instance_id).
  - Pane disappearance NEVER marks a task ended or triggers re-dispatch.
  - NEVER infers agent role or authorization from pane titles or OSC7/OSC1337 metadata.
  - NEVER pastes message text into a busy OpenCode pane; uses safe argv lists only.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from urllib.parse import unquote, urlparse

from tt_build.project import require
from tt_coord.store import stable_id


def probe_wezterm_cli(cli_path=None):
    """Probe local WezTerm binary without modifying any terminal or workspace state."""
    resolved = cli_path or shutil.which('wezterm')
    if not resolved:
        return dict(found=False, status='NOT_INSTALLED', path=None, version=None, cli_list_supported=False)
    try:
        ver = subprocess.check_output([resolved, '--version'], stderr=subprocess.STDOUT, text=True, timeout=5).strip()
        hlp = subprocess.check_output([resolved, 'cli', 'list', '--help'], stderr=subprocess.STDOUT, text=True, timeout=5)
        supports_json = '--format' in hlp
        return dict(
            found=True,
            status='READY' if supports_json else 'OLDER_VERSION_NO_JSON',
            path=resolved,
            version=ver.splitlines()[0][:120] if ver else None,
            cli_list_supported=supports_json,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return dict(
            found=True, status='UNAVAILABLE', path=resolved, version=None,
            cli_list_supported=False, error=exc.__class__.__name__,
        )


def _normalize_cwd_uri(raw_cwd):
    if not isinstance(raw_cwd, str) or not raw_cwd.strip():
        return None
    s = raw_cwd.strip()
    if s.startswith('file://'):
        parsed = urlparse(s)
        return unquote(parsed.path) or None
    return s


def map_panes_to_project(panes_json, panel_snapshot):
    """Map WezTerm `cli list --format json` panes onto registered worktrees/agents (read-only).

    Never infers role from pane title; unknown panes stay UNBOUND/UNKNOWN.
    """
    panes = json.loads(panes_json) if isinstance(panes_json, str) else list(panes_json or [])
    ov = (panel_snapshot.get('views') or {}).get('overview_agents') or {}
    worktrees = ov.get('worktrees') or []
    wt_by_root = {str(Path(w['canonical_root'])): w['worktree_id'] for w in worktrees if w.get('canonical_root')}
    agents = ov.get('agents') or []

    mapped = []
    for pane in panes:
        if not isinstance(pane, dict):
            continue
        cwd = _normalize_cwd_uri(pane.get('cwd'))
        matched_wt = None
        if cwd:
            for root, wid in wt_by_root.items():
                if cwd == root or cwd.startswith(root.rstrip('/') + '/'):
                    matched_wt = wid
                    break
        wt_agents = [
            {
                'agent_instance_id': a['agent_instance_id'],
                'role': a['role'],
                'mode': a.get('mode', 'execution'),
                'display_status': a.get('display_status', a.get('status')),
            }
            for a in agents if matched_wt and a.get('worktree_id') == matched_wt
        ]
        mapped.append(dict(
            pane_id=pane.get('pane_id'),
            workspace=pane.get('workspace'),
            cwd=cwd,
            matched_worktree_id=matched_wt,
            ui_identity_only=True,
            observed_agents_in_worktree=wt_agents,
            status='ATTACHED_WORKTREE' if matched_wt else 'UNBOUND_PANE',
        ))

    return dict(
        status='OK',
        project_id=panel_snapshot.get('project_id'),
        health=panel_snapshot.get('status', 'UNKNOWN'),
        mapped_panes=mapped,
        note='UI pane mapping only; closing or losing a pane never terminates or re-dispatches AI tasks.',
    )


def plan_monitor_pane_spawn(project_id, *, coord_home, workspace_cwd, tt_path,
                            cli_path='wezterm', interval=2.0):
    """Build a safe argv list for launching a read-only `tt panel --watch` pane in WezTerm (no shell splicing)."""
    pid = stable_id(project_id, 'project_id')
    ch = Path(coord_home)
    ws = Path(workspace_cwd)
    tt = Path(tt_path)
    require(ch.is_absolute() and '..' not in ch.parts, 'coord_home must be canonical absolute')
    require(ws.is_absolute() and '..' not in ws.parts, 'workspace_cwd must be canonical absolute')
    require(tt.is_absolute() and '..' not in tt.parts, 'tt_path must be canonical absolute')
    argv = [
        str(cli_path), 'cli', 'spawn',
        '--cwd', str(ws),
        '--',
        'env', f'TT_COORD_HOME={ch}',
        'python3', '-B', str(tt), 'panel',
        '--project', pid,
        '--watch',
        '--interval', str(max(1.0, min(10.0, float(interval)))),
    ]
    return dict(
        status='PLAN_READY',
        read_only=True,
        argv=argv,
        note='Safe argv only (no shell interpolation, never pastes into busy OpenCode pane).',
    )


VALID_WORKBENCH_LAYOUTS = ('single', 'dual', 'team')


def plan_workbench_layout(
    layout,
    *,
    project_id,
    coord_home,
    workspace_cwd,
    tt_path,
    env_exports=None,
    opencode_bin='/tools/dk/tools/opencode/2.5.0/opencode.bin',
    worktree_cwds=None,
    root_pane_id=None,
    cli_path=None,
    interval=2.0,
):
    """Build explicit-pane-id WezTerm split-pane argv plans for single/dual/team layouts (v1.6.3 P2).

    Strict boundaries:
      - Zero edits to WezTerm Rust core; uses documented `wezterm cli split-pane --pane-id <id> --cwd <dir>` safe argv.
      - Never uses `send-text` to inject untrusted messages or simulate keystrokes.
      - Explicitly passes env/cwd per pane (never assumes WezTerm GUI inherits temporary setenv).
      - Gracefully falls back to terminal start plan if `wezterm` CLI is not installed.
    """
    require(layout in VALID_WORKBENCH_LAYOUTS, f'invalid layout: {layout} (expected {VALID_WORKBENCH_LAYOUTS})')
    pid = stable_id(project_id, 'project_id')
    ch = Path(coord_home)
    ws = Path(workspace_cwd)
    tt = Path(tt_path)
    require(ch.is_absolute() and '..' not in ch.parts, 'coord_home must be canonical absolute')
    require(ws.is_absolute() and '..' not in ws.parts, 'workspace_cwd must be canonical absolute')
    require(tt.is_absolute() and '..' not in tt.parts, 'tt_path must be canonical absolute')

    probe = probe_wezterm_cli(cli_path)
    eff_cli = probe.get('path') or cli_path or 'wezterm'
    env_pairs = [f'{k}={v}' for k, v in sorted((env_exports or {}).items())]
    pane_target = ['--pane-id', str(root_pane_id)] if root_pane_id is not None else []
    mon_cmd = [
        'env', '-u', 'PYTHONHOME', f'TT_COORD_HOME={ch}',
        'python3', '-B', str(tt), 'panel',
        '--project', pid, '--watch', '--interval', str(max(1.0, min(10.0, float(interval)))),
    ]
    chief_cmd = ['env', *env_pairs, str(opencode_bin)] if env_pairs else [str(opencode_bin)]

    steps = []
    if layout == 'single':
        # Default single-Chief workbench: Top-Left Chief, Right 38% zero-LLM Monitor, Bottom-Left 25% business shell
        steps.append({
            'role': 'chief_primary',
            'cwd': str(ws),
            'argv': chief_cmd,
            'mode': 'primary_pane',
        })
        steps.append({
            'role': 'monitor_panel',
            'read_only': True,
            'zero_llm': True,
            'cwd': str(ws),
            'argv': [eff_cli, 'cli', 'split-pane', *pane_target, '--right', '--percent', '38', '--cwd', str(ws), '--', *mon_cmd],
        })
        steps.append({
            'role': 'business_shell',
            'cwd': str(ws),
            'argv': [eff_cli, 'cli', 'split-pane', *pane_target, '--bottom', '--percent', '25', '--cwd', str(ws)],
        })
    else:
        wanted = 2 if layout == 'dual' else 4
        cwds = [str(Path(c).resolve()) for c in (worktree_cwds or [ws])]
        if len(cwds) < wanted:
            # Never silently share one physical worktree across multiple Chiefs without warning!
            return dict(
                status='BLOCKED_ISOLATED_WORKTREES_REQUIRED',
                layout=layout,
                required_worktrees=wanted,
                provided_worktrees=len(cwds),
                wezterm_probe=probe,
                ui_workbench_only=True,
                note=f'Layout {layout!r} requires {wanted} distinct linked git worktrees (one per Chief); refusing to share one physical worktree.',
            )
        if len(set(cwds[:wanted])) < wanted:
            return dict(
                status='BLOCKED_DUPLICATE_WORKTREE_PATHS',
                layout=layout,
                wezterm_probe=probe,
                ui_workbench_only=True,
                note='Every Chief in dual/team layout must use a distinct physical linked worktree path.',
            )
        for idx, wt_cwd in enumerate(cwds[:wanted], start=1):
            steps.append({
                'role': f'chief_{idx}',
                'cwd': wt_cwd,
                'argv': chief_cmd if idx == 1 else [eff_cli, 'cli', 'split-pane', *pane_target, '--cwd', wt_cwd, '--', *chief_cmd],
            })
        steps.append({
            'role': 'monitor_panel',
            'read_only': True,
            'zero_llm': True,
            'cwd': str(ws),
            'argv': [eff_cli, 'cli', 'split-pane', *pane_target, '--right', '--percent', '38', '--cwd', str(ws), '--', *mon_cmd],
        })

    if not probe['found'] or probe['status'] == 'UNAVAILABLE':
        return dict(
            status='FALLBACK_TERMINAL_PLAN',
            layout=layout,
            project_id=pid,
            wezterm_probe=probe,
            ui_workbench_only=True,
            zero_llm_monitor=True,
            no_send_text_injection=True,
            fallback_commands=[chief_cmd, mon_cmd],
            steps=steps,
            note='WezTerm CLI unavailable; falling back cleanly to plain terminal launch commands without extra probing.',
        )

    return dict(
        status='LAYOUT_PLAN_READY',
        layout=layout,
        project_id=pid,
        wezterm_probe=probe,
        ui_workbench_only=True,
        zero_llm_monitor=True,
        no_send_text_injection=True,
        steps=steps,
        note='Explicit pane-id safe argv layout plan; UI workbench only (does not alter task scheduling or authority).',
    )


def execute_workbench_layout(layout_plan, *, runner=None, timeout_s=10.0):
    """Thin WezTerm Layout Executor (v1.6.3 P1/P2): runs split-pane argv steps and records created pane IDs.

    Strict boundaries:
      - Zero modifications to WezTerm Rust core; uses safe argv lists only (NEVER `send-text`).
      - Gracefully returns fallback plan when `wezterm` CLI is unavailable.
      - Never claims success if any split-pane invocation returns non-zero.
    """
    if not isinstance(layout_plan, dict):
        return dict(status='INVALID_PLAN', executed=False, created_panes=[])
    st = layout_plan.get('status')
    if st == 'FALLBACK_TERMINAL_PLAN':
        return dict(
            status='FALLBACK_TERMINAL_PLAN',
            executed=False,
            layout=layout_plan.get('layout'),
            created_panes=[],
            fallback_commands=layout_plan.get('fallback_commands', []),
            zero_llm_monitor=True,
            no_send_text_injection=True,
            note=layout_plan.get('note'),
        )
    if st != 'LAYOUT_PLAN_READY':
        return dict(
            status=st or 'BLOCKED',
            executed=False,
            layout=layout_plan.get('layout'),
            created_panes=[],
            note=layout_plan.get('note'),
        )

    exec_fn = runner or subprocess.run
    created_panes = []
    errors = []
    for step in layout_plan.get('steps', []):
        argv = step.get('argv') or []
        if step.get('mode') == 'primary_pane' or (len(argv) >= 2 and argv[1] != 'cli'):
            # Primary Chief pane is launched directly by `launch_session` subprocess.Popen
            continue
        if any(str(tok) == 'send-text' for tok in argv):
            errors.append({'role': step.get('role'), 'error': 'SEND_TEXT_FORBIDDEN'})
            continue
        try:
            proc = exec_fn(argv, capture_output=True, text=True, timeout=float(timeout_s), check=False)
            raw_out = (proc.stdout or '').strip()
            pane_id = raw_out.splitlines()[0].strip() if raw_out else None
            if proc.returncode != 0:
                errors.append({
                    'role': step.get('role'),
                    'returncode': proc.returncode,
                    'stderr': (proc.stderr or '').strip()[:200],
                })
            else:
                created_panes.append({
                    'role': step.get('role'),
                    'pane_id': pane_id,
                    'cwd': step.get('cwd'),
                    'read_only': bool(step.get('read_only', False)),
                    'zero_llm': bool(step.get('zero_llm', False)),
                })
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append({'role': step.get('role'), 'error': str(exc)[:200]})

    return dict(
        status='EXECUTED' if not errors else 'PARTIAL_OR_FAILED',
        executed=not errors,
        layout=layout_plan.get('layout'),
        project_id=layout_plan.get('project_id'),
        created_panes=created_panes,
        errors=errors,
        ui_workbench_only=True,
        zero_llm_monitor=True,
        no_send_text_injection=True,
    )
