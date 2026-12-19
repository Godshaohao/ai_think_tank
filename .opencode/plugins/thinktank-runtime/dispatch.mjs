// Deterministic Task Dispatch Ledger, Chief ECONNRESET Reconciler, and Layered Recovery Evaluator.
// Distinguishes: PLANNED, DISPATCHING, DISPATCHED, DISPATCH_UNKNOWN, DISPATCH_FAILED, RUNNING, COMPLETED.
import {
  appendFileSync,
  closeSync,
  fsyncSync,
  lstatSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  rmdirSync,
  writeSync,
} from 'node:fs';
import {join} from 'node:path';
import {randomUUID} from 'node:crypto';

export const DISPATCH_STATES = Object.freeze([
  'PLANNED',
  'DISPATCHING',
  'DISPATCHED',
  'DISPATCH_UNKNOWN',
  'DISPATCH_FAILED',
  'RUNNING',
  'COMPLETED',
]);

const VALID_STATES = new Set(DISPATCH_STATES);
const TRANSITIONS = Object.freeze({
  PLANNED: new Set(['DISPATCHING', 'DISPATCH_FAILED']),
  DISPATCHING: new Set(['DISPATCHED', 'DISPATCH_UNKNOWN', 'DISPATCH_FAILED', 'RUNNING', 'COMPLETED']),
  DISPATCHED: new Set(['RUNNING', 'COMPLETED', 'DISPATCH_UNKNOWN', 'DISPATCH_FAILED']),
  DISPATCH_UNKNOWN: new Set(['DISPATCH_FAILED', 'RUNNING', 'COMPLETED', 'DISPATCH_UNKNOWN']),
  DISPATCH_FAILED: new Set(['DISPATCHING']),
  RUNNING: new Set(['COMPLETED', 'DISPATCH_UNKNOWN', 'DISPATCH_FAILED']),
  COMPLETED: new Set([]),
});

