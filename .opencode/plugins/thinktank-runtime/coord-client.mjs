// Thin Runtime V2 <-> tt_coord bridge client (P2: §5.1-5.3).
// Calls the single Python `tools/tt coord` domain API (never writes SQLite directly from Node).
import {execFileSync} from 'node:child_process';
import {existsSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_TT = join(HERE, '..', '..', '..', 'tools', 'tt');

export function createCoordClient({
  coordHome = process.env.TT_COORD_HOME ?? null,
  projectId = process.env.TT_COORD_PROJECT ?? null,
  ttPath = DEFAULT_TT,
  pythonBin = process.env.PYTHON3 ?? 'python3',
  timeoutMs = 2500,
  hostInstanceId = null,
} = {}) {
  const enabled = Boolean(coordHome && projectId && existsSync(ttPath));
  const registeredSessions = new Set();
  const latenciesMs = [];

  function invoke(args, {mutate = false} = {}) {
    if (!enabled) {
      return {status: 'DISABLED', enabled: false};
    }
    const t0 = performance.now();
    try {
      const stdout = execFileSync(pythonBin, ['-B', ttPath, 'coord', ...args], {
        env: {...process.env, TT_COORD_HOME: coordHome},
        encoding: 'utf8',
        timeout: timeoutMs,
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      const ms = performance.now() - t0;
      latenciesMs.push(ms);
      if (latenciesMs.length > 200) latenciesMs.shift();
      return JSON.parse(stdout);
    } catch (err) {
      const ms = performance.now() - t0;
      latenciesMs.push(ms);
      if (latenciesMs.length > 200) latenciesMs.shift();
      const rawOut = err?.stdout ? String(err.stdout).trim() : '';
      if (rawOut.startsWith('{')) {
        try {
          const parsed = JSON.parse(rawOut);
          return {...parsed, degraded: !mutate, failed: true};
        } catch { /* fall through */ }
      }
      return {
        status: mutate ? 'BLOCKED' : 'DEGRADED',
        degraded: true,
        failed: true,
        error: err?.message ? String(err.message).slice(0, 256) : 'coord_unavailable',
      };
    }
  }

  return {
    enabled,
    coordHome,
    projectId,

    registerSession(sessionId, role = 'chief') {
      if (!enabled || !sessionId) return {status: 'DISABLED'};
      if (registeredSessions.has(sessionId)) return {status: 'ALREADY_REGISTERED', sessionId};
      const args = [
        'agent', 'register', '--project', projectId,
        '--instance-id', String(sessionId), '--role', String(role || 'chief'),
      ];
      if (hostInstanceId) args.push('--host-instance-id', String(hostInstanceId));
      const res = invoke(args, {mutate: false});
      if (res.status === 'REGISTERED') registeredSessions.add(sessionId);
      return res;
    },

    queryContextPack({taskId = null, goalId = null, scopeRef = null, recipient = null, limit = 10, offset = 0, allowDegradedBudget = true, persist = false} = {}) {
      if (!enabled) return {status: 'DISABLED'};
      const args = ['context-pack', 'build', '--project', projectId, '--limit', String(limit), '--offset', String(offset)];
      if (taskId) args.push('--task', String(taskId));
      if (goalId) args.push('--goal', String(goalId));
      if (scopeRef) args.push('--scope-ref', String(scopeRef));
      if (recipient) args.push('--recipient', String(recipient));
      if (allowDegradedBudget) args.push('--allow-degraded-budget');
      if (!persist) args.push('--no-persist');
      return invoke(args, {mutate: false});
    },

    mailInbox(recipient, {pendingOnly = true, limit = 20} = {}) {
      if (!enabled || !recipient) return {status: 'DISABLED'};
      const args = ['mail', 'inbox', '--project', projectId, '--recipient', String(recipient), '--limit', String(limit)];
      if (pendingOnly) args.push('--pending-only');
      return invoke(args, {mutate: false});
    },

    reviewTick({scopeKey, trigger = 'PERIODIC', evidenceDigest = null, issueId = null, candidateRef = null, activeDeltaSeconds = 0, mode = 'observe', intervalActiveMinutes = null, minIntervalMinutes = null, nowIso = null} = {}) {
      if (!enabled || !scopeKey) return {status: 'DISABLED'};
      const args = [
        'review', 'tick', '--project', projectId, '--scope', String(scopeKey),
        '--trigger', String(trigger), '--active-delta-seconds', String(activeDeltaSeconds),
        '--mode', String(mode),
      ];
      if (evidenceDigest) args.push('--evidence-digest', String(evidenceDigest));
      if (issueId) args.push('--issue-id', String(issueId));
      if (candidateRef) args.push('--candidate-ref', String(candidateRef));
      if (intervalActiveMinutes != null) args.push('--interval-active-minutes', String(intervalActiveMinutes));
      if (minIntervalMinutes != null) args.push('--min-interval-minutes', String(minIntervalMinutes));
      if (nowIso) args.push('--now', String(nowIso));
      return invoke(args, {mutate: false});
    },

    evaluateReviews({scopeKey, candidateRef = null, mode = 'observe', intervalActiveMinutes = null, minIntervalMinutes = null, nowIso = null} = {}) {
      if (!enabled || !scopeKey) return {status: 'DISABLED'};
      const args = [
        'review', 'evaluate', '--project', projectId, '--scope', String(scopeKey),
        '--mode', String(mode),
      ];
      if (candidateRef) args.push('--candidate-ref', String(candidateRef));
      if (intervalActiveMinutes != null) args.push('--interval-active-minutes', String(intervalActiveMinutes));
      if (minIntervalMinutes != null) args.push('--min-interval-minutes', String(minIntervalMinutes));
      if (nowIso) args.push('--now', String(nowIso));
      return invoke(args, {mutate: false});
    },

    importEvents(sourcePath, {sourceId = null, sourceName = null} = {}) {
      if (!enabled || !sourcePath || !existsSync(sourcePath)) return {status: 'DISABLED'};
      const args = ['import', '--project', projectId, '--kind', 'events', '--source', String(sourcePath)];
      if (sourceId) args.push('--source-id', String(sourceId));
      if (sourceName) args.push('--source-name', String(sourceName));
      return invoke(args, {mutate: false});
    },

    createRecoveryRequest({sessionId, failureCategory = 'PROVIDER_TRANSPORT_ERROR', recoveryMode = 'manual', goalId = null, taskId = null, ownerEpoch = 0, worktreeId = null, recoveryId = null} = {}) {
      if (!enabled || !sessionId) return {status: 'DISABLED'};
      const args = [
        'recovery', 'create', '--project', projectId,
        '--session', String(sessionId),
        '--failure-category', String(failureCategory),
        '--mode', String(recoveryMode),
        '--owner-epoch', String(ownerEpoch ?? 0),
      ];
      if (goalId) args.push('--goal', String(goalId));
      if (taskId) args.push('--task', String(taskId));
      if (worktreeId) args.push('--worktree-id', String(worktreeId));
      if (recoveryId) args.push('--recovery-id', String(recoveryId));
      return invoke(args, {mutate: true});
    },

    stats() {
      const sorted = [...latenciesMs].sort((a, b) => a - b);
      const pick = p => (sorted.length ? Number(sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * p))].toFixed(2)) : null);
      return {
        enabled,
        calls: sorted.length,
        p50_ms: pick(0.5),
        p95_ms: pick(0.95),
        max_ms: sorted.length ? Number(sorted[sorted.length - 1].toFixed(2)) : null,
      };
    },
  };
}
