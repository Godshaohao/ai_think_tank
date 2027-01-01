import {execFile} from 'node:child_process';
import {createHash, randomUUID} from 'node:crypto';
import {constants, lstatSync, readFileSync, realpathSync} from 'node:fs';
import {lstat, mkdir, open, readdir, rename, rm} from 'node:fs/promises';
import {dirname, isAbsolute, join, resolve, sep} from 'node:path';
import {evaluateLayeredRecovery} from './dispatch.mjs';

const MAX_RECORD_BYTES = 64 * 1024;
const MAX_EVIDENCE_BYTES = 32 * 1024 * 1024;
const RECORD_NAME = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.json$/;
const ID = /^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$/;
const pending = new Set(['REQUESTED', 'CREATING', 'CREATED', 'SUBMITTING', 'SUBMITTED']);
const active = new Set(['STARTED', 'SUCCEEDED', 'FAILED']);
const safeID = x => typeof x === 'string' && ID.test(x);
const count = x => Number.isSafeInteger(x) && x >= 0;
const within = (root, path) => path === root || path.startsWith(root + sep);
const audit = (record, code = record.phase) => ({
  code, phase: record.phase, recoveryId: record.recoveryId, taskId: record.taskId,
  goalId: record.goalId, oldSession: record.oldSession, newSession: record.newSession,
});

async function readJSON(path) {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await file.stat();
    if (!stat.isFile() || stat.size > MAX_RECORD_BYTES || stat.uid !== process.getuid() ||
        (stat.mode & 0o077)) throw new Error('unsafe recovery record');
    return JSON.parse(await file.readFile('utf8'));
  } finally {
    await file.close();
  }
}

async function save(path, record) {
  const tmp = path + '.' + randomUUID();
  const data = JSON.stringify(record) + '\n';
  if (Buffer.byteLength(data) > MAX_RECORD_BYTES) throw new Error('oversized recovery record');
  try {
    const file = await open(tmp, 'wx', 0o600);
    try {
      await file.writeFile(data);
      await file.sync();
    } finally {
      await file.close();
    }
    await rename(tmp, path);
    const parent = await open(dirname(path), 'r');
    try {
      await parent.sync();
    } finally {
      await parent.close();
    }
  } finally {
    await rm(tmp, {force: true});
  }
}

async function assertRecordDir(path) {
  try {
    await mkdir(path, {mode: 0o700});
  } catch (error) {
    if (error?.code !== 'EEXIST') throw error;
  }
  const stat = await lstat(path);
  if (!stat.isDirectory() || stat.uid !== process.getuid() || stat.mode & 0o077) {
    throw new Error('unsafe recovery directory');
  }
}

async function checkEvidence(workspace, files) {
  if (!files || typeof files !== 'object' || Array.isArray(files) ||
      !Object.keys(files).length || Object.keys(files).length > 64) return false;
  for (const [relative, expected] of Object.entries(files)) {
    if (!/^[a-f0-9]{64}$/.test(expected) || isAbsolute(relative) || !relative ||
        relative.split('/').some(part => !part || part === '.' || part === '..')) return false;
    const full = resolve(workspace, relative);
    if (!within(workspace, full) || realpathSync(full) !== full) return false;
    const handle = await open(full, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
      const stat = await handle.stat();
      if (!stat.isFile() || stat.size > MAX_EVIDENCE_BYTES) return false;
      const hash = createHash('sha256');
      if (stat.size) {
        for await (const chunk of handle.createReadStream({autoClose: false, end: stat.size - 1})) {
          hash.update(chunk);
        }
      }
      if (hash.digest('hex') !== expected) return false;
    } finally {
      await handle.close();
    }
  }
  return true;
}

