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
