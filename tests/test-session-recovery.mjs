import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {mkdtempSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {test} from 'node:test';
import {createRecoveryExecutor} from '../.opencode/plugins/thinktank-runtime/recovery-executor.mjs';

const digest = data => createHash('sha256').update(data).digest('hex');
const receipt = (request, session, extra = {}) => ({
  session, recoveryId: request.recoveryId, taskId: request.taskId,
  ownerRole: request.ownerRole, planVersion: request.planVersion,
  evidenceId: 'verified-bridge-evidence', ...extra,
});

function fixture(t) {
  const temp = mkdtempSync(join(tmpdir(), 'thinktank-session-recovery-'));
  t.after(() => rmSync(temp, {recursive: true, force: true}));
  const workspace = join(temp, 'workspace');
  const directory = join(temp, 'runtime');
  mkdirSync(workspace);
  mkdirSync(directory, {mode: 0o700});
  writeFileSync(join(workspace, 'checkpoint.txt'), 'frozen output');
  const state = {sessions: {}, tasks: {}};
  function own(taskId, session) {
    state.sessions[session] = {task_id: taskId};
    const task = state.tasks[taskId] = {
      task_id: taskId, owner_role: 'builder', owner_session: session, owner_sessions: [session],
      goal_id: 'g1', plan_version: 3, started: 1, progress: 1, rejections: 2,
      total_rejections: 4, bytes: 4, attempts: 4,
    };
    return task;
  }
  const ledger = {
    status: () => state,
    fenceForRecovery(taskId, opts) {
      const task = state.tasks[taskId];
      assert.equal(task.owner_session, opts.oldSession);
      assert.equal(task.plan_version, opts.planVersion);
      assert.equal(task.owner_role, opts.role);
      task.fence = opts.recoveryId;
    },
    moveOwner(taskId, opts) {
      const task = state.tasks[taskId];
      assert.equal(task.fence, opts.recoveryId);
      assert.equal(task.owner_session, opts.oldSession);
      assert.equal(task.plan_version, opts.planVersion);
      assert.equal(task.owner_role, opts.role);
      task.owner_session = opts.newSession;
      task.owner_sessions = [...new Set([...task.owner_sessions, opts.newSession])];
      state.sessions[opts.newSession] = {task_id: taskId};
      task.fence = null;
    },
  };
  const calls = [];
  const host = {
    async inspect(request) {
      calls.push(['inspect', request.oldSession]);
      return receipt(request, request.oldSession, {
        terminal: true, writersStopped: true, resumable: false, recordedInput: 50, elapsedMs: 69,
        goalBudget: {recordedInput: 60, elapsedMs: 70, maxRecordedInput: 500,
          maxElapsedMs: 800, recoveriesUsed: 0, maxRecoveries: 2},
        checkpoint: {
          taskId: request.taskId, goalId: request.goalId, oldSession: request.oldSession,
          planVersion: request.planVersion, ownerRole: request.ownerRole, goal: 'frozen goal',
          acceptance: 'trusted oracle', next: 'remaining section', model: 'fixture/model',
          maxRecordedInput: 500, maxElapsedMs: 200,
          files: {'checkpoint.txt': digest('frozen output')},
        },
      });
    },
    async create(request) {
      calls.push(['create', request.oldSession]);
      return receipt(request, request.oldSession + '-new', {idle: true});
    },
    async created() { return null; },
    async submit(request) {
      assert.equal(state.tasks[request.taskId].owner_session, request.newSession);
      assert.equal(request.recordedInput, 50);
      assert.equal(request.checkpoint.next, 'remaining section');
      calls.push(['submit', request.newSession]);
    },
    async confirm(request) {
      return receipt(request, request.newSession, {state: 'STARTED'});
    },
  };
  const executor = (adapter = host, ledgerOverride = ledger) => createRecoveryExecutor({
    directory, workspace, taskLedger: ledgerOverride, adapter, now: () => 70,
  });
  const inspectRecord = () => readdirSync(join(directory, 'session-recoveries'))
    .filter(f => f.endsWith('.json')).map(f => JSON.parse(
      readFileSync(join(directory, 'session-recoveries', f), 'utf8')));
  return {workspace, directory, host, calls, ledger, executor, own, inspectRecord};
}

const request = {session: 'old', category: 'provider', actualAttempts: 7};
const terminal = {session: 'old', eventId: 'host-failed'};

test('missing bridge explicitly persists unavailable and never submits', async t => {
  const f = fixture(t);
  f.own('task-1', 'old');
  const r = f.executor(null);
  assert.equal(r.available, false);
  assert.equal((await r.request(request))[0].code, 'RECOVERY_UNAVAILABLE');
  assert.equal(f.inspectRecord()[0].phase, 'UNAVAILABLE');
  assert.deepEqual(await r.terminal(terminal), []);
  assert.deepEqual(f.calls, []);
});

test('known terminal, checkpoint and writer gate produce correlated same-role continuation', async t => {
  const f = fixture(t);
  const task = f.own('task-1', 'old');
  const r = f.executor();
  assert.equal((await r.request(request))[0].code, 'RECOVERY_REQUESTED');
  assert.deepEqual(await r.reconcile(), []);
  assert.deepEqual(f.calls, []);
  assert.equal((await r.terminal(terminal))[0].phase, 'STARTED');
  assert.deepEqual(f.calls, [['inspect', 'old'], ['create', 'old'], ['inspect', 'old'], ['submit', 'old-new']]);
  assert.deepEqual([task.owner_role, task.owner_session, task.task_id, task.plan_version,
    task.rejections, task.total_rejections, task.attempts, task.bytes], ['builder', 'old-new', 'task-1', 3, 2, 4, 4, 4]);
  assert.equal(f.inspectRecord()[0].confirmation.session, 'old-new');
  f.host.confirm = async request => receipt(request, request.newSession, {state: 'SUCCEEDED'});
  assert.equal((await r.reconcile({session: 'old-new'}))[0].phase, 'SUCCEEDED');
});

test('usable old session continues in place and acknowledgement alone stays submitted', async t => {
  const f = fixture(t);
  f.own('task-1', 'old');
  const inspect = f.host.inspect;
  f.host.inspect = async req => ({...await inspect(req), resumable: true});
  f.host.confirm = async () => null;
  const r = f.executor();
  await r.request(request);
  const [audit] = await r.terminal(terminal);
  assert.equal(audit.phase, 'SUBMITTED');
  assert.equal(audit.code, 'RECOVERY_CONFIRMATION_PENDING');
  assert.equal(f.inspectRecord()[0].confirmation, undefined);
  assert.deepEqual(f.calls.map(([kind]) => kind), ['inspect', 'inspect', 'submit']);
});

test('create and submit transport losses reconcile exact receipts without dispatch replay', async t => {
  const f = fixture(t);
  f.own('task-1', 'old');
  let created;
  f.host.create = async req => {
    f.calls.push(['create', req.oldSession]);
    created = receipt(req, 'replacement', {idle: true});
    throw Error('simulated lost create response');
  };
  f.host.created = async () => created;
  let submitted;
  f.host.submit = async req => {
    f.calls.push(['submit', req.newSession]);
    submitted = receipt(req, req.newSession, {state: 'STARTED'});
    throw Error('simulated lost submit response');
  };
  f.host.confirm = async () => null;
  let r = f.executor();
  await r.request(request);
  assert.equal((await r.terminal(terminal))[0].phase, 'CREATING');
  r = f.executor();
  const outcomes = await r.reconcile();
  assert.deepEqual(outcomes.map(x => x.phase), ['CREATED', 'SUBMITTING']);
  assert.equal((await r.terminal(terminal)).length, 0);
  f.host.confirm = async () => ({...submitted, recoveryId: 'unrelated-correlation'});
  assert.equal((await r.reconcile())[0].phase, 'SUBMITTING');
  f.host.confirm = async () => submitted;
  assert.equal((await r.reconcile())[0].phase, 'STARTED');
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
  assert.equal(f.calls.filter(([kind]) => kind === 'submit').length, 1);
});

test('uncertain writer, changed checkpoint and unknown cumulative usage block writes', async t => {
  for (const [edit, code] of [
    [{writersStopped: false}, 'RECOVERY_WRITER_UNCERTAIN'],
    [{recordedInput: null}, 'RECOVERY_BUDGET_UNAVAILABLE'],
    [{checkpointChanged: true}, 'RECOVERY_CHECKPOINT_CHANGED'],
    [{goalBudget: null}, 'RECOVERY_GOAL_BUDGET_UNAVAILABLE'],
  ]) {
    const f = fixture(t);
    f.own('task-1', 'old');
    if (edit.checkpointChanged) writeFileSync(join(f.workspace, 'checkpoint.txt'), 'modified');
    const inspect = f.host.inspect;
    f.host.inspect = async req => ({...await inspect(req), ...edit});
    const r = f.executor();
    await r.request(request);
    const [audit] = await r.terminal(terminal);
    assert.equal(audit.phase, 'BLOCKED');
    assert.equal(audit.code, code);
    assert.deepEqual(f.calls.map(([kind]) => kind), ['inspect']);
  }
});

test('trusted Goal cap and retry-without-progress stop before another create', async t => {
  const f = fixture(t);
  const task = f.own('task-1', 'old');
  task.owned_budget = {started_at_ms: 1, max_elapsed_ms: 100, max_recorded_input: 55,
    max_recoveries: 2, recorded_input_before_round: 10, recoveries_before_round: 0};
  const blocked = f.executor();
  await blocked.request(request);
  assert.equal((await blocked.terminal(terminal))[0].code, 'RECOVERY_GOAL_BUDGET_EXHAUSTED');

  const second = fixture(t);
  second.own('task-1', 'old');
  const r = second.executor();
  await r.request(request);
  assert.equal((await r.terminal(terminal))[0].phase, 'STARTED');
  second.host.confirm = async req => receipt(req, req.newSession, {state: 'FAILED'});
  await r.request({...request, session: 'old-new'});
  const outcomes = await r.terminal({session: 'old-new', eventId: 'second-failure'});
  assert.deepEqual(outcomes.map(x => x.phase), ['FAILED', 'BLOCKED']);
  assert.equal(outcomes[1].code, 'RECOVERY_NO_PROGRESS');
  assert.equal(second.calls.filter(([kind]) => kind === 'create').length, 1);
});

test('slow recovery in another task does not pause issuance or recovery', async t => {
  const f = fixture(t);
  f.own('task-1', 'old');
  f.own('task-2', 'independent');
  let release;
  const oldWait = new Promise(resolve => {release = resolve;});
  const inspect = f.host.inspect;
  let entered;
  const running = new Promise(resolve => {entered = resolve;});
  f.host.inspect = async req => {
    if (req.oldSession === 'old') {
      entered();
      await oldWait;
    }
    return await inspect(req);
  };
  const r = f.executor();
  await r.request(request);
  const old = r.terminal(terminal);
  await running;
  try {
    assert.equal((await r.request({...request, session: 'independent'}))[0].phase, 'REQUESTED');
    assert.equal((await r.terminal({session: 'independent', eventId: 'other-failure'}))[0].phase, 'STARTED');
  } finally {
    release();
    await old;
  }
});

test('default runtime registers configured bridge and waits for correlated execution evidence', async t => {
  const {setupRuntime, privateDir} = await import('../.opencode/plugins/thinktank-runtime/runtime.mjs');
  const {ledger} = await import('../.opencode/plugins/thinktank-runtime/task-guard.mjs');
  const temp = mkdtempSync(join(tmpdir(), 'thinktank-runtime-bridge-'));
  t.after(() => rmSync(temp, {recursive: true, force: true}));
  const workspace = join(temp, 'workspace');
  mkdirSync(workspace);
  writeFileSync(join(workspace, 'checkpoint.txt'), 'frozen output');
  const runtimeDir = privateDir(workspace);
  const tasks = ledger(runtimeDir);
  const initial = tasks.declareOwner('test-build', {
    parentSession: 'chief-1', role: 'builder', dispatchId: 'dispatch-1',
  });
  tasks.bindOwner('test-build', {
    parentSession: 'chief-1', session: 'build-1', role: 'builder', dispatchId: 'dispatch-1',
  });
  const script = join(temp, 'host-bridge.py');
  const config = join(temp, 'recovery-config.json');
  const operations = join(temp, 'operations.txt');
  writeFileSync(script, `
import json
import sys

req = json.loads(sys.stdin.readline())
with open(${JSON.stringify(operations)}, 'a', encoding='utf-8') as out:
    print(req['operation'], file=out)
response = {key: req[key] for key in ('recoveryId', 'taskId', 'planVersion', 'ownerRole')}
response['evidenceId'] = 'synthetic-bridge-event'
if req['operation'] == 'inspect':
    checkpoint = {key: req[key] for key in ('taskId', 'goalId', 'oldSession', 'planVersion', 'ownerRole')}
    checkpoint.update(next='remaining work', goal='approved goal', acceptance='approved oracle',
                      model='fixture/sample', maxRecordedInput=500, maxElapsedMs=5000,
                      files={'checkpoint.txt': '${digest('frozen output')}'})
    response.update(session=req['oldSession'], terminal=True, writersStopped=True,
                    resumable=False, recordedInput=10, elapsedMs=5, checkpoint=checkpoint)
elif req['operation'] == 'create':
    response.update(session='build-2', idle=True)
elif req['operation'] == 'submit':
    assert req['newSession'] == 'build-2' and req['checkpoint']['next'] == 'remaining work'
elif req['operation'] == 'confirm':
    response.update(session='build-2', state='STARTED')
else:
    raise ValueError('unexpected operation')
print(json.dumps(response))
`);
  writeFileSync(config, JSON.stringify({version: 2, workspace, host_contract_verified: true,
    adapter_argv: ['/usr/bin/env', 'python3', '-B', script]}), {mode: 0o600});
  const previous = process.env.THINKTANK_RECOVERY_CONFIG;
  process.env.THINKTANK_RECOVERY_CONFIG = config;
  t.after(() => {
    if (previous === undefined) delete process.env.THINKTANK_RECOVERY_CONFIG;
    else process.env.THINKTANK_RECOVERY_CONFIG = previous;
  });

  const hooks = {};
  const hook = async (name, callback) => {
    hooks[name] = callback;
    return {dispose: async () => {}};
  };
  let sendTerminal;
  const terminalEvent = new Promise(resolve => {sendTerminal = resolve;});
  const ctx = {
    app: {version: '2.5.0'}, location: {directory: workspace}, tool: {hook}, session: {hook},
    event: {async *subscribe() {
      yield await terminalEvent;
    }},
  };
  let succeeded;
  const started = new Promise(resolve => {succeeded = resolve;});
  const events = [];
  const cleanup = await setupRuntime(ctx, {
    mode: 'enforce', taskMode: 'enforce', strictOrchestration: true, now: () => initial.started + 5,
    report(event) {
      events.push(event);
      if (event.kind === 'recovery_evidence' && event.phase === 'STARTED') succeeded(event);
    },
  });
  try {
    const retry = {sessionID: 'build-1', attempt: 6, error: {status: 503}, decision: {retry: true}};
    await hooks.retry(retry);
    assert.equal(retry.decision.retry, false);
    assert(events.some(e => e.code === 'RECOVERY_REQUESTED'));
    assert(!events.some(e => e.phase === 'STARTED'));
    sendTerminal({type: 'session.execution.failed', id: 'execution-failed-1', data: {sessionID: 'build-1'}});
    let timeout;
    const timeoutError = new Promise((_, reject) => {
      timeout = setTimeout(() => reject(Error('no correlated runtime evidence: ' + JSON.stringify(events))), 4_000);
    });
    try {
      assert.equal((await Promise.race([started, timeoutError])).newSession, 'build-2');
    } finally {
      clearTimeout(timeout);
    }
    assert(!events.some(e => e.code === 'RECOVERY_LOCKED'), 'must never hit RECOVERY_LOCKED self-race: ' + JSON.stringify(events));
    assert.equal(tasks.status('test-build').owner_session, 'build-2');
    assert.deepEqual(readFileSync(operations, 'utf8').trim().split('\n'),
      ['inspect', 'create', 'inspect', 'submit', 'confirm']);
  } finally {
    sendTerminal(null);
    await cleanup();
  }
});