const SECRET_KEY_RE = /^(?:token|secret|password|passwd|cookie|authorization|auth|bearer|credential|apikey|api_key|private_key)$|(?:^|[_-])(?:auth|authorization|secret|password|passwd|cookie|api[_-]?key|bearer|credential|private[_-]?key|access[_-]?token|refresh[_-]?token|token)(?:$|[_-])|[a-z](?:Secret|Token|ApiKey|Password|Passwd|PrivateKey|Credential|Auth)$/i;
const SECRET_VALUE_RE = /\b(?:Bearer|Basic)\s+\S+|\b(?:ghp_|gho_|ghs_|github_pat_|sk-|AKIA|ASIA|AIza|xox[baprs]-)[A-Za-z0-9_-]{8,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----/i;
const BODY_KEY_RE = /^(?:content|newString|oldString|patchText|command|stdout|stderr|messages|system|rawBody|sourceCode)$/i;

function isSecretKey(k) {
  if (k === 'tokens') return false; // numeric token usage counter {input, output, cache}
  return SECRET_KEY_RE.test(k);
}

export function sanitizeForEventLog(value, depth = 0, state = {seen: new WeakSet(), nodes: 0}) {
  if (depth > 6) return '[TRUNCATED_DEPTH]';
  if (state.nodes >= 2000) return '[TRUNCATED_NODES]';
  state.nodes++;
  if (value === null || value === undefined) return value;
  if (typeof value === 'string') {
    if (SECRET_VALUE_RE.test(value)) {
      return '[REDACTED]';
    }
    return value.length > 512 ? value.slice(0, 512) + '…' : value;
  }
  if (typeof value !== 'object') return value;
  if (state.seen.has(value)) return '[SHARED_OR_CIRCULAR]';
  state.seen.add(value);
  if (Array.isArray(value)) {
    return value.slice(0, 50).map(v => sanitizeForEventLog(v, depth + 1, state));
  }
  const out = {};
  let count = 0;
  for (const [k, v] of Object.entries(value)) {
    if (count >= 100) {
      out._truncatedKeys = true;
      break;
    }
    count++;
    if (isSecretKey(k)) {
      out[k] = '[REDACTED]';
    } else if (BODY_KEY_RE.test(k)) {
      out[k] = typeof v === 'string' ? `[OMITTED:${Buffer.byteLength(v, 'utf8')}B]` : '[OMITTED]';
    } else {
      out[k] = sanitizeForEventLog(v, depth + 1, state);
    }
  }
  return out;
}

export function appendRuntimeEvent(dir, event) {
  if (!dir) return null;
  const line = JSON.stringify({
    at: new Date().toISOString(),
    ...sanitizeForEventLog(event),
  }) + '\n';
  appendFileSync(join(dir, 'events.jsonl'), line, {mode: 0o600});
  return line;
}

function sleepMs(ms) {
  const arr = new Int32Array(new SharedArrayBuffer(4));
  Atomics.wait(arr, 0, 0, ms);
}

export function dispatchLedger(dir, {lockRetries = 40, lockWaitMs = 10} = {}) {
  const file = join(dir, 'dispatch-state.json');
  const lock = join(dir, 'dispatch-state.lock');

  function acquire() {
    for (let i = 0; i <= lockRetries; i++) {
      try {
        mkdirSync(lock, {mode: 0o700});
        return;
      } catch (e) {
        if (e.code !== 'EEXIST' || i === lockRetries) {
          throw new Error(`dispatch ledger lock unavailable: ${e.code ?? e.message}`);
        }
        sleepMs(lockWaitMs + Math.floor(Math.random() * 5));
      }
    }
  }

  function load() {
    let st;
    try {
      st = lstatSync(file);
    } catch (e) {
      if (e.code === 'ENOENT') return {version: 1, dispatches: {}};
      throw e;
    }
    if (!st.isFile() || st.isSymbolicLink() || st.uid !== process.getuid() || (st.mode & 0o077)) {
      throw new Error('unsafe dispatch ledger');
    }
    const raw = JSON.parse(readFileSync(file, 'utf8'));
    if (raw.version !== 1 || !raw.dispatches || typeof raw.dispatches !== 'object') {
      throw new Error('corrupted dispatch ledger');
    }
    return raw;
  }

  function atomicWrite(state) {
    const tmp = `${file}.${randomUUID()}`;
    const buf = Buffer.from(JSON.stringify(state, null, 2) + '\n', 'utf8');
    let fd;
    try {
      fd = openSync(tmp, 'wx', 0o600);
      writeSync(fd, buf, 0, buf.length);
      fsyncSync(fd);
    } finally {
      if (fd !== undefined) closeSync(fd);
    }
    renameSync(tmp, file);
  }

  function tx(fn, {write = true} = {}) {
    acquire();
    try {
      const s = load();
      const res = fn(s);
      if (write) atomicWrite(s);
      return res;
    } finally {
      try {
        rmdirSync(lock);
      } catch {
        // ignore
      }
    }
  }

  return {
    plan({dispatchId, goalId = null, taskId, parentSessionId, agent = 'builder', note = ''}) {
      if (!dispatchId || !taskId || !parentSessionId) throw new Error('dispatchId, taskId, and parentSessionId required');
      return tx(s => {
        if (Object.hasOwn(s.dispatches, dispatchId)) {
          throw new Error(`dispatch already exists: ${dispatchId}`);
        }
        const rec = {
          dispatch_id: dispatchId,
          goal_id: goalId,
          task_id: taskId,
          parent_session_id: parentSessionId,
          child_session_id: null,
          agent,
          state: 'PLANNED',
          attempts: 0,
          note: String(note).slice(0, 256),
          created_at: Date.now(),
          updated_at: Date.now(),
          last_error: null,
        };
        s.dispatches[dispatchId] = rec;
        appendRuntimeEvent(dir, {kind: 'dispatch_intent', dispatchId, goalId, taskId, parentSessionId, agent, state: 'PLANNED'});
        return rec;
      });
    },

    transition(dispatchId, nextState, {childSessionId = null, error = null, reason = null} = {}) {
      if (!VALID_STATES.has(nextState)) throw new Error(`invalid dispatch state: ${nextState}`);
      return tx(s => {
        const rec = s.dispatches[dispatchId];
        if (!rec) throw new Error(`unknown dispatch: ${dispatchId}`);
        if (rec.state !== nextState && !TRANSITIONS[rec.state].has(nextState)) {
          throw new Error(`illegal dispatch transition ${rec.state} -> ${nextState}`);
        }
        const prev = rec.state;
        // Duplicate dispatch guard: cannot start DISPATCHING if a child session is already active or unknown
        if (nextState === 'DISPATCHING' && rec.child_session_id && prev !== 'DISPATCH_FAILED') {
          throw new Error(`duplicate dispatch blocked: child ${rec.child_session_id} already bound`);
        }
        rec.state = nextState;
        if (nextState === 'DISPATCHING') rec.attempts++;
        if (childSessionId) rec.child_session_id = childSessionId;
        if (error) rec.last_error = String(error).slice(0, 256);
        rec.updated_at = Date.now();
        appendRuntimeEvent(dir, {
          kind: 'dispatch_state',
          dispatchId,
          taskId: rec.task_id,
          goalId: rec.goal_id,
          parentSessionId: rec.parent_session_id,
          childSessionId: rec.child_session_id,
          from: prev,
          to: nextState,
          attempts: rec.attempts,
          reason,
        });
        return {...rec};
      });
    },

    get(dispatchId) {
      return tx(s => (s.dispatches[dispatchId] ? {...s.dispatches[dispatchId]} : null), {write: false});
    },

    list() {
      return tx(s => Object.values(s.dispatches).map(r => ({...r})), {write: false});
    },

    /**
     * Chief ECONNRESET reconciliation:
     * Queries real child session state via hostQuery(rec):
     *   - { status: 'not_found' } -> DISPATCH_FAILED (safe to re-dispatch)
     *   - { status: 'found', childSessionId, running: true|false, completed: true|false } -> RUNNING/COMPLETED (adopt, forbid duplicate!)
     *   - { status: 'unknown' | 'ambiguous', reason } or thrown error -> DISPATCH_UNKNOWN (pause for manual reconcile)
     */
    async reconcile(dispatchId, hostQuery, {taskLedger = null} = {}) {
      const rec = this.get(dispatchId);
      if (!rec) throw new Error(`unknown dispatch: ${dispatchId}`);
      if (rec.state === 'COMPLETED') {
        return {action: 'ALREADY_COMPLETED', canRedispatch: false, adopted: false, dispatch: rec};
      }
      if (rec.state === 'RUNNING' && rec.child_session_id) {
        return {action: 'ADOPT_EXISTING', canRedispatch: false, adopted: true, childSessionId: rec.child_session_id, dispatch: rec};
      }
      let probe;
      try {
        probe = await hostQuery(rec);
      } catch (err) {
        const updated = this.transition(dispatchId, 'DISPATCH_UNKNOWN', {
          error: err?.message ?? String(err),
          reason: 'host_query_failed',
        });
        appendRuntimeEvent(dir, {kind: 'dispatch_reconcile', dispatchId, outcome: 'PAUSE_UNCERTAIN', reason: 'host_query_failed'});
        return {action: 'PAUSE_UNCERTAIN', canRedispatch: false, adopted: false, dispatch: updated};
      }

      if (probe?.status === 'not_found') {
        const updated = this.transition(dispatchId, 'DISPATCH_FAILED', {reason: 'confirmed_not_created'});
        appendRuntimeEvent(dir, {kind: 'dispatch_reconcile', dispatchId, outcome: 'SAFE_TO_REDISPATCH'});
        return {action: 'SAFE_TO_REDISPATCH', canRedispatch: true, adopted: false, dispatch: updated};
      }

      if (probe?.status === 'found' && typeof probe.childSessionId === 'string' && probe.childSessionId) {
        const nextState = probe.completed ? 'COMPLETED' : 'RUNNING';
        const updated = this.transition(dispatchId, nextState, {
          childSessionId: probe.childSessionId,
          reason: 'adopted_existing_child',
        });
        if (taskLedger) {
          taskLedger.bind(probe.childSessionId, rec.task_id, {
            goalId: rec.goal_id,
            agent: rec.agent,
            parentSessionId: rec.parent_session_id,
          });
        }
        appendRuntimeEvent(dir, {
          kind: 'dispatch_reconcile',
          dispatchId,
          outcome: 'ADOPT_EXISTING',
          childSessionId: probe.childSessionId,
          state: nextState,
        });
        return {action: 'ADOPT_EXISTING', canRedispatch: false, adopted: true, childSessionId: probe.childSessionId, dispatch: updated};
      }

      const updated = this.transition(dispatchId, 'DISPATCH_UNKNOWN', {
        error: probe?.reason ?? 'ambiguous_child_state',
        reason: 'ambiguous_host_state',
      });
      appendRuntimeEvent(dir, {kind: 'dispatch_reconcile', dispatchId, outcome: 'PAUSE_UNCERTAIN', reason: probe?.reason ?? 'ambiguous'});
      return {action: 'PAUSE_UNCERTAIN', canRedispatch: false, adopted: false, dispatch: updated};
    },
  };
}

/**
 * Layered recovery budget gate (forbids infinite retries across Provider Retry -> Session Recovery -> Task Recovery -> Goal Loop).
 */
export function evaluateLayeredRecovery({
  layer,
  recoveriesUsed = 0,
  elapsedMs = 0,
  recordedInput = 0,
  maxRecordedInput = Infinity,
  progressedSinceLastRecovery = true,
  policy = {},
}) {
  const maxRecoveries = layer === 'TASK_RECOVERY'
    ? (policy.max_task_recoveries ?? 2)
    : (policy.max_session_recoveries ?? 2);
  const maxElapsedMs = policy.max_recovery_elapsed_ms ?? 1800000;
  const requireProgress = policy.require_progress_between_recoveries !== false;

  if (recoveriesUsed >= maxRecoveries) {
    return {allowed: false, code: 'RECOVERY_BUDGET_EXHAUSTED', reason: `${layer} max recoveries (${maxRecoveries}) reached`};
  }
  if (elapsedMs >= maxElapsedMs) {
    return {allowed: false, code: 'RECOVERY_TIME_EXHAUSTED', reason: `elapsed ${elapsedMs}ms >= ${maxElapsedMs}ms`};
  }
  if (recordedInput === null || recordedInput === undefined || typeof recordedInput !== 'number' || recordedInput < 0) {
    return {allowed: false, code: 'RECOVERY_USAGE_UNKNOWN', reason: 'recorded token usage unknown'};
  }
  if (recordedInput >= maxRecordedInput) {
    return {allowed: false, code: 'RECOVERY_TOKEN_EXHAUSTED', reason: `recordedInput ${recordedInput} >= ${maxRecordedInput}`};
  }
  if (requireProgress && recoveriesUsed > 0 && !progressedSinceLastRecovery) {
    return {allowed: false, code: 'RECOVERY_NO_PROGRESS', reason: 'no effective progress since previous recovery; require replan'};
  }
  return {allowed: true, code: 'RECOVERY_ALLOWED', nextRecoveryIndex: recoveriesUsed + 1};
}
