// Task Guard ledger: supports auto_session (default) and explicit reject modes.
// Separates Goal ID, Task ID, Session ID, and Plan Version with atomic persistence and locking.
import {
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
import {ownershipVerdict, verifyTransferReceipt} from './ownership.mjs';

const VALID_UNBOUND = new Set(['auto_session', 'reject']);
const MAX_SEEN_EVENTS = 2000;
const READONLY_BINS = new Set([
  'ls', 'pwd', 'cat', 'head', 'tail', 'wc', 'stat', 'file', 'which', 'uname',
  'grep', 'egrep', 'fgrep', 'rg', 'sha256sum', 'md5sum', 'dirname', 'basename',
  'realpath', 'readlink', 'date', 'id', 'whoami', 'echo', 'printf',
]);
const READONLY_GIT = new Set([
  'status', 'diff', 'log', 'show', 'rev-parse', 'branch', 'ls-files', 'describe',
]);
const WRITE_SIGNAL = /<<|>>|(?<!2)>|\b(?:tee|mv|cp|rm|mkdir|rmdir|touch|chmod|chown|ln|dd|truncate|install|patch)\b|write_text|write_bytes|base64|\bsed\b[^\n]*\s-i\b|\bperl\b[^\n]*\s-i\b|\bpython\S*\s+-c\b|\bnode\s+-e\b|\bgit\s+(?:add|commit|push|checkout|switch|reset|rebase|merge|cherry-pick|clean|stash|rm|mv|restore)\b|\bfind\b[^\n]*(?:-exec|-delete|-ok)\b/;

function sleepMs(ms) {
  const arr = new Int32Array(new SharedArrayBuffer(4));
  Atomics.wait(arr, 0, 0, ms);
}

function isSingleReadonlySegment(seg) {
  const trimmed = seg.trim();
  if (!trimmed) return false;
  // Strip harmless 2>/dev/null or 2>&1 stderr redirects before checking tokens
  const cleaned = trimmed.replace(/\b2>(?:\/dev\/null|&1)\b/g, '').trim();
  if (!cleaned) return false;
  if (/[><`]|(\$\()/.test(cleaned)) return false;
  const tokens = cleaned.split(/\s+/);
  // Skip leading VAR=val env assignments
  let idx = 0;
  while (idx < tokens.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(tokens[idx])) idx++;
  const bin = tokens[idx];
  if (!bin) return false;
  if (READONLY_BINS.has(bin)) return true;
  if (bin === 'find') return !tokens.some(t => ['-exec', '-execdir', '-delete', '-ok', '-okdir'].includes(t));
  if (bin === 'git') {
    let subIdx = idx + 1;
    while (subIdx < tokens.length && (tokens[subIdx] === '-C' || tokens[subIdx] === '-c')) subIdx += 2;
    return READONLY_GIT.has(tokens[subIdx] ?? '');
  }
  if ((bin === 'python3' || bin === 'python' || bin === 'node') && tokens.slice(idx + 1).every(t => t === '--version' || t === '-V')) {
    return true;
  }
  return false;
}

export function classifyCommand(tool, args) {
  if (!['shell', 'bash'].includes(tool)) return 'direct';
  const s = typeof args?.command === 'string' ? args.command.trim() : '';
  if (!s) return 'unknown_or_execution';
  if (WRITE_SIGNAL.test(s)) return 'possible_inline_write';
  // Split by ;, &&, ||, | (outside quotes heuristic: reject commands containing newlines or subshells)
  if (/\n|`|\$\(/.test(s)) return 'unknown_or_execution';
  const segments = s.split(/(?:&&|\|\||;|\|)/);
  if (segments.length > 0 && segments.every(isSingleReadonlySegment)) {
    return 'readonly_diagnostic';
  }
  return 'unknown_or_execution';
}

export class TaskGuardStateError extends Error {
  constructor(message, detail = {}) {
    super(message);
    this.name = 'TaskGuardStateError';
    this.code = 'STATE_UNAVAILABLE';
    this.detail = detail;
  }
}

export function normalizePolicy(raw = {}) {
  const unbound_policy = raw.unbound_policy ?? 'auto_session';
  if (!VALID_UNBOUND.has(unbound_policy)) {
    throw new Error(`invalid task_guard.unbound_policy: ${unbound_policy}`);
  }
  const review_after = raw.review_after ?? 2;
  const stop_after = raw.stop_after ?? 3;
  if (!Number.isSafeInteger(review_after) || !Number.isSafeInteger(stop_after) || review_after < 1 || stop_after < review_after) {
    throw new Error('invalid task_guard thresholds');
  }
  return {unbound_policy, review_after, stop_after};
}

function key(x, label = 'identity') {
  if (typeof x !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(x) || ['__proto__', 'constructor', 'prototype'].includes(x)) {
    throw new Error(`invalid ${label}`);
  }
  return x;
}

function optionalKey(x, label) {
  if (x === undefined || x === null || x === '') return null;
  return key(x, label);
}

function defaultTask(taskId, {goalId = null, bindingKind = 'explicit', agent = 'unknown'} = {}) {
  return {
    task_id: taskId,
    goal_id: goalId,
    binding_kind: bindingKind,
    agent,
    plan: 1,
    rejections: 0,
    total_rejections: 0,
    observe_rejections: 0,
    attempts: 0,
    observe_attempts: 0,
    bytes: 0,
    started: Date.now(),
    progress: 0,
    approval: null,
    last_evidence: null,
  };
}

function upgradeState(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new TaskGuardStateError('invalid ledger root object');
  }
  if (raw.version === 2) {
    if (!raw.tasks || typeof raw.tasks !== 'object' || Array.isArray(raw.tasks)
        || !raw.sessions || typeof raw.sessions !== 'object' || Array.isArray(raw.sessions)) {
      throw new TaskGuardStateError('corrupted v2 ledger structure');
    }
    for (const [taskId, task] of Object.entries(raw.tasks)) {
      if (!task || typeof task !== 'object' || Array.isArray(task)) {
        throw new TaskGuardStateError('invalid task record');
      }
      if (['owner_role', 'owner_session', 'delegated_by', 'owner_dispatch', 'plan_version']
        .some(field => Object.hasOwn(task, field))) {
        const valid = task.task_id === taskId
          && ['owner_role', 'delegated_by', 'owner_dispatch']
            .every(field => typeof task[field] === 'string' && task[field])
          && Number.isSafeInteger(task.plan_version) && task.plan_version > 0
          && task.plan_version === task.plan && Array.isArray(task.owner_sessions)
          && new Set(task.owner_sessions).size === task.owner_sessions.length
          && task.owner_sessions.every(session => typeof session === 'string'
            && raw.sessions[session]?.task_id === taskId)
          && (task.owner_session === null
            ? task.owner_sessions.length === 0
            : task.owner_sessions.at(-1) === task.owner_session
              && raw.sessions[task.owner_session]?.task_id === taskId
              && raw.sessions[task.owner_session]?.agent === task.owner_role);
        if (!valid) throw new TaskGuardStateError('invalid task ownership record');
      }
    }
    if (!Array.isArray(raw.seen_events)) raw.seen_events = [];
    return raw;
  }
  if (raw.version === 1 && raw.tasks && raw.sessions) {
    const tasks = {};
    for (const [tid, t] of Object.entries(raw.tasks)) {
      tasks[tid] = {
        ...defaultTask(tid),
        plan: Number.isSafeInteger(t.plan) ? t.plan : 1,
        rejections: Number.isSafeInteger(t.rejections) ? t.rejections : 0,
        total_rejections: Number.isSafeInteger(t.totalRejections) ? t.totalRejections : (t.rejections ?? 0),
        attempts: Number.isSafeInteger(t.attempts) ? t.attempts : 0,
        bytes: Number.isSafeInteger(t.bytes) ? t.bytes : 0,
        started: Number.isSafeInteger(t.started) ? t.started : Date.now(),
        progress: Number.isSafeInteger(t.progress) ? t.progress : 0,
        approval: t.approval ?? null,
        last_evidence: t.lastEvidence ?? null,
      };
    }
    const sessions = {};
    for (const [sid, tid] of Object.entries(raw.sessions)) {
      if (typeof tid !== 'string') throw new TaskGuardStateError('corrupted v1 session map');
      sessions[sid] = {
        session_id: sid,
        task_id: tid,
        goal_id: null,
        parent_session_id: null,
        agent: 'unknown',
        binding_kind: 'explicit',
      };
    }
    return {version: 2, tasks, sessions, seen_events: []};
  }
  throw new TaskGuardStateError('unsupported ledger version');
}

function recordSeen(state, eventId) {
  if (!eventId) return false;
  if (state.seen_events.includes(eventId)) return true;
  state.seen_events.push(eventId);
  if (state.seen_events.length > MAX_SEEN_EVENTS) {
    state.seen_events.splice(0, state.seen_events.length - MAX_SEEN_EVENTS);
  }
  return false;
}

export function ledger(dir, rawPolicy = {}, {lockRetries = 40, lockWaitMs = 10} = {}) {
  const policy = normalizePolicy(rawPolicy);
  const file = join(dir, 'task-guard.json');
  const lock = join(dir, 'task-guard.lock');

  function acquireLock() {
    for (let attempt = 0; attempt <= lockRetries; attempt++) {
      try {
        mkdirSync(lock, {mode: 0o700});
        return;
      } catch (e) {
        if (e.code !== 'EEXIST') {
          throw new TaskGuardStateError(`unable to create ledger lock: ${e.code ?? e.message}`, {reason: 'lock_io_error'});
        }
        if (attempt === lockRetries) {
          throw new TaskGuardStateError('ledger lock contention or stale lock detected', {reason: 'lock_timeout'});
        }
        sleepMs(lockWaitMs + Math.floor(Math.random() * 6));
      }
    }
  }

  function atomicWrite(state) {
    const tmp = `${file}.${randomUUID()}`;
    const payload = Buffer.from(JSON.stringify(state, null, 2) + '\n', 'utf8');
    let fd;
    try {
      fd = openSync(tmp, 'wx', 0o600);
      writeSync(fd, payload, 0, payload.length);
      fsyncSync(fd);
    } finally {
      if (fd !== undefined) closeSync(fd);
    }
    renameSync(tmp, file);
  }

  function loadState() {
    let st;
    try {
      st = lstatSync(file);
    } catch (e) {
      if (e.code === 'ENOENT') return {version: 2, tasks: {}, sessions: {}, seen_events: []};
      throw new TaskGuardStateError(`cannot stat ledger: ${e.code ?? e.message}`, {reason: 'stat_failed'});
    }
    if (!st.isFile() || st.isSymbolicLink() || st.uid !== process.getuid() || (st.mode & 0o077)) {
      throw new TaskGuardStateError('unsafe ledger permissions or symlink', {reason: 'unsafe_ledger'});
    }
    let parsed;
    try {
      parsed = JSON.parse(readFileSync(file, 'utf8'));
    } catch (e) {
      throw new TaskGuardStateError(`corrupted ledger JSON: ${e.message}`, {reason: 'corrupted_json'});
    }
    return upgradeState(parsed);
  }

  function transaction(fn, {write = true} = {}) {
    acquireLock();
    try {
      const state = loadState();
      const result = fn(state);
      if (write) atomicWrite(state);
      return result;
    } catch (e) {
      if (e instanceof TaskGuardStateError) throw e;
      if (e instanceof SyntaxError) throw new TaskGuardStateError(e.message, {reason: 'corrupted_json'});
      throw e;
    } finally {
      try {
        rmdirSync(lock);
      } catch {
        // Ignore only if lock was already removed unexpectedly
      }
    }
  }

  function ensureAutoSession(state, session, {parentID = null, agent = 'unknown', goalID = null} = {}) {
    const parentRec = parentID && Object.hasOwn(state.sessions, parentID) ? state.sessions[parentID] : null;
    const inheritedGoal = goalID ?? parentRec?.goal_id ?? null;
    if (Object.hasOwn(state.sessions, session)) {
      const rec = state.sessions[session];
      if (!rec.parent_session_id && parentID) rec.parent_session_id = parentID;
      if ((!rec.agent || rec.agent === 'unknown') && agent && agent !== 'unknown') rec.agent = agent;
      if (!rec.goal_id && inheritedGoal) rec.goal_id = inheritedGoal;
      const t = state.tasks[rec.task_id];
      if (t) {
        if (!t.goal_id && rec.goal_id) t.goal_id = rec.goal_id;
        if ((!t.agent || t.agent === 'unknown') && rec.agent !== 'unknown') t.agent = rec.agent;
      }
      return rec;
    }
    // Independent task ID per auto-registered session (inherits Goal ID only, never parent Task ID)
    const taskId = `auto_${session}`;
    if (!Object.hasOwn(state.tasks, taskId)) {
      state.tasks[taskId] = defaultTask(taskId, {
        goalId: inheritedGoal,
        bindingKind: 'auto_session',
        agent,
      });
    }
    const rec = {
      session_id: session,
      task_id: taskId,
      goal_id: inheritedGoal,
      parent_session_id: parentID,
      agent,
      binding_kind: 'auto_session',
    };
    state.sessions[session] = rec;
    return rec;
  }

  function ownerBinding(state, task, session, role, {transfer = false} = {}) {
    const record = state.sessions[session];
    if (record) {
      const other = state.tasks[record.task_id];
      if (record.agent !== 'unknown' && record.agent !== role) throw Error('session role mismatch');
      if (record.task_id !== task.task_id) {
        const emptyAutoSession = record.binding_kind === 'auto_session' && other && !other.owner_role
          && ['attempts', 'observe_attempts', 'rejections', 'total_rejections', 'bytes', 'progress']
            .every(field => other[field] === 0);
        const parentTransfer = transfer && session === task.delegated_by && role === 'chief'
          && other && !other.owner_role && record.agent === role;
        if (!emptyAutoSession && !parentTransfer) throw Error('session already belongs to another task');
      }
      if (!transfer && record.parent_session_id && record.parent_session_id !== task.delegated_by) {
        throw Error('session parent mismatch');
      }
    }
    state.sessions[session] = {
      session_id: session, task_id: task.task_id, goal_id: task.goal_id,
      parent_session_id: record?.parent_session_id ?? (session === task.delegated_by ? null : task.delegated_by),
      agent: role, binding_kind: 'explicit',
    };
    task.owner_session = session;
    if (!task.owner_sessions.includes(session)) task.owner_sessions.push(session);
  }

  function verifyOwner(task, {oldSession, role, planVersion}) {
    if (!task?.owner_session || task.owner_session !== oldSession || task.owner_role !== role
        || task.plan_version !== planVersion) throw Error('task ownership changed');
  }

  return {
    policy,
    bind(session, task, {goalId = null, agent = 'unknown', parentSessionId = null} = {}) {
      session = key(session, 'session');
      task = key(task, 'task');
      goalId = optionalKey(goalId, 'goal');
      parentSessionId = optionalKey(parentSessionId, 'parentSession');
      agent = optionalKey(agent, 'agent') ?? 'unknown';
      return transaction(s => {
        const owned = s.tasks[task];
        if (owned?.owner_role) {
          if (owned.owner_session !== session || owned.owner_role !== agent
              || (goalId && owned.goal_id !== goalId)) {
            throw Error('owned task requires the ownership transition protocol');
          }
          return {session, task, goal_id: owned.goal_id, plan: owned.plan};
        }
        if (Object.hasOwn(s.sessions, session)) {
          const existing = s.sessions[session];
          if (existing.binding_kind === 'explicit' && existing.task_id !== task) {
            throw new Error('session already explicitly bound to another task');
          }
        }
        const parentGoal = parentSessionId && Object.hasOwn(s.sessions, parentSessionId)
          ? s.sessions[parentSessionId].goal_id
          : null;
        const resolvedGoal = goalId ?? parentGoal ?? (Object.hasOwn(s.tasks, task) ? s.tasks[task].goal_id : null);
        if (!Object.hasOwn(s.tasks, task)) {
          s.tasks[task] = defaultTask(task, {goalId: resolvedGoal, bindingKind: 'explicit', agent});
        } else {
          if (!s.tasks[task].goal_id && resolvedGoal) s.tasks[task].goal_id = resolvedGoal;
          if (s.tasks[task].agent === 'unknown' && agent !== 'unknown') s.tasks[task].agent = agent;
        }
        s.sessions[session] = {
          session_id: session,
          task_id: task,
          goal_id: resolvedGoal,
          parent_session_id: parentSessionId,
          agent,
          binding_kind: 'explicit',
        };
        return {session, task, goal_id: resolvedGoal, plan: s.tasks[task].plan};
      });
    },

    declareOwner(taskId, {parentSession, role, planVersion = 1, dispatchId, goalId = null, budget = null}) {
      taskId = key(taskId, 'task');
      parentSession = key(parentSession, 'parentSession');
      role = key(role, 'owner role');
      dispatchId = key(dispatchId, 'dispatch');
      goalId = optionalKey(goalId, 'goal');
      if (['chief', 'unknown'].includes(role)) throw Error('invalid delegated owner role');
      if (budget !== null) {
        const positive = ['started_at_ms', 'max_elapsed_ms', 'max_recorded_input', 'max_recoveries'];
        const nonnegative = ['recorded_input_before_round', 'recoveries_before_round'];
        if (typeof budget !== 'object' || Array.isArray(budget)
            || Object.keys(budget).length !== positive.length + nonnegative.length
            || !positive.every(field => Number.isSafeInteger(budget[field]) && budget[field] > 0)
            || !nonnegative.every(field => Number.isSafeInteger(budget[field]) && budget[field] >= 0)) {
          throw Error('invalid cumulative task budget');
        }
        budget = Object.fromEntries([...positive, ...nonnegative].map(field => [field, budget[field]]));
      }
      if (!Number.isSafeInteger(planVersion) || planVersion < 1) throw Error('invalid plan version');
      return transaction(state => {
        const known = state.tasks[taskId];
        if (known) {
          if (known.delegated_by === parentSession && known.owner_role === role
              && known.owner_dispatch === dispatchId && known.plan_version === planVersion
              && known.goal_id === goalId && (!budget
                || JSON.stringify(budget) === JSON.stringify(known.owned_budget))) return known;
          throw Error('task already exists; reconcile ownership');
        }
        if (state.sessions[parentSession]?.goal_id && goalId
            && state.sessions[parentSession].goal_id !== goalId) throw Error('parent goal mismatch');
        const task = defaultTask(taskId, {goalId, agent: role});
        Object.assign(task, {
          owner_role: role, owner_session: null, delegated_by: parentSession, owner_dispatch: dispatchId,
          owner_sessions: [], plan: planVersion, plan_version: planVersion,
          ...(budget ? {owned_budget: budget} : {}),
        });
        state.tasks[taskId] = task;
        return task;
      });
    },

    bindOwner(taskId, {parentSession, session, role, dispatchId}) {
      taskId = key(taskId, 'task');
      session = key(session, 'session');
      return transaction(state => {
        const task = state.tasks[taskId];
        if (!task || task.delegated_by !== parentSession || task.owner_role !== role
            || task.owner_dispatch !== dispatchId || session === parentSession) {
          throw Error('dispatch receipt does not match the delegated task');
        }
        if (task.owner_session === session) return task;
        if (task.owner_session !== null) throw Error('task already has an owner');
        ownerBinding(state, task, session, role);
        return task;
      });
    },

    fenceForRecovery(taskId, {oldSession, role, planVersion, recoveryId}) {
      taskId = key(taskId, 'task');
      recoveryId = key(recoveryId, 'recovery');
      return transaction(state => {
        const task = state.tasks[taskId];
        verifyOwner(task, {oldSession, role, planVersion});
        if (task.owner_recovery && task.owner_recovery !== recoveryId) {
          throw Error('another recovery is unresolved');
        }
        task.owner_recovery = recoveryId;
        return task;
      });
    },

    moveOwner(taskId, {oldSession, newSession, role, planVersion, recoveryId}) {
      taskId = key(taskId, 'task');
      newSession = key(newSession, 'new session');
      recoveryId = key(recoveryId, 'recovery');
      return transaction(state => {
        const task = state.tasks[taskId];
        if (task?.owner_session === newSession && task.owner_role === role
            && task.plan_version === planVersion && task.owner_last_recovery?.id === recoveryId
            && task.owner_last_recovery.from === oldSession && !task.owner_recovery) return task;
        verifyOwner(task, {oldSession, role, planVersion});
        if (task.owner_recovery !== recoveryId) throw Error('task is not fenced for this recovery');
        if (newSession !== oldSession && task.owner_sessions.includes(newSession)) {
          throw Error('replacement was previously a writer');
        }
        ownerBinding(state, task, newSession, role);
        task.owner_last_recovery = {id: recoveryId, from: oldSession};
        task.owner_recovery = null;
        return task;
      });
    },

    transferOwner(workspace, receiptPath, trustAnchor, anchorFingerprint) {
      const receipt = verifyTransferReceipt(workspace, receiptPath, trustAnchor, anchorFingerprint);
      const taskId = key(receipt.task_id, 'task');
      const oldSession = key(receipt.old_session, 'old session');
      const newSession = key(receipt.new_session, 'new session');
      const role = key(receipt.old_role, 'old role');
      const approvalId = key(receipt.approval_id, 'approval');
      return transaction(state => {
        const task = state.tasks[taskId];
        verifyOwner(task, {oldSession, role, planVersion: receipt.old_plan_version});
        if (task.owner_recovery || task.delegated_by !== newSession || task.owner_role === 'chief'
            || receipt.new_plan_version !== task.plan_version + 1
            || task.owner_sessions.includes(newSession)) {
          throw Error('ownership approval does not match a transferable task');
        }
        const sibling = Object.values(state.tasks).find(candidate =>
          candidate.task_id !== taskId && candidate.delegated_by === newSession && candidate.owner_role);
        if (sibling) throw Error('Chief session has another delegated task; isolation required');
        ownerBinding(state, task, newSession, 'chief', {transfer: true});
        task.owner_role = 'chief';
        task.plan = receipt.new_plan_version;
        task.plan_version = receipt.new_plan_version;
        task.owner_transfer = {approvalId, paths: receipt.paths, planVersion: receipt.new_plan_version};
        return task;
      });
    },

    checkOwner(session, details) {
      if (session != null) session = key(session, 'session');
      return transaction(state => ownershipVerdict(state, session, details), {write: false});
    },

    registerSession(session, {parentID = null, agent = 'unknown', goalID = null, eventID = null} = {}) {
      session = key(session, 'session');
      parentID = optionalKey(parentID, 'parentSession');
      goalID = optionalKey(goalID, 'goal');
      agent = optionalKey(agent, 'agent') ?? 'unknown';
      return transaction(s => {
        if (recordSeen(s, eventID)) return {duplicate: true, session};
        if (Object.hasOwn(s.sessions, session)) {
          const rec = ensureAutoSession(s, session, {parentID, agent, goalID});
          return {duplicate: false, session, task: rec.task_id, goal_id: rec.goal_id, binding_kind: rec.binding_kind};
        }
        if (policy.unbound_policy === 'auto_session') {
          const rec = ensureAutoSession(s, session, {parentID, agent, goalID});
          return {duplicate: false, session, task: rec.task_id, goal_id: rec.goal_id, binding_kind: rec.binding_kind};
        }
        return {duplicate: false, session, task: null, goal_id: goalID, binding_kind: 'unbound'};
      });
    },

    approve(task, plan, evidence) {
      task = key(task, 'task');
      if (typeof evidence !== 'string' || !evidence.trim()) throw new Error('approval evidence required');
      return transaction(s => {
        const t = s.tasks[task];
        if (!t || plan !== t.plan + 1) throw new Error('invalid plan version');
        if (t.owner_recovery) throw Error('reconcile recovery before approving a new plan');
        t.plan = plan;
        if (t.owner_role) t.plan_version = plan;
        t.rejections = 0;
        t.approval = evidence.slice(0, 512);
        return {task, plan: t.plan, rejections: t.rejections};
      });
    },

    progress(task, evidence) {
      task = key(task, 'task');
      if (typeof evidence !== 'string' || !evidence.trim()) throw new Error('verification evidence required');
      return transaction(s => {
        const t = s.tasks[task];
        if (!t) throw new Error('unknown task');
        t.progress++;
        t.last_evidence = evidence.slice(0, 512);
        return {task, progress: t.progress};
      });
    },

    status(taskId = null) {
      return transaction(s => {
        if (taskId) {
          taskId = key(taskId, 'task');
          return s.tasks[taskId] ?? null;
        }
        return {version: s.version, policy, tasks: s.tasks, sessions: s.sessions};
      }, {write: false});
    },

    check(session, r, {enforce = false, tool = null, args = null, agent = null, eventID = null} = {}) {
      return transaction(s => {
        if (eventID && recordSeen(s, eventID)) {
          return {duplicate: true, action: 'DUPLICATE_EVENT', code: 'DUPLICATE_EVENT', blocked: false};
        }
        const classification = tool ? classifyCommand(tool, args) : 'direct';
        const validSession = typeof session === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(session) && !['__proto__', 'constructor', 'prototype'].includes(session);
        let rec = validSession && Object.hasOwn(s.sessions, session) ? s.sessions[session] : null;
        if (!rec && validSession && policy.unbound_policy === 'auto_session') {
          rec = ensureAutoSession(s, session, {agent: optionalKey(agent, 'agent') ?? 'unknown'});
        }
        if (!rec) {
          return {
            code: 'UNBOUND',
            action: 'UNBOUND',
            mode: enforce ? 'enforce' : 'observe',
            unbound_policy: policy.unbound_policy,
            blocked: enforce,
            would_block: true,
            task: null,
            goal_id: null,
            plan: null,
            classification,
          };
        }
        const t = s.tasks[rec.task_id];
        if (!t) {
          throw new TaskGuardStateError(`dangling session binding to missing task ${rec.task_id}`, {reason: 'dangling_task'});
        }
        const isReadonlyDiag = classification === 'readonly_diagnostic';
        const alreadyPaused = t.rejections >= policy.stop_after;

        if (!enforce) {
          // Observe mode: NEVER mutate enforced rejection state or block tools.
          t.observe_attempts++;
          if (!r.allowed) t.observe_rejections++;
          const projected = !r.allowed ? t.rejections + 1 : t.rejections;
          const observed_action = alreadyPaused
            ? (isReadonlyDiag && r.allowed ? 'REPLAN_REQUIRED_READONLY_ALLOWED' : 'REPLAN_REQUIRED')
            : !r.allowed
              ? (projected >= policy.stop_after ? 'REPLAN_REQUIRED' : projected >= policy.review_after ? 'REVIEW_REQUIRED' : 'SPLIT_REQUIRED')
              : 'CONTINUE';
          return {
            code: observed_action,
            action: observed_action,
            mode: 'observe',
            unbound_policy: policy.unbound_policy,
            binding_kind: rec.binding_kind,
            task: t.task_id,
            goal_id: t.goal_id,
            plan: t.plan,
            rejections: t.rejections,
            totalRejections: t.total_rejections,
            observeRejections: t.observe_rejections,
            attempts: t.attempts,
            observeAttempts: t.observe_attempts,
            generatedArgumentBytes: t.bytes,
            elapsedMs: Date.now() - t.started,
            progress: t.progress,
            classification,
            blocked: false,
            would_block: !r.allowed || (alreadyPaused && !isReadonlyDiag),
          };
        }

        // Enforce mode
        t.attempts++;
        t.bytes += r.bytes;
        if (alreadyPaused) {
          if (isReadonlyDiag && r.allowed) {
            return {
              code: 'REPLAN_REQUIRED_READONLY_ALLOWED',
              action: 'REPLAN_REQUIRED_READONLY_ALLOWED',
              mode: 'enforce',
              unbound_policy: policy.unbound_policy,
              binding_kind: rec.binding_kind,
              task: t.task_id,
              goal_id: t.goal_id,
              plan: t.plan,
              rejections: t.rejections,
              totalRejections: t.total_rejections,
              observeRejections: t.observe_rejections,
              attempts: t.attempts,
              generatedArgumentBytes: t.bytes,
              elapsedMs: Date.now() - t.started,
              progress: t.progress,
              classification,
              paused: true,
              blocked: false,
            };
          }
          return {
            code: 'REPLAN_REQUIRED',
            action: 'REPLAN_REQUIRED',
            mode: 'enforce',
            unbound_policy: policy.unbound_policy,
            binding_kind: rec.binding_kind,
            task: t.task_id,
            goal_id: t.goal_id,
            plan: t.plan,
            rejections: t.rejections,
            totalRejections: t.total_rejections,
            observeRejections: t.observe_rejections,
            attempts: t.attempts,
            generatedArgumentBytes: t.bytes,
            elapsedMs: Date.now() - t.started,
            progress: t.progress,
            classification,
            paused: true,
            blocked: true,
          };
        }

        if (!r.allowed) {
          t.rejections++;
          t.total_rejections++;
        }
        const action = !r.allowed
          ? (t.rejections >= policy.stop_after
            ? 'REPLAN_REQUIRED'
            : t.rejections >= policy.review_after
              ? 'REVIEW_REQUIRED'
              : 'SPLIT_REQUIRED')
          : 'CONTINUE';
        return {
          code: action,
          action,
          mode: 'enforce',
          unbound_policy: policy.unbound_policy,
          binding_kind: rec.binding_kind,
          task: t.task_id,
          goal_id: t.goal_id,
          plan: t.plan,
          rejections: t.rejections,
          totalRejections: t.total_rejections,
          observeRejections: t.observe_rejections,
          attempts: t.attempts,
          generatedArgumentBytes: t.bytes,
          elapsedMs: Date.now() - t.started,
          progress: t.progress,
          classification,
          paused: t.rejections >= policy.stop_after,
          blocked: !r.allowed || t.rejections >= policy.stop_after,
        };
      });
    },
  };
}