function trustedAdapter(workspace, configPath) {
  if (!configPath || !isAbsolute(configPath) || resolve(configPath) !== configPath ||
      within(workspace, configPath) || realpathSync(configPath) !== configPath) return null;
  const stat = lstatSync(configPath);
  if (!stat.isFile() || stat.size > MAX_RECORD_BYTES ||
      ![0, process.getuid()].includes(stat.uid) || (stat.mode & 0o022)) return null;
  const config = JSON.parse(readFileSync(configPath, 'utf8'));
  const [exe, ...args] = Array.isArray(config.adapter_argv) ? config.adapter_argv : [];
  if (config.version !== 2 || config.workspace !== workspace || config.host_contract_verified !== true ||
      typeof exe !== 'string' || !isAbsolute(exe) || within(workspace, realpathSync(exe)) ||
      !args.every(x => typeof x === 'string')) return null;
  const invoke = (operation, report) => new Promise((accept, reject) => {
    const childEnv = {...process.env};
    delete childEnv.PYTHONHOME;
    const child = execFile(exe, args, {cwd: dirname(configPath), env: childEnv, timeout: 10_000,
      maxBuffer: MAX_RECORD_BYTES, encoding: 'utf8'}, (error, stdout) => {
      if (error) return reject(new Error('trusted adapter command failed'));
      try {
        accept(JSON.parse(stdout));
      } catch {
        reject(new Error('invalid trusted adapter response'));
      }
    });
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify({version: 2, workspace, operation, ...report}) + '\n');
  });
  return Object.fromEntries(['inspect', 'create', 'created', 'submit', 'confirm']
    .map(operation => [operation, report => invoke(operation, report)]));
}

function currentOwner(ledger, session) {
  const snapshot = ledger.status();
  const bound = snapshot.sessions[session];
  const task = bound ? snapshot.tasks[bound.task_id] : null;
  if (!task || task.owner_session !== session || !safeID(task.owner_role) ||
      !safeID(task.task_id) || !count(task.plan_version) || !task.plan_version) return null;
  return task;
}

function checkpointValid(checkpoint, record) {
  return checkpoint && checkpoint.taskId === record.taskId && checkpoint.goalId === record.goalId &&
    checkpoint.planVersion === record.planVersion && checkpoint.ownerRole === record.ownerRole &&
    checkpoint.oldSession === record.oldSession &&
    typeof checkpoint.next === 'string' && !!checkpoint.next.trim() &&
    typeof checkpoint.goal === 'string' && !!checkpoint.goal.trim() &&
    typeof checkpoint.acceptance === 'string' && !!checkpoint.acceptance.trim() &&
    typeof checkpoint.model === 'string' && !!checkpoint.model.trim() &&
    count(checkpoint.maxRecordedInput) && checkpoint.maxRecordedInput > 0 &&
    count(checkpoint.maxElapsedMs) && checkpoint.maxElapsedMs > 0 &&
    Buffer.byteLength(JSON.stringify(checkpoint)) <= 16 * 1024;
}

function verifiedReceipt(response, record, session) {
  return response && response.recoveryId === record.recoveryId &&
    response.taskId === record.taskId && response.session === session &&
    response.ownerRole === record.ownerRole && response.planVersion === record.planVersion &&
    safeID(response.evidenceId);
}

/**
 * Host bridge protocol (JSON stdin/stdout, version 2).
 * inspect checks the old session, all owner sessions and their dependent writers, and
 * verifies external writer quiescence independently of a host terminal event.
 * create makes an idle same-role session, associated with the recoveryId and parent.
 * created only looks up an already-created correlated session.
 * submit starts only the specified checkpoint continuation using the explicit session.
 * confirm only observes causally correlated execution, never retries a mutation.
 * A bridge may return null for a read operation with unavailable evidence.
 */
