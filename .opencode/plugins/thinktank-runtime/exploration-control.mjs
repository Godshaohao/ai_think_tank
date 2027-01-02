// v1.6.2: Lightweight Exploration Control (soft reminder only — NEVER blocks legitimate code/EDA/Cargo work).
// Detects:
//   - Repeated identical read-only probes without intervening productive work
//   - Unrequested self-exploration of Harness install dir / plugin source / coord.sqlite in external business repos
// Emits telemetry and returns a non-blocking soft reminder once consecutive wasted probes reach softThreshold.
import {resolve} from 'node:path';

const READONLY_TOOLS = new Set(['read', 'grep', 'glob', 'ls', 'search', 'view', 'list']);
const SHELL_TOOLS = new Set(['bash', 'shell']);
const PRODUCTIVE_TOOLS = new Set(['write', 'edit', 'apply_patch', 'subagent', 'task']);

const HARNESS_SELF_RE = /(?:thinktank-runtime|\.opencode\/plugins\/thinktank|coord\.sqlite|TT_COORD_HOME|TT_STATE_HOME|identity-resolver\.mjs|coord-client\.mjs|runtime\.mjs|find\s+.*tools\/tt|which\s+tt\b)/i;
const BUILD_OR_TEST_RE = /\b(?:cargo\s+(?:check|test|build|clippy|fmt)|pytest|unittest|npm\s+(?:test|run)|make\b|python3?\s+.*test|git\s+diff\b|innovus|dc_shell|pt_shell|icc2_shell|calibre|vcs|xrun|tt\s+coord\s+decision-ref\s+(?:activate-policy|submit))\b/i;

function normalizeSignature(tool, input) {
  const t = String(tool || '').toLowerCase();
  if (!input || typeof input !== 'object') return `${t}:`;
  if (SHELL_TOOLS.has(t)) {
    const cmd = String(input.command ?? input.cmd ?? '').trim().replace(/\s+/g, ' ');
    return `shell:${cmd.slice(0, 240)}`;
  }
  const p = String(input.filePath ?? input.file_path ?? input.path ?? input.pattern ?? input.query ?? '').trim();
  const extra = input.startLine != null || input.offset != null ? `:${input.startLine ?? input.offset}-${input.endLine ?? input.limit ?? ''}` : '';
  return `${t}:${p}${extra}`;
}

function extractText(input) {
  if (!input || typeof input !== 'object') return '';
  return [
    input.command, input.cmd, input.filePath, input.file_path, input.path, input.pattern, input.query,
  ].filter(v => typeof v === 'string' && v.trim()).join(' ');
}

