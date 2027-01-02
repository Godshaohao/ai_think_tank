// Thin Runtime V2 <-> tt_coord bridge client (P2: §5.1-5.3 / v1.5 Batch G-I).
// Calls the single Python `tools/tt coord` domain API (never writes SQLite directly from Node).
import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, mkdtempSync, realpathSync, rmSync, statSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));

// Resolve `tools/tt` cleanly across both project-repo layout (`.opencode/plugins/thinktank-runtime/` -> `../../../tools/tt`)
// and global OpenCode config layout (`~/.config/opencode/plugins/thinktank-runtime/` -> `../../tools/tt`),
// including symlinked plugin directories and explicit `TT_BIN`/`THINKTANK_TT_BIN` overrides.
export function resolveDefaultTtPath(hereDir = HERE, env = process.env) {
  const envBin = env?.TT_BIN || env?.THINKTANK_TT_BIN;
  if (typeof envBin === 'string' && envBin.trim() && existsSync(envBin.trim())) {
    return envBin.trim();
  }
  const bases = [hereDir];
  try {
    const real = realpathSync(hereDir);
    if (real !== hereDir) bases.push(real);
  } catch { /* ignore */ }
  for (const base of bases) {
    const repoCandidate = join(base, '..', '..', '..', 'tools', 'tt');
    if (existsSync(repoCandidate)) return repoCandidate;
    const globalCandidate = join(base, '..', '..', 'tools', 'tt');
    if (existsSync(globalCandidate)) return globalCandidate;
  }
  return join(hereDir, '..', '..', '..', 'tools', 'tt');
}

// Strip host `PYTHONHOME` so spawning e.g. `/usr/bin/python3.12` never crashes when the host
// shell exports a mismatched `PYTHONHOME` (e.g. EDA `python-3.11.10`).
export function cleanPythonEnv(extra = {}, baseEnv = process.env) {
  const childEnv = {...baseEnv, ...extra};
  delete childEnv.PYTHONHOME;
  return childEnv;
}

const DEFAULT_TT = resolveDefaultTtPath(HERE);

export function resolveGitWorktreeIdLocal(workspaceRoot) {
  try {
    const cleanEnv = {};
    for (const [k, v] of Object.entries(process.env)) {
      if (!k.startsWith('GIT_')) cleanEnv[k] = v;
    }
    cleanEnv.GIT_OPTIONAL_LOCKS = '0';
    cleanEnv.LC_ALL = 'C';
    const gitDirRaw = execFileSync(
      'git', ['-C', workspaceRoot, 'rev-parse', '--path-format=absolute', '--git-dir'],
      {env: cleanEnv, encoding: 'utf8', timeout: 3000, stdio: ['ignore', 'pipe', 'pipe']},
    ).trim();
    if (!gitDirRaw) return null;
    const gitDirCanon = realpathSync(gitDirRaw);
    const st = statSync(gitDirCanon);
    // Exact same canonical digest formula as tools/tt_coord/store.py `git_worktree_info`!
    const payload = JSON.stringify([gitDirCanon, Number(st.dev), Number(st.ino)]);
    const hex = createHash('sha256').update(payload, 'utf8').digest('hex');
    return `wt-${hex.slice(0, 12)}`;
  } catch {
    return null;
  }
}

