import assert from 'node:assert/strict';
import {chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawn} from 'node:child_process';
import {ledger, classifyCommand, TaskGuardStateError} from '../.opencode/plugins/thinktank-runtime/task-guard.mjs';

const modUrl = new URL('../.opencode/plugins/thinktank-runtime/task-guard.mjs', import.meta.url).href;

// 1. Default auto_session: new interactive session short command allowed (no UNBOUND deadlock)
{
  const d = mkdtempSync(join(tmpdir(), 'tt-tg-auto-'));
  try {
    const l = ledger(d); // default unbound_policy = auto_session
    const shortLs = {bytes: 113, allowed: true};
    const r1 = l.check('sess_new', shortLs, {
      enforce: true,
      tool: 'bash',
      args: {command: 'ls -la; echo "---"; find . -maxdepth 2 -iname "*.md" | head -50'},
    });
    assert.equal(r1.blocked, false);
    assert.equal(r1.action, 'CONTINUE');
    assert.equal(r1.task, 'auto_sess_new');
    assert.equal(r1.classification, 'readonly_diagnostic');

    // 2. Out-of-order: child runs tool BEFORE session.created arrives, then session.created enriches goal_id
    l.bind('sess_chief', 'G1_chief', {goalId: 'G1', agent: 'chief'});
    const earlyChild = l.check('sess_b1', {bytes: 500, allowed: true}, {enforce: true, tool: 'write', args: {content: 'ok'}});
    assert.equal(earlyChild.blocked, false);
    assert.equal(earlyChild.task, 'auto_sess_b1');
    const reg = l.registerSession('sess_b1', {parentID: 'sess_chief', agent: 'builder', eventID: 'ev-create-b1'});
    assert.equal(reg.task, 'auto_sess_b1');
    assert.equal(reg.goal_id, 'G1');
    // Duplicate session.created event deduplicated
    assert.equal(l.registerSession('sess_b1', {parentID: 'sess_chief', agent: 'builder', eventID: 'ev-create-b1'}).duplicate, true);
    // Independent Builder B2 gets its own independent Task ID while inheriting G1
    const regB2 = l.registerSession('sess_b2', {parentID: 'sess_chief', agent: 'builder', eventID: 'ev-create-b2'});
    assert.equal(regB2.goal_id, 'G1');
    assert.notEqual(regB2.task, reg.task);
    assert.notEqual(regB2.task, 'G1_chief');
    // Independent Verifier gets its own independent Task ID while inheriting G1
    const regV = l.registerSession('sess_ver', {parentID: 'sess_chief', agent: 'verifier', eventID: 'ev-create-v'});
    assert.equal(regV.goal_id, 'G1');
    assert.notEqual(regV.task, reg.task);

    // 3. Cross-tool 3 rejections on Builder B1: SPLIT -> REVIEW -> REPLAN, unrelated success does NOT reset
    const bad = {bytes: 40000, allowed: false};
    const ok = {bytes: 500, allowed: true};
    assert.equal(l.check('sess_b1', bad, {enforce: true, tool: 'write'}).action, 'SPLIT_REQUIRED');
    const okMid = l.check('sess_b1', ok, {enforce: true, tool: 'edit'});
    assert.equal(okMid.blocked, false);
    assert.equal(okMid.rejections, 1); // unrelated success does NOT clear rejections
    assert.equal(l.check('sess_b1', bad, {enforce: true, tool: 'edit'}).action, 'REVIEW_REQUIRED');

    // Plugin restart preserves rejections and bindings
    const lRestarted = ledger(d);
    const r3 = lRestarted.check('sess_b1', bad, {enforce: true, tool: 'bash', args: {command: 'cat <<EOF\n...\nEOF'}});
    assert.equal(r3.action, 'REPLAN_REQUIRED');
    assert.equal(r3.blocked, true);

    // Paused task blocks further writes (even small ones)...
    const blockedSmallWrite = lRestarted.check('sess_b1', ok, {enforce: true, tool: 'write'});
    assert.equal(blockedSmallWrite.blocked, true);
    assert.equal(blockedSmallWrite.action, 'REPLAN_REQUIRED');
    const blockedMutatingShell = lRestarted.check('sess_b1', ok, {enforce: true, tool: 'bash', args: {command: 'sed -i s/a/b/ x.txt'}});
    assert.equal(blockedMutatingShell.blocked, true);
    assert.equal(blockedMutatingShell.classification, 'possible_inline_write');

    // ...but allows trusted read-only diagnostics on the paused task
    const diagAllowed = lRestarted.check('sess_b1', ok, {enforce: true, tool: 'bash', args: {command: 'git status && ls -la docs 2>/dev/null'}});
    assert.equal(diagAllowed.blocked, false);
    assert.equal(diagAllowed.action, 'REPLAN_REQUIRED_READONLY_ALLOWED');

    // Independent Builder B2, Chief, and Verifier are NOT blocked by B1's REPLAN_REQUIRED
    assert.equal(lRestarted.check('sess_b2', ok, {enforce: true, tool: 'write'}).blocked, false);
    assert.equal(lRestarted.check('sess_chief', ok, {enforce: true, tool: 'bash', args: {command: 'ls -la'}}).blocked, false);
    assert.equal(lRestarted.check('sess_ver', ok, {enforce: true, tool: 'bash', args: {command: 'python3 --version'}}).blocked, false);

    // Trusted approval increments plan and resumes B1; invalid plan version rejected
    assert.throws(() => lRestarted.approve('auto_sess_b1', 1, 'bad plan'));
    assert.throws(() => lRestarted.approve('auto_sess_b1', 2, '   '));
    lRestarted.approve('auto_sess_b1', 2, 'Chief approved split plan v2');
    assert.equal(lRestarted.check('sess_b1', ok, {enforce: true, tool: 'write'}).blocked, false);
    lRestarted.progress('auto_sess_b1', 'unit tests passed');
    assert.equal(lRestarted.status('auto_sess_b1').progress, 1);
  } finally {
    rmSync(d, {recursive: true, force: true});
  }
}

