// P7/v1.4: OpenCode 2.5.0-compatible read-only TUI plugin shim (§5 C5).
// Probes host TUI APIs dynamically; never fabricates embedded panel support when host lacks slots.
// Deduplicates registrations across reloads, isolates errors, and cleanly disposes timers/listeners.
import {execFileSync} from 'node:child_process';
import {dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
import {cleanPythonEnv, resolveDefaultTtPath} from './coord-client.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const activeControllers = new WeakMap();

export function fetchPanelSnapshot({
  coordHome, projectId, view = 'all', limit = 10, cursor = 0,
  ttPath = resolveDefaultTtPath(HERE), pythonBin = process.env.PYTHON3 ?? 'python3', timeoutMs = 2500,
} = {}) {
  if (!coordHome || !projectId) {
    return {
      status: 'UNAVAILABLE',
      stale: true,
      read_only: true,
      error: 'TT_COORD_HOME and projectId required',
      render: {mode: 'chat_snapshot', live: false, reason: 'missing_coord_binding'},
    };
  }
  try {
    const args = ['-B', ttPath, 'panel', '--project', String(projectId), '--view', String(view),
      '--limit', String(limit), '--cursor', String(cursor), '--json'];
    const out = execFileSync(pythonBin, args, {
      env: cleanPythonEnv({TT_COORD_HOME: coordHome}),
      encoding: 'utf8',
      timeout: timeoutMs,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return JSON.parse(out);
  } catch (err) {
    return {
      status: 'UNAVAILABLE',
      stale: true,
      read_only: true,
      error: err?.message ? String(err.message).slice(0, 256) : 'panel_fetch_failed',
      render: {mode: 'chat_snapshot', live: false, reason: 'panel_fetch_failed'},
    };
  }
}

export async function setupThinkTankTui(ctx, {
  coordHome = process.env.TT_COORD_HOME ?? null,
  projectId = process.env.TT_COORD_PROJECT ?? null,
  ttPath = resolveDefaultTtPath(HERE),
} = {}) {
  // Dispose any prior registration on the same host ctx so plugin reload never leaks listeners.
  const prev = ctx && typeof ctx === 'object' ? activeControllers.get(ctx) : null;
  if (prev) {
    try { await prev.dispose(); } catch { /* ignore */ }
    activeControllers.delete(ctx);
  }

  const disposables = [];
  const hasPanelSlot = typeof ctx?.tui?.registerPanel === 'function';
  const hasCommandSlot = typeof ctx?.tui?.registerCommand === 'function';
  let panelRegistered = false;
  let commandRegistered = false;
  let fallbackReason = null;

  if (hasPanelSlot) {
    try {
      const reg = await ctx.tui.registerPanel({
        id: 'thinktank.control-panel',
        title: 'ThinkTank Control (Read-Only)',
        render: opts => {
          const snap = fetchPanelSnapshot({coordHome, projectId, ttPath, ...(opts || {})});
          return {...snap, embedded_tui: true, render: {mode: 'EMBEDDED_TUI', live: true, llm_calls: 0}};
        },
      });
      panelRegistered = true;
      if (reg?.dispose) disposables.push(reg);
    } catch (err) {
      fallbackReason = `registerPanel_error:${err?.message ? String(err.message).slice(0, 120) : 'failed'}`;
    }
  } else {
    fallbackReason = 'host_lacks_tui_registerPanel_slot';
  }

  if (hasCommandSlot) {
    try {
      const reg = await ctx.tui.registerCommand({
        name: 'tt-panel',
        description: 'Open ThinkTank read-only control panel',
        run: opts => fetchPanelSnapshot({coordHome, projectId, ttPath, ...(opts || {})}),
      });
      commandRegistered = true;
      if (reg?.dispose) disposables.push(reg);
    } catch { /* non-fatal; CLI & markdown slash command remain available */ }
  }

  const controller = {
    embedded: panelRegistered,
    commandRegistered,
    refreshMode: panelRegistered ? 'EMBEDDED_TUI' : 'CLI_WATCH',
    fallbackReason: panelRegistered ? null : fallbackReason,
    fallback: panelRegistered ? null : 'tools/tt panel --project <id>',
    watchFallback: panelRegistered ? null : 'python3 -B tools/tt panel --project <id> --watch',
    readOnly: true,
    dispose: async () => {
      for (const d of disposables.splice(0).reverse()) {
        try { await d.dispose?.(); } catch { /* ignore */ }
      }
      if (ctx && typeof ctx === 'object' && activeControllers.get(ctx) === controller) {
        activeControllers.delete(ctx);
      }
    },
  };
  if (ctx && typeof ctx === 'object') activeControllers.set(ctx, controller);
  return controller;
}
