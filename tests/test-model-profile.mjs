import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {
  normalizeModelProfiles,
  resolveModelProfile,
  effectiveGenerationPolicy,
  isDeterministicBufferedTimeout,
} from '../.opencode/plugins/thinktank-runtime/model-profile.mjs';
import {decide} from '../.opencode/plugins/thinktank-runtime/retry.mjs';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const policyJson = JSON.parse(
  readFileSync(new URL('../.opencode/plugins/thinktank-runtime/policy.json', import.meta.url), 'utf8'),
);

// 1. Resolution priority & prototype safety
const profiles = normalizeModelProfiles({
  ...policyJson.model_profiles,
  'corp_stream/dsv4.1-flash-1017-nx14': {
    execution_mode: 'native',
    tool_argument_streaming: 'streaming',
    long_content_transport: 'native_tool_call',
    retry_buffered_timeout: true,
    generation_override: null,
  },
});

{
  const r1 = resolveModelProfile({provider: 'corp_buffered', model: 'dsv4.1-flash-1017-nx14'}, profiles);
  assert.equal(r1.key, 'dsv4.1-flash-1017-nx14');
  assert.equal(r1.profile.tool_argument_streaming, 'buffered');

  const r2 = resolveModelProfile({provider: 'corp_stream', model: 'dsv4.1-flash-1017-nx14'}, profiles);
  assert.equal(r2.key, 'corp_stream/dsv4.1-flash-1017-nx14');
  assert.equal(r2.profile.tool_argument_streaming, 'streaming');

  // Prototype-key safety (never crashes or matches Object.prototype properties)
  for (const weird of ['constructor', 'toString', '__proto__']) {
    const r = resolveModelProfile({model: weird}, profiles);
    assert.equal(r.key, 'default');
    assert.equal(r.profile.execution_mode, 'native');
  }
}

// 2. Generation policy override allows 50KB HTML for hybrid text_stream model without loosening default
{
  const defaultGp = effectiveGenerationPolicy(policyJson.generation, profiles.default);
  assert.equal(defaultGp.write[2], 32 * 1024);

  const dsProf = resolveModelProfile('dsv4.1-flash-1017-nx14', profiles).profile;
  const dsGp = effectiveGenerationPolicy(policyJson.generation, dsProf, {proxyActive: true});
  assert.equal(dsGp.write[2], 256 * 1024);
  assert.equal(dsGp.edit[2], 128 * 1024);
}

// 3. Deterministic 60s buffered 504 vs fast transient 504 vs proxy-active 504
{
  const dsProf = resolveModelProfile('dsv4.1-flash-1017-nx14', profiles).profile;
  const err504 = {status: 504, message: '504 Gateway Time-out'};

  // 60s 504 without proxy -> STOP (do not waste 4x60s retries)
  assert.equal(isDeterministicBufferedTimeout(err504, dsProf, {elapsedMs: 60120, proxyActive: false}), true);
  const dStop = decide(
    {attempt: 2, error: err504, decision: {retry: true, delay: 1000}},
    policyJson.retry,
    {modelProfile: dsProf, elapsedMs: 60120, proxyActive: false, random: () => 0.5},
  );
  assert.equal(dStop.action, 'STOP');
  assert.equal(dStop.category, 'DETERMINISTIC_BUFFERED_TIMEOUT');
  assert.equal(dStop.nextLayer, 'TEXT_STREAM_PROXY');
  assert.equal(dStop.decision.retry, false);

  // Fast 3s 504 without proxy -> still treated as transient network/HTTP backoff!
  assert.equal(isDeterministicBufferedTimeout(err504, dsProf, {elapsedMs: 3000, proxyActive: false}), false);
  const dFast = decide(
    {attempt: 2, error: err504, decision: {retry: true, delay: 1000}},
    policyJson.retry,
    {modelProfile: dsProf, elapsedMs: 3000, proxyActive: false, random: () => 0.5},
  );
  assert.equal(dFast.action, 'BACKOFF');
  assert.equal(dFast.decision.retry, true);

  // When proxy IS active -> 504 is NOT assumed to be native tool buffering, still eligible for transient backoff
  assert.equal(isDeterministicBufferedTimeout(err504, dsProf, {elapsedMs: 60500, proxyActive: true}), false);

  // Normal model -> 60s 504 stays transient retryable
  assert.equal(isDeterministicBufferedTimeout(err504, profiles.default, {elapsedMs: 60500, proxyActive: false}), false);
}

// 4. Runtime V2 hook integration: 50KB write allowed for dsv4.1-flash-1017-nx14, blocked for default model
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-model-profile-'));
  try {
    const hooks = {};
    const events = [];
    let clock = 1000;
    const ctx = {
      app: {version: '2.5.0'},
      location: {directory: ws},
      tool: {
        async hook(name, fn) {
          hooks[`tool.${name}`] = fn;
          return {dispose() {}};
        },
      },
      session: {
        async hook(name, fn) {
          hooks[`session.${name}`] = fn;
          return {dispose() {}};
        },
      },
      event: {
        subscribe() {
          return {
            async *[Symbol.asyncIterator]() {},
          };
        },
      },
    };
    const cleanup = await setupRuntime(ctx, {
      mode: 'enforce',
      proxyActive: false,
      report: e => events.push(e),
      now: () => clock,
      random: () => 0.5,
      persistEvents: false,
    });

    const html50k = '<div>' + 'x'.repeat(50000) + '</div>';

    // Default model session -> 50KB write blocked at 32 KiB
    await hooks['session.model.request']({sessionID: 'ses_default', model: 'gpt-4o-normal', kind: 'chat'});
    assert.throws(
      () => hooks['tool.execute.before']({sessionID: 'ses_default', tool: 'write', input: {path: 'a.html', content: html50k}}),
      /SPLIT_REQUIRED/,
    );

    // Buffered DeepSeek model session -> 50KB write allowed under 256 KiB override
    await hooks['session.model.request']({
      sessionID: 'ses_ds',
      providerID: 'corp_ds',
      modelID: 'dsv4.1-flash-1017-nx14',
      kind: 'chat',
    });
    hooks['tool.execute.before']({sessionID: 'ses_ds', tool: 'write', input: {path: 'report.html', content: html50k}});

    // Advance clock by 60.5s -> 504 retry stopped immediately when proxyActive=false
    clock += 60500;
    const retryEv = {
      sessionID: 'ses_ds',
      attempt: 2,
      error: {status: 504, message: '504 Gateway Time-out'},
      decision: {retry: true, delay: 1000},
    };
    await hooks['session.retry'](retryEv);
    assert.equal(retryEv.decision.retry, false);
    assert.ok(events.some(e => e.kind === 'retry' && e.category === 'DETERMINISTIC_BUFFERED_TIMEOUT' && e.modelProfile === 'dsv4.1-flash-1017-nx14'));

    await cleanup();
  } finally {
    rmSync(ws, {recursive: true, force: true});
  }
}

console.log('PASS: model_profiles resolution, prototype safety, 50KB generation_override, deterministic 60s 504 vs fast 504');