// 4. Same logical task recovery across sessions + observe/enforce separation
{
  const d = mkdtempSync(join(tmpdir(), 'tt-tg-resume-'));
  try {
    const l = ledger(d, {unbound_policy: 'reject', review_after: 2, stop_after: 3});
    const ok = {bytes: 200, allowed: true};
    const bad = {bytes: 40000, allowed: false};

    // Strict reject mode blocks unbound sessions with explicit UNBOUND code
    const u = l.check('unbound_sess', ok, {enforce: true, tool: 'bash', args: {command: 'ls'}});
    assert.equal(u.blocked, true);
    assert.equal(u.code, 'UNBOUND');
    // Observe mode does NOT block unbound sessions
    assert.equal(l.check('unbound_sess', ok, {enforce: false, tool: 'bash', args: {command: 'ls'}}).blocked, false);

    // Pre-bind s1 and s2 to same logical task T1
    l.bind('s1', 'T1', {goalId: 'G9', agent: 'builder'});
    l.bind('s2', 'T1', {goalId: 'G9', agent: 'builder'});
    // Observe mode oversize telemetry NEVER mutates enforced rejections
    for (let i = 0; i < 4; i++) {
      const obs = l.check('s1', bad, {enforce: false, tool: 'write'});
      assert.equal(obs.blocked, false);
      assert.equal(obs.rejections, 0);
      assert.equal(obs.observeRejections, i + 1);
    }
    // Now enforce starts clean at 0 -> 1 -> 2 -> 3 across s1 and resumed s2
    assert.equal(l.check('s1', bad, {enforce: true, tool: 'write'}).action, 'SPLIT_REQUIRED');
    assert.equal(l.check('s2', bad, {enforce: true, tool: 'edit'}).action, 'REVIEW_REQUIRED');
    assert.equal(l.check('s2', bad, {enforce: true, tool: 'apply_patch'}).action, 'REPLAN_REQUIRED');
    assert.equal(l.check('s1', ok, {enforce: true, tool: 'write'}).blocked, true);
  } finally {
    rmSync(d, {recursive: true, force: true});
  }
}