export function createExplorationController({
  workspaceRoot = null,
  harnessDir = null,
  isHarnessWorkspace = false,
  softThreshold = 3,
  maxHistory = 64,
} = {}) {
  const sessions = new Map();
  const threshold = Math.max(2, Number(softThreshold) || 3);
  const resolvedHarness = harnessDir ? resolve(harnessDir) : null;

  function stateFor(sid) {
    if (!sessions.has(sid)) {
      sessions.set(sid, {
        seenReadSigs: new Set(),
        consecutiveWasted: 0,
        totalToolCalls: 0,
        shellCalls: 0,
        redundantProbes: 0,
        harnessSelfProbes: 0,
        productiveCalls: 0,
        softReminders: 0,
        pendingAdvisory: null,
        lastReason: null,
      });
    }
    return sessions.get(sid);
  }

  function isHarnessSelfProbe(tool, input) {
    if (isHarnessWorkspace) return false;
    const text = extractText(input);
    if (!text) return false;
    if (HARNESS_SELF_RE.test(text)) {
      // Allow explicit activation or legitimate tt coord invocation using known tt_bin
      if (/\bcoord\s+(?:decision-ref\s+(?:activate-policy|submit|list)|proposal\s+(?:list|show)|policy\s+status|mail\s+(?:inbox|ack|respond|claim-handler)|objection\s+(?:raise|respond|list)|context-pack)\b/.test(text)) {
        return false;
      }
      return true;
    }
    if (resolvedHarness && text.includes(resolvedHarness) && (READONLY_TOOLS.has(tool) || SHELL_TOOLS.has(tool))) {
      if (/\btools\/tt\s+coord\b/.test(text)) return false;
      return true;
    }
    return false;
  }

  return {
    record(sid, tool, input) {
      if (!sid || !tool) return {classification: 'ignored', advisory: null};
      const st = stateFor(sid);
      const t = String(tool).toLowerCase();
      st.totalToolCalls += 1;
      if (SHELL_TOOLS.has(t)) st.shellCalls += 1;

      // Productive actions reset consecutive wasted exploration & clear read cache (state may have changed)
      if (PRODUCTIVE_TOOLS.has(t)) {
        st.productiveCalls += 1;
        st.consecutiveWasted = 0;
        st.pendingAdvisory = null;
        st.seenReadSigs.clear();
        return {classification: 'productive', advisory: null, stats: this.stats(sid)};
      }

      if (SHELL_TOOLS.has(t)) {
        const cmd = String(input?.command ?? input?.cmd ?? '');
        if (BUILD_OR_TEST_RE.test(cmd)) {
          st.productiveCalls += 1;
          st.consecutiveWasted = 0;
          st.pendingAdvisory = null;
          return {classification: 'build_or_test', advisory: null, stats: this.stats(sid)};
        }
      }

      const sig = normalizeSignature(t, input);
      const harnessProbe = isHarnessSelfProbe(t, input);
      const repeated = (READONLY_TOOLS.has(t) || SHELL_TOOLS.has(t)) && st.seenReadSigs.has(sig);

      if (READONLY_TOOLS.has(t) || SHELL_TOOLS.has(t)) {
        st.seenReadSigs.add(sig);
        if (st.seenReadSigs.size > maxHistory) {
          const oldest = st.seenReadSigs.values().next().value;
          st.seenReadSigs.delete(oldest);
        }
      }

      if (harnessProbe || repeated) {
        if (harnessProbe) st.harnessSelfProbes += 1;
        if (repeated) st.redundantProbes += 1;
        st.consecutiveWasted += 1;
        const kind = harnessProbe ? 'harness_self_probe' : 'redundant_probe';
        st.lastReason = kind;
        let advisory = null;
        if (st.consecutiveWasted >= threshold) {
          st.softReminders += 1;
          advisory = harnessProbe
            ? `Detected ${st.consecutiveWasted} consecutive Harness/runtime self-probes. Environment Context already provides verified project_root, tt_bin, role, and policy; stop inspecting plugin/DB internals and proceed directly with the user's project task.`
            : `Detected ${st.consecutiveWasted} consecutive redundant read-only probes with no new facts. Stop expanding exploration and proceed to decision, delegation, implementation, or replanning.`;
          st.pendingAdvisory = advisory;
        }
        return {classification: kind, consecutiveWasted: st.consecutiveWasted, advisory, stats: this.stats(sid)};
      }

      // Normal new project exploration is ALWAYS allowed and resets consecutive wasted streak
      st.consecutiveWasted = 0;
      st.pendingAdvisory = null;
      return {classification: 'normal_explore', advisory: null, stats: this.stats(sid)};
    },

    consumeAdvisory(sid) {
      if (!sid || !sessions.has(sid)) return null;
      const st = sessions.get(sid);
      const msg = st.pendingAdvisory;
      st.pendingAdvisory = null;
      return msg;
    },

    stats(sid) {
      if (!sid || !sessions.has(sid)) return null;
      const st = sessions.get(sid);
      return {
        totalToolCalls: st.totalToolCalls,
        shellCalls: st.shellCalls,
        redundantProbes: st.redundantProbes,
        harnessSelfProbes: st.harnessSelfProbes,
        productiveCalls: st.productiveCalls,
        consecutiveWasted: st.consecutiveWasted,
        softReminders: st.softReminders,
      };
    },

    delete(sid) {
      if (sid) sessions.delete(sid);
    },
  };
}
