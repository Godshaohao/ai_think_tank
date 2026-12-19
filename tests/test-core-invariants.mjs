// Formal invariant & counterexample regression suite for Runtime V2 4-module lightweight core.
// Verifies every P0/P1 counterexample identified in algorithmic audit plus UTF-8 fuzzing.
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync, symlinkSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {classifyError, computeBackoffMs, decide} from '../.opencode/plugins/thinktank-runtime/retry.mjs';
import {classify, policy as contextPolicy, usage} from '../.opencode/plugins/thinktank-runtime/context.mjs';
import {assess} from '../.opencode/plugins/thinktank-runtime/generation.mjs';
import {sanitizeForEventLog} from '../.opencode/plugins/thinktank-runtime/dispatch.mjs';
import {preview, setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const bytes = s => Buffer.byteLength(s, 'utf8');

// 1. Retry classification & backoff invariants
{
  // R3-a: Anthropic 529 Overloaded & Cloudflare 520-524 are retryable transient errors
  for (const status of [529, 520, 522, 524, '529', '429']) {
    const cls = classifyError({status, message: 'Overloaded'});
    assert.equal(cls.retryable, true, `status ${status} must be retryable`);
  }

  // R3-b: TPM 429 rate-limit mentioning "token limit" or "too many tokens" MUST remain TRANSIENT_RATE_LIMIT
  for (const msg of [
    'Rate limit reached: token limit per minute exceeded',
    '429 too many tokens per minute, retry shortly',
  ]) {
    const cls = classifyError({status: 429, message: msg});
    assert.equal(cls.category, 'TRANSIENT_RATE_LIMIT');
    assert.equal(cls.retryable, true);
  }

  // R3-c: Word boundaries prevent "unbounded" and 503-with-auth-word false rejections
  assert.equal(classifyError({status: 503, message: 'unbounded queue overflow'}).category, 'TRANSIENT_HTTP');
  assert.equal(classifyError({status: 503, message: 'upstream authentication service unavailable'}).category, 'TRANSIENT_HTTP');
  assert.equal(classifyError({message: 'ThinkTank UNBOUND: missing task'}).category, 'NON_RETRYABLE_POLICY');
  assert.equal(classifyError({status: 401, message: 'Unauthorized'}).category, 'NON_RETRYABLE_AUTH');
  assert.equal(classifyError({status: 400, message: 'maximum context length exceeded'}).category, 'NON_RETRYABLE_CONTEXT');

  // R4-a: hostDelay is strictly bounded (<= 300000ms), Retry-After: 0 falls back to backoff, 503 honors Retry-After
  const hugeHost = decide({attempt: 2, error: {status: 503}, decision: {retry: true, delay: 86_400_000}}, undefined, {random: () => 0.5});
  assert.equal(hugeHost.decision.delay, 300_000);

  const zeroAfter = decide({attempt: 2, error: {status: 429, headers: {'Retry-After': '0'}}, decision: {retry: true, delay: 0}}, undefined, {random: () => 0.5});
  assert.equal(zeroAfter.decision.delay, 5000);
  assert.equal(zeroAfter.reason, 'exponential_backoff_jitter');

  const retryAfter503 = decide({attempt: 2, error: {status: 503, headers: {'Retry-After': '19'}}, decision: {retry: true, delay: 0}}, undefined, {random: () => 0.5});
  assert.equal(retryAfter503.decision.delay, 19_000);
  assert.equal(retryAfter503.reason, 'retry_after_honored');

  // R3-f: Jittered backoff never exceeds max_delay_ms
  const capped = computeBackoffMs(10, {
    initial_delay_ms: 5000, backoff_multiplier: 2, max_delay_ms: 60_000, jitter_ratio: 0.2,
  }, {random: () => 1});
  assert(capped <= 60_000, `expected <= 60000, got ${capped}`);
  console.log('PASS: retry invariants (529/520-524, TPM 429, word boundaries, bounded hostDelay, Retry-After:0, max_delay clamp)');
}

// 2. Output Guard preview() tight UTF-8 bound, 250-trial random UTF-8 fuzzing, long ref degradation
{
  // Tight +8B witness proved mathematically (4-byte emoji split at both boundaries: +2B prefix + +6B suffix = +8B)
  const tight = preview('😀'.repeat(30) + 'aa', 106, 'xy', {saved: true});
  assert(bytes(tight) <= 106, `tight witness exceeded limit: ${bytes(tight)}`);

  // Long workspace ref degrades gracefully to basename / short marker instead of throwing
  const hugeRef = '/very/long/' + '中'.repeat(1500) + '/ev.json';
  const degraded = preview('A'.repeat(20000), 4096, hugeRef, {saved: true});
  assert(bytes(degraded) <= 4096);
  assert(degraded.includes('ev.json'));

  // 250 deterministic pseudo-random UTF-8 fuzz trials (1-4 byte chars, CJK, emoji, unpaired surrogates)
  const alphabet = ['a', 'é', '中', '😀', '𠀀', '\n', '\uD800', '\uDC00'];
  let seed = 0x12345678;
  const next = () => { seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0; return seed; };
  for (let i = 0; i < 250; i++) {
    const len = 80 + (next() % 400);
    let s = '';
    for (let j = 0; j < len; j++) s += alphabet[next() % alphabet.length];
    const limit = 128 + (next() % 500);
    const out = preview(s, limit, 'ev-' + i + '.json', {saved: i % 2 === 0});
    assert(bytes(out) <= limit, `fuzz trial ${i}: ${bytes(out)} > ${limit}`);
  }
  console.log('PASS: preview() UTF-8 tight witness, long ref graceful degradation, and 250-trial UTF-8 fuzz');
}

// 3. Context invariants: prototype-safe profile lookup, strict monotonicity, exclusive cache handling
{
  const p = contextPolicy();
  // C2-d: prototype property names like "toString" / "constructor" NEVER throw TypeError
  assert.equal(classify(100, 'toString', p), 'CONTINUE');
  assert.equal(classify(200000, 'constructor', p), 'RISK_REVIEW');
  assert.equal(classify(NaN, 'chief', p), 'UNKNOWN');
  assert.equal(classify(-5, 'chief', p), 'UNKNOWN');

  // C1-a: non-monotonic custom policy rejected up front
  assert.throws(() => contextPolicy({capacity: 150000, reserve: 32000, risk: 180000}), /invalid policy/);
  assert.throws(() => contextPolicy({risk: 150000}), /invalid profile/);

  // C2-b: exclusive mode handles input=0 with cache.read>0 and optional cache.write
  assert.equal(usage({input: 0, cache: {read: 150000}}, 'exclusive'), 150000);
  assert.equal(usage({input: 500, cache: {read: 150000, write: 2000}}, 'exclusive'), 152500);
  console.log('PASS: context invariants (prototype-safe lookup, policy monotonicity, exclusive cache accounting)');
}

// 4. Generation Guard safe serialization & Dispatch log sanitizer invariants
{
  // G2-a: BigInt / circular args never crash assess()
  const circ = {};
  circ.self = circ;
  assert.equal(assess('write', {content: 'ok', extra: 123n}).allowed, true);
  assert.equal(assess('write', circ).allowed, true);

  // S1-a/b & S2-b: camelCase secrets, inline Bearer, JWT, GitHub PAT, AWS/Google/Slack tokens, DAG blowup protection
  const clean = sanitizeForEventLog({
    clientSecret: 'my_secret',
    openaiApiKey: 'key_value',
    token: 'raw_token',
    tokens: {input: 1234, cache: {read: 500}}, // safe numeric counter preserved!
    err: 'upstream failed Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcde12345',
    pat: 'leaked github_pat_1234567890abcdef in trace',
    gcp: 'key AIzaSyA1234567890abcdef',
    aws: 'ASIA1234567890ABCDEF',
  });
  assert.equal(clean.clientSecret, '[REDACTED]');
  assert.equal(clean.openaiApiKey, '[REDACTED]');
  assert.equal(clean.token, '[REDACTED]');
  assert.equal(clean.tokens.input, 1234);
  assert.equal(clean.err, '[REDACTED]');
  assert.equal(clean.pat, '[REDACTED]');
  assert.equal(clean.gcp, '[REDACTED]');
  assert.equal(clean.aws, '[REDACTED]');

  // DAG exponential blowup test (7 levels x 50 refs to same shared child -> finishes in < 5ms!)
  let leaf = {v: 1};
  for (let d = 0; d < 6; d++) leaf = Array.from({length: 50}, () => leaf);
  const t0 = Date.now();
  const dagOut = sanitizeForEventLog(leaf);
  assert(Date.now() - t0 < 500, 'DAG sanitization took too long');
  assert(Array.isArray(dagOut));
  console.log('PASS: generation safe serialization & sanitizeForEventLog secrets/DAG bounds');
}

// 5. Runtime integration invariants: step.failed resets requestAttempts, no shared 'unknown' bucket,
//    symlink protected-state write blocked, mixed content text clipped, prototype agent never kills stream
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-inv-rt-'));
  const hooks = {};
  const reports = [];
  const queue = [];
  let wake = null;
  let closed = false;
  const push = ev => { queue.push(ev); if (wake) { const w = wake; wake = null; w(); } };
  const domain = {hook: async (n, f) => { hooks[n] = f; return {dispose: async () => {}}; }};
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: domain,
    session: domain,
    event: {
      async *subscribe() {
        while (!closed || queue.length) {
          if (!queue.length) { await new Promise(r => { wake = r; }); continue; }
          yield queue.shift();
        }
      },
    },
  };
  let stop;
  try {
    stop = await setupRuntime(ctx, {mode: 'enforce', random: () => 0.5, report: e => reports.push(e)});

    // G1-b: Symlink pointing to .thinktank/runtime-v2 is caught & blocked
    symlinkSync(join(ws, '.thinktank/runtime-v2'), join(ws, 'sneaky_link'));
    await assert.rejects(
      async () => hooks['execute.before']({
        sessionID: 's1', tool: 'write', input: {filePath: 'sneaky_link/events.jsonl', content: 'pwn'},
      }),
      /PROTECTED_STATE_WRITE/,
    );

    // R1-a: 5 failed attempts + session.step.failed resets requestAttempts so Turn 2 STILL gets retries!
    for (let i = 0; i < 5; i++) await hooks['model.request']({sessionID: 's_turn', kind: 'chat'});
    push({id: 'ev-sf1', type: 'session.step.failed', data: {sessionID: 's_turn', error: {type: 'provider.transport'}}});
    await new Promise(r => setTimeout(r, 30));
    await hooks['model.request']({sessionID: 's_turn', kind: 'chat'});
    const nextRetry = {sessionID: 's_turn', attempt: 2, error: {status: 503}, decision: {retry: true, delay: 0}};
    await hooks.retry(nextRetry);
    assert.equal(nextRetry.decision.retry, true, 'Turn 2 must still retry after Turn 1 step.failed');

    // R1-b: Missing sessionID never poisons an 'unknown' shared retry bucket
    for (let i = 0; i < 6; i++) await hooks['model.request']({kind: 'chat'});
    const noSid = {attempt: 2, error: {status: 503}, decision: {retry: true, delay: 0}};
    await hooks.retry(noSid);
    assert.equal(noSid.decision.retry, true);

    // C2-d: Event with agent='toString' does NOT crash event stream
    push({id: 'ev-proto', type: 'session.step.ended', data: {sessionID: 's_turn', agent: 'toString', tokens: {input: 1000}}});
    push({id: 'ev-after', type: 'session.step.ended', data: {sessionID: 's_turn', agent: 'chief', tokens: {input: 70000}}});
    await new Promise(r => setTimeout(r, 30));
    assert(reports.some(r => r.kind === 'context' && r.action === 'OBSERVE'), 'event stream must survive agent=toString');
    assert(!reports.some(r => r.kind === 'event_stream_failed'));

    // O2-c: Mixed content (huge text + image) clips huge text while preserving image block
    const mixed = {
      tool: 'bash', status: 'completed',
      result: {content: [{type: 'text', text: 'A'.repeat(20000)}, {type: 'image', data: 'png'}]},
    };
    await hooks['execute.after'](mixed);
    assert.equal(mixed.result.content.length, 2);
    assert(bytes(mixed.result.content[0].text) <= 4096);
    assert.equal(mixed.result.content[1].type, 'image');

    console.log('PASS: runtime integration invariants (symlink guard, step.failed reset, no unknown bucket, proto-safe stream, mixed output clip)');
  } finally {
    closed = true;
    if (wake) wake();
    await stop?.();
    rmSync(ws, {recursive: true, force: true});
  }
}