// 5. Concurrency test: 6 parallel child processes updating the same ledger without lost updates
{
  const d = mkdtempSync(join(tmpdir(), 'tt-tg-conc-'));
  try {
    const l = ledger(d);
    l.bind('s_conc', 'T_conc');
    const workers = Array.from({length: 6}, (_, i) => new Promise((res, rej) => {
      const code = `import {ledger} from ${JSON.stringify(modUrl)}; const l=ledger(${JSON.stringify(d)}); for(let k=0;k<5;k++){l.check('s_conc',{bytes:100,allowed:true},{enforce:true,tool:'write'});}`;
      const child = spawn(process.execPath, ['--input-type=module', '-e', code], {stdio: 'pipe'});
      let err = '';
      child.stderr.on('data', chunk => { err += chunk; });
      child.on('exit', code => code === 0 ? res() : rej(new Error(`worker ${i} failed (${code}): ${err}`)));
    }));
    await Promise.all(workers);
    assert.equal(l.status('T_conc').attempts, 30);
  } finally {
    rmSync(d, {recursive: true, force: true});
  }
}

// 6. State corruption, symlink, and stale lock -> STATE_UNAVAILABLE (never silently reset)
{
  const d = mkdtempSync(join(tmpdir(), 'tt-tg-corrupt-'));
  try {
    const file = join(d, 'task-guard.json');
    writeFileSync(file, '{corrupted json', {mode: 0o600});
    const l = ledger(d, {}, {lockRetries: 2, lockWaitMs: 5});
    assert.throws(() => l.check('s1', {bytes: 100, allowed: true}, {enforce: true}), err => err instanceof TaskGuardStateError && err.code === 'STATE_UNAVAILABLE');
    assert.equal(readFileSync(file, 'utf8'), '{corrupted json'); // preserved untouched

    // Symlink rejected
    rmSync(file);
    const target = join(d, 'outside.json');
    writeFileSync(target, '{"version":2,"tasks":{},"sessions":{},"seen_events":[]}', {mode: 0o600});
    symlinkSync(target, file);
    assert.throws(() => l.check('s1', {bytes: 100, allowed: true}, {enforce: true}), err => err instanceof TaskGuardStateError && err.code === 'STATE_UNAVAILABLE');

    // Stale lock contention -> STATE_UNAVAILABLE
    rmSync(file);
    mkdirSync(join(d, 'task-guard.lock'), {mode: 0o700});
    assert.throws(() => l.check('s1', {bytes: 100, allowed: true}, {enforce: true}), err => err instanceof TaskGuardStateError && err.code === 'STATE_UNAVAILABLE');
  } finally {
    rmSync(d, {recursive: true, force: true});
  }
}

// 7. Command classification spot checks
assert.equal(classifyCommand('bash', {command: 'ls -la; find . -maxdepth 2 -iname "*.md" | head -50'}), 'readonly_diagnostic');
assert.equal(classifyCommand('bash', {command: 'git status && git diff --stat'}), 'readonly_diagnostic');
assert.equal(classifyCommand('bash', {command: 'cat <<EOF\nhi\nEOF'}), 'possible_inline_write');
assert.equal(classifyCommand('bash', {command: 'echo hi > a.txt'}), 'possible_inline_write');
assert.equal(classifyCommand('bash', {command: 'python3 build.py'}), 'unknown_or_execution');
assert.equal(classifyCommand('write', {content: 'x'}), 'direct');

console.log('PASS: auto_session, out-of-order session.created, builder isolation, cross-session resume, strict reject, 3x escalation, readonly diagnostic, concurrency, restart, state corruption, observe separation');
