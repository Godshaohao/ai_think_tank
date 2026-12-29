// P7: OpenCode 2.5.0-compatible read-only TUI plugin shim (§10.1).
// Probes host TUI APIs dynamically; never fabricates embedded panel support when host lacks slots.
import {execFileSync} from 'node:child_process';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_TT = join(HERE, '..', '..', '..', 'tools', 'tt');

export function fetchPanelSnapshot({coordHome, projectId, ttPath = DEFAULT_TT, pythonBin = 'python3', timeoutMs = 2500} = {}) {
  if (!coordHome || !projectId) {
    return {status: 'UNAVAILABLE', stale: true, error: 'TT_COORD_HOME and projectId required'};
  }
  try {
    const out = execFileSync(pythonBin, ['-B', ttPath, 'panel', '--project', String(projectId), '--json'], {
      env: {...process.env, TT_COORD_HOME: coordHome},
      encoding: 'utf8',
      timeout: timeoutMs,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return JSON.parse(out);
  } catch (err) {
    return {status: 'UNAVAILABLE', stale: true, error: err?.message ? String(err.message).slice(0, 256) : 'panel_fetch_failed'};
  }
}

export async function setupThinkTankTui(ctx, {coordHome = process.env.TT_COORD_HOME ?? null, projectId = process.env.TT_COORD_PROJECT ?? null, ttPath = DEFAULT_TT} = {}) {
  const disposables = [];
  const hasPanelSlot = typeof ctx?.tui?.registerPanel === 'function';
  const hasCommandSlot = typeof ctx?.tui?.registerCommand === 'function';

  if (hasPanelSlot) {
    const reg = await ctx.tui.registerPanel({
      id: 'thinktank.control-panel',
      title: 'ThinkTank Control (Read-Only)',
      render: () => fetchPanelSnapshot({coordHome, projectId, ttPath}),
    });
    if (reg?.dispose) disposables.push(reg);
  }
  if (hasCommandSlot) {
    const reg = await ctx.tui.registerCommand({
      name: 'tt-panel',
      description: 'Open ThinkTank read-only control panel',
      run: () => fetchPanelSnapshot({coordHome, projectId, ttPath}),
    });
    if (reg?.dispose) disposables.push(reg);
  }

  return {
    embedded: hasPanelSlot,
    commandRegistered: hasCommandSlot,
    fallback: hasPanelSlot ? null : 'tools/tt panel --project <id>',
    readOnly: true,
    dispose: async () => {
      for (const d of disposables.reverse()) {
        await d.dispose?.();
      }
    },
  };
}