export function createRecoveryExecutor({
  directory, workspace, taskLedger, policy = {}, adapter,
  configPath = process.env.THINKTANK_RECOVERY_CONFIG, now = Date.now,
}) {
  const dataDir = join(directory, 'session-recoveries');
  let host = adapter;
  if (host === undefined) {
    try {
      host = trustedAdapter(workspace, configPath);
    } catch {
      host = null; // fail closed for unreadable, malformed, or untrusted configuration
    }
  }
  const available = !!taskLedger && ['inspect', 'create', 'created', 'submit', 'confirm']
    .every(key => typeof host?.[key] === 'function') &&
    ['fenceForRecovery', 'moveOwner'].every(key => typeof taskLedger?.[key] === 'function');
  const pathFor = id => join(dataDir, id + '.json');

  async function records() {
    const files = (await readdir(dataDir)).filter(name => RECORD_NAME.test(name)).sort();
    const result = [];
    for (const file of files) {
      const entry = await readJSON(join(dataDir, file));
      if (entry?.version !== 2 || file !== entry.recoveryId + '.json' ||
          !safeID(entry.oldSession) || !safeID(entry.taskId) || !safeID(entry.ownerRole) ||
          !count(entry.planVersion) || !count(entry.requestedAt) ||
          !pending.has(entry.phase) && !active.has(entry.phase) &&
          !['BLOCKED', 'UNAVAILABLE'].includes(entry.phase)) throw new Error('invalid recovery record');
      result.push(entry);
    }
    return result.sort((a, b) => a.priorRecoveries - b.priorRecoveries || a.requestedAt - b.requestedAt);
  }

  // Locks are per task so one stalled host operation does not pause other
  // owners. A crash leaves its lock for the trusted operator to reconcile.
  async function access(taskId, action) {
    try {
      await assertRecordDir(dataDir);
      const lockId = createHash('sha256').update(taskId).digest('hex');
      const pathname = join(dataDir, '.lock-' + lockId);
      let lock;
      try {
        lock = await open(pathname, 'wx', 0o600);
      } catch (error) {
        if (error?.code === 'EEXIST') return [{code: 'RECOVERY_LOCKED'}];
        throw error;
      }
      try {
        return await action(await records());
      } finally {
        await lock.close();
        await rm(pathname);
      }
    } catch {
      return [{code: 'RECOVERY_STATE_UNAVAILABLE', taskId}];
    }
  }

  async function visit(session, action) {
    try {
      await assertRecordDir(dataDir);
      const matching = (await records()).filter(record =>
        !session || [record.oldSession, record.newSession].includes(session));
      const taskIds = [...new Set(matching.map(record => record.taskId))];
      return (await Promise.all(taskIds.map(taskId =>
        access(taskId, async all => action(all.filter(record => record.taskId === taskId)))))).flat();
    } catch {
      return [{code: 'RECOVERY_STATE_UNAVAILABLE'}];
    }
  }

  async function update(record, phase, details = {}) {
    Object.assign(record, details, {phase, updatedAt: now()});
    await save(pathFor(record.recoveryId), record);
  }

  async function block(record, reason) {
    await update(record, 'BLOCKED', {blockedReason: reason});
    return audit(record, reason);
  }

  function bridgeRequest(record) {
    const {recoveryId, taskId, goalId, planVersion, ownerRole, oldSession, newSession, sessions, parentSession} = record;
    return {recoveryId, taskId, goalId, planVersion, ownerRole, oldSession, newSession, sessions, parentSession};
  }

  async function confirmation(record) {
    let observed;
    try {
      observed = await host.confirm(bridgeRequest(record));
    } catch {
      return audit(record, 'RECOVERY_CONFIRMATION_UNAVAILABLE');
    }
    if (!verifiedReceipt(observed, record, record.newSession) || !active.has(observed.state)) {
      return audit(record, 'RECOVERY_CONFIRMATION_PENDING');
    }
    if (record.phase !== observed.state) {
      await update(record, observed.state, {confirmation: {
        state: observed.state, session: observed.session, recoveryId: observed.recoveryId,
        evidenceId: observed.evidenceId,
      }});
    }
    return audit(record);
  }

  async function validRestart(record) {
    const task = currentOwner(taskLedger, record.oldSession);
    if (!task || task.task_id !== record.taskId || task.plan_version !== record.planVersion ||
        task.owner_role !== record.ownerRole) return {reason: 'RECOVERY_OWNER_CHANGED'};
    const inspection = await host.inspect(bridgeRequest(record));
    if (!verifiedReceipt(inspection, record, record.oldSession) || inspection.terminal !== true ||
        inspection.writersStopped !== true || typeof inspection.resumable !== 'boolean') {
      return {reason: 'RECOVERY_WRITER_UNCERTAIN'};
    }
    const checkpoint = inspection.checkpoint;
    if (!checkpointValid(checkpoint, record)) return {reason: 'RECOVERY_CHECKPOINT_UNAVAILABLE'};
    try {
      if (!await checkEvidence(workspace, checkpoint.files)) return {reason: 'RECOVERY_CHECKPOINT_CHANGED'};
    } catch {
      return {reason: 'RECOVERY_CHECKPOINT_CHANGED'};
    }
    const {recordedInput, elapsedMs} = inspection;
    const goalBudget = inspection.goalBudget;
    if (!count(task.started) || !count(recordedInput) || !count(elapsedMs) ||
        !count(task.progress)) return {reason: 'RECOVERY_BUDGET_UNAVAILABLE'};
    if (count(task.rejections) && task.rejections >= (taskLedger.policy?.stop_after ?? 3)) {
      return {reason: 'RECOVERY_REPLAN_REQUIRED'};
    }
    const goalBound = !!record.goalId;
    if (goalBound && (!count(goalBudget?.recordedInput) || !count(goalBudget?.elapsedMs) ||
        !count(goalBudget?.maxRecordedInput) || !count(goalBudget?.maxElapsedMs) ||
        !count(goalBudget?.recoveriesUsed) || !count(goalBudget?.maxRecoveries))) {
      return {reason: 'RECOVERY_GOAL_BUDGET_UNAVAILABLE'};
    }
    if (goalBound && (goalBudget.recordedInput >= goalBudget.maxRecordedInput ||
        goalBudget.elapsedMs >= goalBudget.maxElapsedMs ||
        goalBudget.recoveriesUsed >= goalBudget.maxRecoveries)) {
      return {reason: 'RECOVERY_GOAL_BUDGET_EXHAUSTED'};
    }
    const approved = task.owned_budget;
    if (approved && (
      recordedInput + approved.recorded_input_before_round >= approved.max_recorded_input ||
      now() - approved.started_at_ms >= approved.max_elapsed_ms ||
      record.priorRecoveries + approved.recoveries_before_round >= approved.max_recoveries
    )) return {reason: 'RECOVERY_GOAL_BUDGET_EXHAUSTED'};

    const actualElapsed = Math.max(now() - task.started, elapsedMs);
    const gate = evaluateLayeredRecovery({
      layer: 'SESSION_RECOVERY',
      recoveriesUsed: record.priorRecoveries,
      elapsedMs: actualElapsed,
      recordedInput,
      maxRecordedInput: checkpoint.maxRecordedInput,
      progressedSinceLastRecovery: record.priorProgress < task.progress,
      policy: {...policy, max_recovery_elapsed_ms: Math.min(
        checkpoint.maxElapsedMs, policy.max_recovery_elapsed_ms ?? 1800000)},
    });
    if (!gate.allowed) return {reason: gate.code};
    return {task, checkpoint, inspection, recordedInput, elapsedMs: actualElapsed};
  }

  async function submit(record, checkpoint) {
    // Fence the previous writer before reassigning ownership. Cross-process
    // ledger CAS also prevents submission after an operator changed the plan.
    const options = {oldSession: record.oldSession, newSession: record.newSession,
      role: record.ownerRole, planVersion: record.planVersion, recoveryId: record.recoveryId};
    await update(record, 'SUBMITTING');
    taskLedger.moveOwner(record.taskId, options);
    try {
      await host.submit({...bridgeRequest(record), checkpoint, recordedInput: record.recordedInput,
        elapsedMs: record.elapsedMs});
    } catch {
      return await confirmation(record);
    }
    await update(record, 'SUBMITTED');
    return await confirmation(record);
  }

  async function advance(record) {
    let checked;
    try {
      checked = await validRestart(record);
    } catch {
      return await block(record, 'RECOVERY_BOUNDARY_UNAVAILABLE');
    }
    if (checked.reason) return await block(record, checked.reason);
    const {inspection, checkpoint, recordedInput, elapsedMs, task} = checked;
    if (record.phase === 'CREATED' && inspection.resumable !== record.resumable) {
      return await block(record, 'RECOVERY_SESSION_CHANGED');
    }
    if (record.phase === 'REQUESTED') {
      // Record the write attempt before a fence, create, or submit can land.
      await update(record, 'CREATING', {recordedInput, elapsedMs, progress: task.progress,
        inspectionEvidenceId: inspection.evidenceId, resumable: inspection.resumable});
      taskLedger.fenceForRecovery(record.taskId, {
        oldSession: record.oldSession, role: record.ownerRole,
        planVersion: record.planVersion, recoveryId: record.recoveryId,
      });
      if (inspection.resumable) {
        await update(record, 'CREATED', {newSession: record.oldSession});
      } else {
        try {
          const created = await host.create(bridgeRequest(record));
          if (!verifiedReceipt(created, record, created?.session) || !safeID(created.session) ||
              record.sessions.includes(created.session) || created.idle !== true) {
            return audit(record, 'RECOVERY_CREATE_UNCERTAIN');
          }
          await update(record, 'CREATED', {newSession: created.session, createEvidenceId: created.evidenceId});
        } catch {
          return audit(record, 'RECOVERY_CREATE_UNCERTAIN');
        }
      }
      // Creation is an async boundary. Recheck the old writers, evidence,
      // owner, ACL result and budget before granting the new write scope.
      return await advance(record);
    }
    if (record.phase === 'CREATED') return await submit(record, checkpoint);
    return audit(record);
  }

  async function inspectOperation(record) {
    if (record.phase === 'CREATING') {
      if (record.resumable) return audit(record, 'RECOVERY_CREATE_UNCERTAIN');
      let created;
      try {
        created = await host.created(bridgeRequest(record));
      } catch {
        return audit(record, 'RECOVERY_CREATE_UNCERTAIN');
      }
      if (verifiedReceipt(created, record, created?.session) && safeID(created.session) &&
          !record.sessions.includes(created.session) && created.idle === true) {
        await update(record, 'CREATED', {newSession: created.session, createEvidenceId: created.evidenceId});
        return audit(record, 'RECOVERY_CREATE_RECONCILED');
      }
      return audit(record, 'RECOVERY_CREATE_UNCERTAIN');
    }
    if (['SUBMITTING', 'SUBMITTED', 'STARTED'].includes(record.phase)) return await confirmation(record);
    return audit(record);
  }

  async function enqueue(task, session, history, {category, actualAttempts}) {
    const attempted = history.filter(entry => entry.inspectionEvidenceId);
    const record = {
      version: 2, recoveryId: randomUUID(), taskId: task.task_id, goalId: task.goal_id ?? null,
      planVersion: task.plan_version, ownerRole: task.owner_role, oldSession: session,
      parentSession: task.delegated_by ?? null,
      newSession: null, sessions: [...new Set([...(task.owner_sessions ?? []), session])],
      requestedAt: now(), category: safeID(category) ? category : null,
      actualAttempts: count(actualAttempts) ? actualAttempts : null,
      priorRecoveries: attempted.length,
      priorProgress: attempted.at(-1)?.progress ?? 0,
    };
    await update(record, available ? 'REQUESTED' : 'UNAVAILABLE');
    taskLedger.fenceForRecovery(task.task_id, {oldSession: session, role: task.owner_role,
      planVersion: task.plan_version, recoveryId: record.recoveryId});
    return record;
  }

  async function request({session, category, actualAttempts}) {
    if (!safeID(session)) return [{code: 'RECOVERY_IDENTITY_UNAVAILABLE'}];
    if (!taskLedger) return [{code: 'RECOVERY_UNAVAILABLE', oldSession: session}];
    let owner;
    try {
      owner = currentOwner(taskLedger, session);
    } catch {
      return [{code: 'RECOVERY_STATE_UNAVAILABLE', oldSession: session}];
    }
    if (!owner) return [{code: available ? 'RECOVERY_OWNER_UNAVAILABLE' : 'RECOVERY_UNAVAILABLE',
      oldSession: session}];
    return await access(owner.task_id, async all => {
      const task = currentOwner(taskLedger, session);
      if (task?.task_id !== owner.task_id) return [{code: 'RECOVERY_OWNER_CHANGED', oldSession: session}];
      const history = all.filter(entry => entry.taskId === task.task_id);
      const prior = history.at(-1);
      if (prior?.phase === 'STARTED' && prior.newSession === session) {
        await update(prior, prior.phase, {retryExhausted: {
          category: safeID(category) ? category : null,
          actualAttempts: count(actualAttempts) ? actualAttempts : null,
        }});
        return [audit(prior, 'RECOVERY_AWAITING_REPLACEMENT_TERMINATION')];
      }
      if (prior && pending.has(prior.phase)) return [audit(prior, 'RECOVERY_ALREADY_PENDING')];
      if (prior && prior.phase === 'BLOCKED' && prior.planVersion === task.plan_version) {
        return [audit(prior, prior.blockedReason)];
      }
      if (prior?.phase === 'UNAVAILABLE' && prior.oldSession === session &&
          prior.planVersion === task.plan_version) {
        if (available) await update(prior, 'REQUESTED');
        return [audit(prior, available ? 'RECOVERY_REQUESTED' : 'RECOVERY_UNAVAILABLE')];
      }
      const record = await enqueue(task, session, history, {category, actualAttempts});
      return [audit(record, available ? 'RECOVERY_REQUESTED' : 'RECOVERY_UNAVAILABLE')];
    });
  }

  async function terminal({session, eventId}) {
    if (!safeID(session) || !safeID(eventId)) return [{code: 'RECOVERY_IDENTITY_UNAVAILABLE'}];
    if (!available) return [];
    return await visit(session, async all => {
      const results = [];
      for (const record of all) {
        if (record.newSession === session && ['SUBMITTING', 'SUBMITTED', 'STARTED'].includes(record.phase)) {
          results.push(await confirmation(record));
          if (record.phase === 'FAILED' && record.retryExhausted) {
            const task = currentOwner(taskLedger, session);
            const history = all.filter(entry => entry.taskId === record.taskId);
            if (task && history.at(-1) === record && task.plan_version === record.planVersion) {
              const next = await enqueue(task, session, history, record.retryExhausted);
              await update(next, next.phase, {terminalEvidenceId: eventId});
              results.push(await advance(next));
            }
          }
          continue;
        }
        if (record.oldSession !== session || !['REQUESTED', 'CREATING', 'CREATED'].includes(record.phase)) continue;
        if (record.phase === 'REQUESTED') {
          taskLedger.fenceForRecovery(record.taskId, {oldSession: record.oldSession,
            role: record.ownerRole, planVersion: record.planVersion, recoveryId: record.recoveryId});
          await update(record, record.phase, {terminalEvidenceId: eventId});
        }
        if (record.phase === 'CREATING') {
          const inspected = await inspectOperation(record);
          if (record.phase !== 'CREATED') {
            results.push(inspected);
            continue;
          }
        }
        results.push(await advance(record));
      }
      return results;
    });
  }

  async function reconcile({session = null} = {}) {
    if (!available) return [];
    return await visit(session, async all => {
      const results = [];
      for (const record of all) {
        if (session && ![record.oldSession, record.newSession].includes(session)) continue;
        if (['CREATING', 'SUBMITTING', 'SUBMITTED', 'STARTED'].includes(record.phase)) {
          results.push(await inspectOperation(record));
        }
        if (record.phase === 'CREATED' && record.terminalEvidenceId) {
          results.push(await advance(record));
        }
      }
      return results;
    });
  }

  return {available, request, terminal, reconcile};
}