export function createCoordClient({
  coordHome = process.env.TT_COORD_HOME ?? null,
  projectId = process.env.TT_COORD_PROJECT ?? null,
  ttPath = resolveDefaultTtPath(HERE),
  pythonBin = process.env.PYTHON3 ?? 'python3',
  timeoutMs = 2500,
  hostInstanceId = null,
} = {}) {
  const enabled = Boolean(coordHome && projectId && existsSync(ttPath));
  const registeredSessions = new Map();
  const registeredEventSources = new Map();
  const registeredDispatchSources = new Map();
  const latenciesMs = [];
  let totalCalls = 0;
  let totalMs = 0;

  function invoke(args, {mutate = false} = {}) {
    if (!enabled) {
      return {status: 'DISABLED', enabled: false};
    }
    const t0 = performance.now();
    try {
      const stdout = execFileSync(pythonBin, ['-B', ttPath, 'coord', ...args], {
        env: cleanPythonEnv({TT_COORD_HOME: coordHome}),
        encoding: 'utf8',
        timeout: timeoutMs,
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      const ms = performance.now() - t0;
      totalCalls += 1;
      totalMs += ms;
      latenciesMs.push(ms);
      if (latenciesMs.length > 200) latenciesMs.shift();
      return JSON.parse(stdout);
    } catch (err) {
      const ms = performance.now() - t0;
      totalCalls += 1;
      totalMs += ms;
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
    ttPath,
    cliStats() {
      return {totalCalls, totalMs: Number(totalMs.toFixed(2))};
    },

    resolveWorktreeId(workspaceRoot) {
      if (!workspaceRoot) return null;
      const canon = realpathSync(workspaceRoot);
      if (enabled) {
        const ps = invoke(['project', 'status', '--project', projectId], {mutate: false});
        if (ps?.status === 'OK' && Array.isArray(ps.worktrees)) {
          const match = ps.worktrees.find(w => w?.canonical_root === canon);
          if (match?.worktree_id) return match.worktree_id;
        }
      }
      return resolveGitWorktreeIdLocal(canon);
    },

    lookupAgent(sessionId) {
      if (!enabled || !sessionId) return null;
      const res = invoke(['agent', 'list', '--project', projectId], {mutate: false});
      if (res?.status !== 'OK' || !Array.isArray(res.agents)) return null;
      return res.agents.find(a => a?.agent_instance_id === String(sessionId)) ?? null;
    },

    registerSession(sessionId, role = 'UNKNOWN', {
      mode = 'execution', worktreeId = null, model = null, status = 'IDLE',
      roleRevision = null, roleStatus = null, roleProvenance = null, sourceNamespace = null, memberId = null,
    } = {}) {
      if (!enabled || !sessionId) return {status: 'DISABLED'};
      const effRole = (typeof role === 'string' && role.trim()) ? role.trim() : 'UNKNOWN';
      const prev = registeredSessions.get(sessionId);
      // Allow re-registration if previous attempt failed (not cached) or role/revision/status/worktree/model changed!
      if (prev && prev.role === effRole && prev.mode === mode && prev.worktreeId === worktreeId
          && prev.model === model && prev.roleRevision === roleRevision && prev.roleStatus === roleStatus
          && prev.sourceNamespace === sourceNamespace) {
        return {status: 'ALREADY_REGISTERED', sessionId};
      }
      const args = [
        'agent', 'register', '--project', projectId,
        '--instance-id', String(sessionId),
        '--role', effRole,
        '--mode', String(mode || 'execution'),
        '--status', String(status || 'IDLE'),
      ];
      if (hostInstanceId) args.push('--host-instance-id', String(hostInstanceId));
      if (worktreeId) args.push('--worktree-id', String(worktreeId));
      if (model) args.push('--model', String(model));
      if (Number.isInteger(roleRevision)) args.push('--role-revision', String(roleRevision));
      if (roleStatus) args.push('--role-status', String(roleStatus));
      if (roleProvenance && typeof roleProvenance === 'object') {
        args.push('--role-provenance', JSON.stringify(roleProvenance));
      }
      if (sourceNamespace) args.push('--source-namespace', String(sourceNamespace));
      if (memberId) args.push('--member-id', String(memberId));
      const res = invoke(args, {mutate: false});
      if (res.status === 'REGISTERED' && !res.failed) {
        const syncedRev = Number.isInteger(res?.agent?.role_revision) ? res.agent.role_revision : roleRevision;
        const syncedStatus = res?.agent?.role_status ?? roleStatus;
        registeredSessions.set(sessionId, {
          role: effRole, mode, worktreeId, model,
          roleRevision: syncedRev, roleStatus: syncedStatus, sourceNamespace,
        });
      }
      return res;
    },

    heartbeat(sessionId, {status = 'RUNNING', worktreeId = null, model = null, role = 'UNKNOWN', mode = 'execution'} = {}) {
      if (!enabled || !sessionId) return {status: 'DISABLED'};
      const args = [
        'agent', 'heartbeat', '--project', projectId,
        '--instance-id', String(sessionId),
        '--status', String(status || 'RUNNING'),
      ];
      if (hostInstanceId) args.push('--host-instance-id', String(hostInstanceId));
      if (worktreeId) args.push('--worktree-id', String(worktreeId));
      if (model) args.push('--model', String(model));
      let res = invoke(args, {mutate: false});
      // Recover from missed registration (e.g., DB temporarily unavailable on initial prompt)
      if (res?.failed && /unknown agent_instance_id/i.test(String(res.error ?? ''))) {
        registeredSessions.delete(sessionId);
        const reg = this.registerSession(sessionId, role, {mode, worktreeId, model, status});
        if (reg?.status === 'REGISTERED') {
          res = invoke(args, {mutate: false});
        }
      }
      return res;
    },

    listActiveIntents() {
      if (!enabled) return {ok: false, status: 'DISABLED', intents: null, error: 'coord_disabled'};
      const res = invoke(['coord-task', 'conflicts', '--project', projectId], {mutate: false});
      if (res?.status === 'OK' && !res.failed && Array.isArray(res.active_intents)) {
        return {ok: true, status: 'OK', intents: res.active_intents, conflicts: res.conflicts ?? []};
      }
      return {
        ok: false,
        status: res?.status ?? 'DEGRADED',
        intents: null,
        error: res?.error ?? 'coord_intents_unavailable',
      };
    },

    lookupActiveTaskForSession(sessionId) {
      if (!enabled || !sessionId) return null;
      const res = invoke(['coord-task', 'dag', '--project', projectId], {mutate: false});
      if (res?.status !== 'OK' || !Array.isArray(res.tasks)) return null;
      const activeStates = new Set(['CLAIMED', 'WORKING', 'SUBMITTED', 'VERIFYING']);
      const matches = res.tasks.filter(t => t && t.owner_session === sessionId && activeStates.has(t.state));
      return matches.length === 1 ? matches[0] : null;
    },

    registerCoordTask({taskId, goalId = null, worktreeId = null, writePaths = [], planVersion = 1} = {}) {
      if (!enabled || !taskId) return {status: 'DISABLED'};
      const args = ['coord-task', 'register', '--project', projectId, '--task', String(taskId), '--plan-version', String(planVersion)];
      if (goalId) args.push('--goal', String(goalId));
      if (worktreeId) args.push('--worktree-id', String(worktreeId));
      for (const wp of writePaths || []) args.push('--write-path', String(wp));
      return invoke(args, {mutate: true});
    },

    claimCoordTask({taskId, ownerAgent, ownerSession, worktreeId = null, writePaths = null, leaseSeconds = 600} = {}) {
      if (!enabled || !taskId || !ownerAgent || !ownerSession) return {status: 'DISABLED'};
      const args = [
        'coord-task', 'claim', '--project', projectId, '--task', String(taskId),
        '--owner-agent', String(ownerAgent), '--owner-session', String(ownerSession),
        '--lease-seconds', String(leaseSeconds),
      ];
      if (worktreeId) args.push('--worktree-id', String(worktreeId));
      if (Array.isArray(writePaths)) {
        for (const wp of writePaths) args.push('--write-path', String(wp));
      }
      return invoke(args, {mutate: true});
    },

    transferCoordTaskOwner({taskId, fromSession, ownerEpoch, ownerAgent, ownerSession, writePaths = null} = {}) {
      if (!enabled || !taskId || !fromSession || !ownerAgent || !ownerSession || ownerEpoch == null) {
        return {status: 'DISABLED'};
      }
      const args = [
        'coord-task', 'transfer-owner', '--project', projectId, '--task', String(taskId),
        '--from-session', String(fromSession), '--owner-epoch', String(ownerEpoch),
        '--owner-agent', String(ownerAgent), '--owner-session', String(ownerSession),
      ];
      if (Array.isArray(writePaths)) {
        for (const wp of writePaths) args.push('--write-path', String(wp));
      }
      return invoke(args, {mutate: true});
    },

    transitionCoordTask({taskId, nextState, ownerEpoch, ownerSession, verificationRef = null, candidateRef = null, authorization = null} = {}) {
      if (!enabled || !taskId || !nextState || ownerEpoch == null || !ownerSession) return {status: 'DISABLED'};
      const args = [
        'coord-task', 'transition', '--project', projectId, '--task', String(taskId),
        '--next-state', String(nextState), '--owner-epoch', String(ownerEpoch),
        '--owner-session', String(ownerSession),
      ];
      if (verificationRef) args.push('--verification-ref', String(verificationRef));
      if (candidateRef) args.push('--candidate-ref', String(candidateRef));
      if (authorization) args.push('--authorization', String(authorization));
      return invoke(args, {mutate: true});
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

    ackMessage({messageId, recipient, note = null} = {}) {
      if (!enabled || !messageId || !recipient) return {status: 'DISABLED'};
      const args = ['mail', 'ack', '--project', projectId, '--message-id', String(messageId), '--recipient', String(recipient)];
      if (note) args.push('--note', String(note));
      return invoke(args, {mutate: true});
    },

    respondTaskRequest({messageId, recipient, decision, reason = '', senderRole = 'chief'} = {}) {
      if (!enabled || !messageId || !recipient || !decision) return {status: 'DISABLED'};
      const args = [
        'mail', 'respond', '--project', projectId, '--message-id', String(messageId),
        '--recipient', String(recipient), '--decision', String(decision),
        '--sender-role', String(senderRole || 'chief'), '--reason', String(reason || ''),
      ];
      return invoke(args, {mutate: true});
    },

    promoteReview({reviewId, expectedCandidateRef = null, nowIso = null} = {}) {
      if (!enabled || !reviewId) return {status: 'DISABLED'};
      const args = ['review', 'promote', '--project', projectId, '--review-id', String(reviewId)];
      if (expectedCandidateRef) args.push('--candidate-ref', String(expectedCandidateRef));
      if (nowIso) args.push('--now', String(nowIso));
      return invoke(args, {mutate: true});
    },

    dispatchReview({reviewId, workspace, bridgeManifest, requiredRoles = null, scopeVersion = 1, expectedCandidateRef = null, claimedBy = 'runtime-v2', nowIso = null} = {}) {
      if (!enabled || !reviewId || !workspace || !bridgeManifest) return {status: 'DISABLED'};
      const args = [
        'review', 'dispatch', '--project', projectId, '--review-id', String(reviewId),
        '--workspace', String(workspace), '--bridge-manifest', String(bridgeManifest),
        '--scope-version', String(scopeVersion), '--claimed-by', String(claimedBy),
      ];
      if (Array.isArray(requiredRoles)) {
        for (const r of requiredRoles) args.push('--required-role', String(r));
      }
      if (expectedCandidateRef) args.push('--candidate-ref', String(expectedCandidateRef));
      if (nowIso) args.push('--now', String(nowIso));
      return invoke(args, {mutate: true});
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

    importEvents(sourcePath, {sourceId = null, sourceName = null, worktreeId = null} = {}) {
      if (!enabled || !sourcePath || !existsSync(sourcePath)) return {status: 'DISABLED'};
      let sid = sourceId ?? registeredEventSources.get(sourcePath) ?? null;
      if (!sid) {
        const regArgs = ['register-source', '--project', projectId, '--kind', 'events', '--path', String(sourcePath)];
        if (worktreeId) regArgs.push('--worktree-id', String(worktreeId));
        if (hostInstanceId) regArgs.push('--host-instance-id', String(hostInstanceId));
        const regRes = invoke(regArgs, {mutate: false});
        if (regRes?.source?.source_id) {
          sid = regRes.source.source_id;
          registeredEventSources.set(sourcePath, sid);
        }
      }
      const args = ['import', '--project', projectId, '--kind', 'events', '--source', String(sourcePath)];
      if (sid) args.push('--source-id', String(sid));
      if (sourceName) args.push('--source-name', String(sourceName));
      return invoke(args, {mutate: false});
    },

    importDispatch(sourcePath, {sourceId = null, sourceName = null, worktreeId = null} = {}) {
      if (!enabled || !sourcePath || !existsSync(sourcePath)) return {status: 'DISABLED'};
      let sid = sourceId ?? registeredDispatchSources.get(sourcePath) ?? null;
      if (!sid) {
        const regArgs = ['register-source', '--project', projectId, '--kind', 'dispatch_state', '--path', String(sourcePath)];
        if (worktreeId) regArgs.push('--worktree-id', String(worktreeId));
        if (hostInstanceId) regArgs.push('--host-instance-id', String(hostInstanceId));
        const regRes = invoke(regArgs, {mutate: false});
        if (regRes?.source?.source_id) {
          sid = regRes.source.source_id;
          registeredDispatchSources.set(sourcePath, sid);
        }
      }
      const args = ['import', '--project', projectId, '--kind', 'dispatch', '--source', String(sourcePath)];
      if (sid) args.push('--source-id', String(sid));
      if (sourceName) args.push('--source-name', String(sourceName));
      return invoke(args, {mutate: true});
    },

    captureProposal({
      rawOutput,
      parentSessionId,
      deciderSession,
      dispatchId = null,
      attemptNo = 1,
      callId = null,
      goalId = null,
      taskId = null,
      worktreeId = null,
      scopeLevel = null,
      scopeRef = null,
      candidateRef = null,
      completionStatus = 'COMPLETED',
      rawEvidencePath = null,
      capturedBy = 'runtime_hook',
    } = {}) {
      if (!enabled || !parentSessionId || !deciderSession || typeof rawOutput !== 'string') {
        return {status: 'DISABLED'};
      }
      let tmpDir = null;
      try {
        tmpDir = mkdtempSync(join(tmpdir(), 'tt-prop-'));
        const tmpFile = join(tmpDir, 'proposal.raw.txt');
        writeFileSync(tmpFile, rawOutput, {mode: 0o600, encoding: 'utf8'});
        const args = [
          'proposal', 'capture', '--project', projectId,
          '--raw-output-file', tmpFile,
          '--parent-session', String(parentSessionId),
          '--decider-session', String(deciderSession),
          '--attempt-no', String(attemptNo || 1),
          '--completion-status', String(completionStatus || 'COMPLETED'),
          '--captured-by', String(capturedBy || 'runtime_hook'),
        ];
        if (dispatchId) args.push('--dispatch-id', String(dispatchId));
        if (hostInstanceId) args.push('--host-instance-id', String(hostInstanceId));
        if (callId) args.push('--call-id', String(callId));
        if (goalId) args.push('--goal', String(goalId));
        if (taskId) args.push('--task', String(taskId));
        if (worktreeId) args.push('--worktree-id', String(worktreeId));
        if (scopeLevel) args.push('--scope-level', String(scopeLevel));
        if (scopeRef) args.push('--scope-ref', String(scopeRef));
        if (candidateRef) args.push('--candidate-ref', String(candidateRef));
        if (rawEvidencePath) args.push('--raw-evidence-path', String(rawEvidencePath));
        return invoke(args, {mutate: true});
      } finally {
        if (tmpDir) {
          try { rmSync(tmpDir, {recursive: true, force: true}); } catch {}
        }
      }
    },

    submitProposal({
      proposalId,
      expectedRevision = null,
      submitterSession = null,
      idempotencyKey = null,
      workspace = null,
      authorization = null,
      notifyChiefs = [],
    } = {}) {
      if (!enabled || !proposalId) return {status: 'DISABLED'};
      const args = ['decision-ref', 'submit', '--project', projectId, '--proposal-id', String(proposalId)];
      if (expectedRevision != null) args.push('--expected-revision', String(expectedRevision));
      if (submitterSession) args.push('--submitter-session', String(submitterSession));
      if (idempotencyKey) args.push('--idempotency-key', String(idempotencyKey));
      if (workspace) args.push('--workspace', String(workspace));
      if (authorization) args.push('--authorization', String(authorization));
      for (const ch of (notifyChiefs || [])) args.push('--notify-chief', String(ch));
      return invoke(args, {mutate: true});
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
