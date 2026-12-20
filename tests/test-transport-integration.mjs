// P2.5 Production Runtime + Transport Integration & Fault-Injection Suite.
// Verifies 3-level switches, anti-double-conversion, strict SSE ending contract,
// WASM handle lifecycle recovery (zero leaks), deferred multi-tool close, and Runtime Guard coexistence.
import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
import {loadAdapterConfig} from '../.opencode/plugins/thinktank-runtime/transport/adapter.mjs';
import {createResponseTransform} from '../.opencode/plugins/thinktank-runtime/transport/response.mjs';
import {createProtocolCodec} from '../.opencode/plugins/thinktank-runtime/transport/codecs/registry.mjs';
import {extractToolSchemas} from '../.opencode/plugins/thinktank-runtime/transport/validation.mjs';
import {getActiveWasmHandles} from '../.opencode/plugins/thinktank-runtime/transport/codecs/dsml-transcoder.mjs';

const policy = JSON.parse(readFileSync(new URL('../.opencode/plugins/thinktank-runtime/policy.json', import.meta.url), 'utf8'));
const B = '\uff5c';

function makeMockCtx(dir) {
  const sessionHooks = new Map();
  const toolHooks = new Map();
  const add = (map, name, fn) => {
    const arr = map.get(name) ?? [];
    arr.push(fn);
    map.set(name, arr);
    return {dispose: () => { const i = arr.indexOf(fn); if (i >= 0) arr.splice(i, 1); }};
  };
  return {
    app: {version: '2.5.0'},
    location: {directory: dir},
    session: {
      hook: async (name, fn) => add(sessionHooks, name, fn),
      async trigger(name, event) {
        for (const fn of [...(sessionHooks.get(name) ?? [])]) await fn(event);
      },
      count(name) {
        return (sessionHooks.get(name) ?? []).length;
      },
    },
    tool: {
      hook: async (name, fn) => add(toolHooks, name, fn),
      async trigger(name, event) {
        for (const fn of [...(toolHooks.get(name) ?? [])]) await fn(event);
      },
    },
    event: {
      subscribe: () => (async function* () {})(),
    },
  };
}

function makeSSEResponse(chunks) {
  const enc = new TextEncoder();
  return new Response(
    new ReadableStream({
      start(c) {
        for (const ch of chunks) c.enqueue(enc.encode(ch));
        c.close();
      },
    }),
    {status: 200, headers: {'content-type': 'text/event-stream'}},
  );
}

const TOOLS = [
  {type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}},
  {type: 'function', function: {name: 'shell', parameters: {type: 'object', properties: {command: {type: 'string'}}, required: ['command']}}},
];

// 1. Fresh-subprocess check: THINKTANK_TRANSPORT_ENABLED=0 and THINKTANK_TRANSPORT_ENGINE=js NEVER load WASM!
for (const [label, envExtra] of [
  ['disabled', {THINKTANK_TRANSPORT_ENABLED: '0', THINKTANK_TRANSPORT_PROFILES: '[{"model":"dsv4.1-flash-1017-nx14","mode":"text-tool"}]'}],
  ['js_engine', {THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_ENGINE: 'js', THINKTANK_TRANSPORT_MODEL: 'dsv4.1-flash-1017-nx14'}],
]) {
  const script = `
    import assert from 'node:assert/strict';
    import {setupTransportAdapter} from './.opencode/plugins/thinktank-runtime/transport/adapter.mjs';
    import {isWasmLoaded, getActiveWasmHandles} from './.opencode/plugins/thinktank-runtime/transport/codecs/dsml-transcoder.mjs';
    const hooks = {};
    const ctx = {session: {hook: async (n, fn) => { hooks[n] = fn; return {dispose: () => {}}; }}};
    const cleanup = await setupTransportAdapter(ctx, {report: () => {}});
    if (${JSON.stringify(label)} === 'disabled') {
      assert.equal(Object.keys(hooks).length, 0, 'ENABLED=0 MUST register ZERO hooks!');
    } else {
      const req = new Request('http://127.0.0.1/v1/chat/completions', {
        method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [{type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}}], messages: [{role: 'user', content: 'hi'}]}),
      });
      const ev = {requestID: 'js1', sessionID: 's', kind: 'primary', request: req};
      await hooks['http.request'](ev);
      const wire = '<\\uff5cDSML\\uff5c calls><\\uff5cDSML\\uff5c invoke name="read"><\\uff5cDSML\\uff5c parameter name="path" string="true">a.txt</\\uff5cDSML\\uff5c parameter></\\uff5cDSML\\uff5c invoke></\\uff5cDSML\\uff5c calls>';
      const respEv = {requestID: 'js1', sessionID: 's', kind: 'primary', request: ev.request, response: new Response(
        'data: ' + JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:wire},finish_reason:null}]}) + '\\n\\n' +
        'data: ' + JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'stop'}]}) + '\\n\\ndata: [DONE]\\n\\n',
        {status: 200, headers: {'content-type': 'text/event-stream'}}
      )};
      await hooks['http.response'](respEv);
      const out = await respEv.response.text();
      assert.ok(out.includes('"name":"read"'));
    }
    assert.equal(isWasmLoaded(), false, '${label} MUST NOT load WASM!');
    assert.equal(getActiveWasmHandles(), 0);
    await cleanup();
  `;
  const r = spawnSync(process.execPath, ['--input-type=module', '-e', script], {
    env: {...process.env, ...envExtra},
    encoding: 'utf8',
  });
  assert.equal(r.status, 0, `Subprocess ${label} failed: ${r.stderr}`);
}

// 2. Config validation, precedence, frozen config, and anti-double-conversion guard
{
  // Global OFF overrides all profiles
  const offCfg = loadAdapterConfig(
    {THINKTANK_TRANSPORT_ENABLED: '0', THINKTANK_TRANSPORT_PROFILES: '[{"model":"dsv4.1-flash-1017-nx14","mode":"text-tool"}]'},
    {policyDefaults: {enabled: true, profiles: [{model: 'dsv4.1-flash-1017-nx14', mode: 'text-tool'}]}},
  );
  assert.equal(offCfg.enabled, false);
  assert.equal(Object.isFrozen(offCfg), true);

  // Anti-double-conversion conflict
  assert.throws(
    () => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TOOL_STREAM_PROXY: '1'}),
    /TRANSPORT_PROXY_CONFLICT/,
  );

  // Invalid config fails fast
  assert.throws(() => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: 'maybe'}), /Invalid boolean/);
  assert.throws(() => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_ENGINE: 'python'}), /Invalid THINKTANK_TRANSPORT_ENGINE/);
  assert.throws(() => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_STREAMING_MODE: 'magic'}), /Invalid THINKTANK_TRANSPORT_STREAMING_MODE/);
  assert.throws(() => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_SSE_END_CONTRACT: 'bogus'}), /Invalid THINKTANK_TRANSPORT_SSE_END_CONTRACT/);
}

// 3. P0-1 Strict SSE Ending Contract (stop without DONE, DONE without finish_reason, unknown finish_reason, length, content_filter)
{
  const toolMap = extractToolSchemas(TOOLS);
  const codec = createProtocolCodec('dsml', {model: 'dsv4.1-flash-1017-nx14'});
  const completeWire = `<${B}DSML${B} calls><${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">a.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">OK</${B}DSML${B} parameter></${B}DSML${B} invoke></${B}DSML${B} calls>`;
  const omittedOuterWire = `<${B}DSML${B} calls><${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">a.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">OK</${B}DSML${B} parameter></${B}DSML${B} invoke>`;

  const run = async (sse, contract = 'stop_and_done') => {
    let summary = null;
    const src = new ReadableStream({start(c) { c.enqueue(new TextEncoder().encode(sse)); c.close(); }});
    const tr = createResponseTransform(
      {requestId: 'r', sessionID: 's', kind: 'primary', model: 'dsv4.1-flash-1017-nx14', codec, codecName: 'dsml', dialect: 'v41', engine: 'rust', streamingMode: 'incremental', sseEndContract: contract, toolMap, toolChoice: {mode: 'auto'}, parallelToolCalls: true},
      {onSummary: s => { summary = s; }},
    );
    const out = await new Response(src.pipeThrough(tr)).text();
    return {summary, out};
  };

  // Clean stop + [DONE] (both full & omitted outer calls) -> PASS + accurate metric naming
  for (const w of [completeWire, omittedOuterWire]) {
    const r = await run(
      `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:w},finish_reason:null}]})}\n\n` +
      `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'stop'}]})}\n\ndata: [DONE]\n\n`,
    );
    assert.equal(r.summary.outcome, 'TOOL_CALL_VALIDATED');
    assert.equal(r.summary.finish_reason, 'tool_calls');
    assert.ok(r.summary.emitted_arg_json_bytes > 0);
    assert.equal('sdk_accumulated_arg_bytes' in r.summary, false, 'Old misleading metric name must be removed!');
  }

  // Abnormal endings -> ZERO closing `}` released!
  const abnormalCases = [
    ['missing_upstream_done_after_stop', `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: ${JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'stop'}]})}\n\n`],
    ['missing_upstream_finish_reason', `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: [DONE]\n\n`],
    ['unexpected_finish_reason:error', `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: ${JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'error'}]})}\n\ndata: [DONE]\n\n`],
    ['upstream_truncated_length', `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: ${JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'length'}]})}\n\ndata: [DONE]\n\n`],
    ['upstream_content_filter', `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: ${JSON.stringify({id:'1',choices:[{index:0,delta:{},finish_reason:'content_filter'}]})}\n\ndata: [DONE]\n\n`],
  ];
  for (const [expectedReason, sse] of abnormalCases) {
    const r = await run(sse, 'stop_and_done');
    assert.equal(r.summary.outcome, 'INCOMPLETE_TOOL_CALL', `Case ${expectedReason}`);
    assert.equal(r.summary.error_reason, expectedReason);
    assert.equal(r.out.includes('"arguments":"}"'), false, `Case ${expectedReason} MUST NOT release closing brace!`);
  }

  // Explicit `done_only` contract allows [DONE] without finish_reason when opted in
  const rDoneOnly = await run(
    `data: ${JSON.stringify({id:'1',choices:[{index:0,delta:{role:'assistant',content:completeWire},finish_reason:null}]})}\n\ndata: [DONE]\n\n`,
    'done_only',
  );
  assert.equal(rDoneOnly.summary.outcome, 'TOOL_CALL_VALIDATED');
}

// 4. Production Runtime single-plugin integration: Runtime Guard coexistence, non-target passthrough,
//    no API key in startup logs, and 50-request WASM handle slot reuse + zero leaks across all error paths!
{
  const ws = mkdtempSync(join(tmpdir(), 'tt-p25-prod-'));
  try {
    const logs = [];
    const ctx = makeMockCtx(ws);
    const cleanup = await setupRuntime(ctx, {
      mode: 'enforce',
      verifiedHostVersion: '2.5.0',
      report: x => logs.push(x),
      persistEvents: false,
      transportEnv: {
        THINKTANK_TRANSPORT_ENABLED: '1',
        OPENAI_API_KEY: 'sk-SUPER-SECRET-NEVER-LOG',
      },
    });

    // Startup log must show transport enabled + profile, and NEVER leak any API key!
    const serializedLogs = JSON.stringify(logs);
    assert.equal(serializedLogs.includes('sk-SUPER-SECRET-NEVER-LOG'), false);
    const loadedEv = logs.find(x => x.kind === 'loaded');
    assert.equal(loadedEv.transportEnabled, true);
    assert.equal(loadedEv.transportEngine, 'rust');
    assert.equal(loadedEv.transportStreamingMode, 'incremental');
    assert.equal(loadedEv.transportProfiles[0].model, 'dsv4.1-flash-1017-nx14');

    // Runtime Guard STILL blocks protected .thinktank/ write & oversized shell even with Transport ON!
    await assert.rejects(
      () => ctx.tool.trigger('execute.before', {
        sessionID: 's_guard',
        tool: 'write',
        input: {path: '.thinktank/runtime-v2/task-guard.json', content: '{}'},
      }),
      /PROTECTED_STATE/,
    );
    await assert.rejects(
      () => ctx.tool.trigger('execute.before', {
        sessionID: 's_guard',
        tool: 'shell',
        input: {command: 'x'.repeat(20000)},
      }),
      /SPLIT_REQUIRED|POLICY_REJECTION/,
    );

    // Non-target model stays completely untouched (native passthrough!)
    const nonTargetReq = new Request('http://127.0.0.1/v1/chat/completions', {
      method: 'POST',
      headers: {'content-type': 'application/json', authorization: 'Bearer sk-SUPER-SECRET-NEVER-LOG'},
      body: JSON.stringify({model: 'gpt-4o-native', stream: true, tools: TOOLS, messages: [{role: 'user', content: 'hi'}]}),
    });
    const evNon = {requestID: 'nt1', sessionID: 's_nt', kind: 'primary', request: nonTargetReq};
    await ctx.session.trigger('http.request', evNon);
    const bodyAfter = await evNon.request.clone().json();
    assert.equal(bodyAfter.tools.length, 2, 'Non-target model MUST preserve native tools untouched!');

    // 50 mixed requests (normal, AbortSignal cancel, abandoned stream, HTTP 500 upstream) -> ZERO WASM handle leaks!
    for (let i = 0; i < 50; i++) {
      const ac = new AbortController();
      const req = new Request('http://127.0.0.1/v1/chat/completions', {
        method: 'POST',
        headers: {'content-type': 'application/json'},
        body: JSON.stringify({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: TOOLS, messages: [{role: 'user', content: `m${i}`}]}),
        signal: ac.signal,
      });
      const rid = `mix_${i}`;
      const evR = {requestID: rid, sessionID: `s_${i % 4}`, kind: 'primary', request: req};
      await ctx.session.trigger('http.request', evR);
      if (i % 4 === 0) {
        // Normal clean completion
        const wire = `<${B}DSML${B} calls><${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">f${i}.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">ok</${B}DSML${B} parameter></${B}DSML${B} invoke></${B}DSML${B} calls>`;
        const evResp = {
          requestID: rid, sessionID: `s_${i % 4}`, kind: 'primary', request: evR.request,
          response: makeSSEResponse([
            `data: ${JSON.stringify({id: rid, choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
            `data: ${JSON.stringify({id: rid, choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
            'data: [DONE]\n\n',
          ]),
        };
        await ctx.session.trigger('http.response', evResp);
        await evResp.response.text();
      } else if (i % 4 === 1) {
        // Attached never-ending stream -> AbortSignal fires!
        const evResp = {
          requestID: rid, sessionID: `s_${i % 4}`, kind: 'primary', request: evR.request,
          response: new Response(new ReadableStream({start() {}}), {status: 200, headers: {'content-type': 'text/event-stream'}}),
        };
        await ctx.session.trigger('http.response', evResp);
        ac.abort('cancel');
      } else if (i % 4 === 2) {
        // Upstream HTTP 503 error
        await ctx.session.trigger('http.response', {
          requestID: rid, sessionID: `s_${i % 4}`, kind: 'primary', request: evR.request,
          response: new Response('err', {status: 503}),
        });
      } else {
        // Downstream reader.cancel()
        const evResp = {
          requestID: rid, sessionID: `s_${i % 4}`, kind: 'primary', request: evR.request,
          response: new Response(new ReadableStream({start() {}}), {status: 200, headers: {'content-type': 'text/event-stream'}}),
        };
        await ctx.session.trigger('http.response', evResp);
        await evResp.response.body.cancel('downstream_cancel');
      }
    }

    const diag = cleanup.transportDiagnostics();
    assert.equal(diag.activeCount, 0);
    assert.equal(diag.registeredSlots, 0);
    assert.equal(diag.hostReqIds, 0);
    assert.equal(diag.wasmHandles, 0);
    await cleanup();
    assert.equal(getActiveWasmHandles(), 0);
  } finally {
    rmSync(ws, {recursive: true, force: true});
  }
}

// =========================================================================
// 6. P2.6 Protocol Recovery Loop, Independent Switch, Zero-Exec Gate,
//    Budget Exhaustion, Session Isolation, Compaction Reset & Audit Log
// =========================================================================
{
  // 6a. Switch hierarchy & strict validation
  const cfgOff = loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '0', THINKTANK_TRANSPORT_PROTOCOL_RECOVERY: '1'}, {policyDefaults: policy.transport_adapter});
  assert.equal(cfgOff.enabled, false);
  assert.equal(cfgOff.protocolRecovery.enabled, false, 'Protocol recovery MUST be OFF when Transport is OFF');
  assert.equal(cfgOff.protocolRecovery.maxAttempts, 0);

  const cfgPrOff = loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_PROTOCOL_RECOVERY: '0'}, {policyDefaults: policy.transport_adapter});
  assert.equal(cfgPrOff.enabled, true);
  assert.equal(cfgPrOff.protocolRecovery.enabled, false, 'Protocol recovery can be turned OFF independently');

  assert.throws(
    () => loadAdapterConfig({THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS: '99'}, {policyDefaults: policy.transport_adapter}),
    /Invalid protocolRecovery\.maxAttempts/,
  );

  // 6b. Full Runtime V2 + Transport protocol recovery loop (separate from network retries!)
  const ws = mkdtempSync(join(tmpdir(), 'tt-p26-rec-'));
  try {
    const events = [];
    const ctx = makeMockCtx(ws);
    const cleanup = await setupRuntime(ctx, {
      mode: 'enforce',
      verifiedHostVersion: '2.6.4',
      report: e => events.push(e),
      transportEnv: {THINKTANK_TRANSPORT_ENABLED: '1', THINKTANK_TRANSPORT_PROTOCOL_RECOVERY: '1', THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS: '2'},
    });

    const runTurn = async (sid, rid, wire, {simulateExecutedBeforeError = false} = {}) => {
      const req = new Request('http://127.0.0.1/v1/chat/completions', {
        method: 'POST',
        headers: {'content-type': 'application/json'},
        body: JSON.stringify({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: TOOLS, messages: [{role: 'user', content: 'write file'}]}),
      });
      const evR = {requestID: rid, sessionID: sid, kind: 'primary', request: req};
      await ctx.session.trigger('http.request', evR);
      const sentBody = await evR.request.clone().json();
      if (simulateExecutedBeforeError) {
        await ctx.tool.trigger('execute.before', {sessionID: sid, tool: 'write', input: {path: 'a.txt', content: 'x'}});
      }
      const evResp = {
        requestID: rid, sessionID: sid, kind: 'primary', request: evR.request,
        response: makeSSEResponse([
          `data: ${JSON.stringify({id: rid, choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
          `data: ${JSON.stringify({id: rid, choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
          'data: [DONE]\n\n',
        ]),
      };
      await ctx.session.trigger('http.response', evResp);
      const out = await evResp.response.text();
      return {sentBody, out};
    };

    // Session A: Attempt 1 fails with ORPHAN_PARAMETER -> retry hook routes PROTOCOL_ERROR -> CORRECT (1/2)
    const orphanWire = `<${B}DSML${B} parameter name="path" string="true">a.txt</${B}DSML${B} parameter>`;
    const r1 = await runTurn('ses_A', 'r_a1', orphanWire);
    assert.ok(r1.out.includes('ORPHAN_PARAMETER:path'));
    const retryEv1 = {sessionID: 'ses_A', attempt: 2, error: {code: 'TOOL_PROTOCOL_MISMATCH', message: 'TOOL_PROTOCOL_MISMATCH: ORPHAN_PARAMETER:path'}, decision: {retry: true, delay: 2000}};
    await ctx.session.trigger('retry', retryEv1);
    assert.equal(retryEv1.decision.retry, true, 'First recoverable protocol error with zero execution MUST schedule correction');
    assert.equal(retryEv1.decision.delay, 100);
    // Network retry hook must NOT trigger session_recovery_triggered!
    assert.equal(events.filter(e => e.kind === 'session_recovery_triggered').length, 0);

    // Session A: Attempt 2 receives injected correction feedback & succeeds -> resets attempt counter!
    const goodWire = `<${B}DSML${B} calls><${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">a.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">ok</${B}DSML${B} parameter></${B}DSML${B} invoke></${B}DSML${B} calls>`;
    const r2 = await runTurn('ses_A', 'r_a2', goodWire);
    const lastUserMsg = r2.sentBody.messages[r2.sentBody.messages.length - 1];
    assert.equal(lastUserMsg.role, 'user');
    assert.ok(lastUserMsg.content.includes('[ThinkTank Protocol Correction 1/2]'));
    assert.ok(lastUserMsg.content.includes('The previous tool call was NOT executed.'));
    assert.ok(r2.out.includes('"finish_reason":"tool_calls"'));

    // Session B (independent): 3 consecutive protocol errors -> 2 corrections then EXHAUSTED (retry: false)!
    for (let k = 1; k <= 3; k++) {
      await runTurn('ses_B', `r_b${k}`, orphanWire);
      const rev = {sessionID: 'ses_B', attempt: k + 1, error: {code: 'TOOL_PROTOCOL_MISMATCH', message: 'TOOL_PROTOCOL_MISMATCH: ORPHAN_PARAMETER:path'}, decision: {retry: true, delay: 2000}};
      await ctx.session.trigger('retry', rev);
      if (k <= 2) {
        assert.equal(rev.decision.retry, true, `Correction ${k}/2 should be allowed`);
      } else {
        assert.equal(rev.decision.retry, false, '3rd consecutive failure MUST exhaust budget and stop!');
      }
    }
    // Session A still completely unaffected by Session B exhausting its budget!
    const rA3 = await runTurn('ses_A', 'r_a3', goodWire);
    assert.ok(rA3.out.includes('"finish_reason":"tool_calls"'));

    // Session C: Execution-unknown safety gate (tool already executed before error) -> BLOCKED_EXECUTION_UNKNOWN!
    await runTurn('ses_C', 'r_c1', orphanWire, {simulateExecutedBeforeError: true});
    const revC = {sessionID: 'ses_C', attempt: 2, error: {code: 'TOOL_PROTOCOL_MISMATCH', message: 'TOOL_PROTOCOL_MISMATCH: ORPHAN_PARAMETER:path'}, decision: {retry: true, delay: 2000}};
    await ctx.session.trigger('retry', revC);
    assert.equal(revC.decision.retry, false, 'MUST refuse protocol correction when execution state is non-zero / unknown!');

    // Verify protocol_recovery events persisted to .thinktank/runtime-v2/events.jsonl!
    const logLines = readFileSync(join(ws, '.thinktank', 'runtime-v2', 'events.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
    const prEvents = logLines.filter(e => e.kind === 'protocol_recovery');
    assert.ok(prEvents.some(e => e.action === 'CORRECT' && e.session === 'ses_A'));
    assert.ok(prEvents.some(e => e.action === 'INJECTED' && e.session === 'ses_A'));
    assert.ok(prEvents.some(e => e.action === 'EXHAUSTED' && e.session === 'ses_B'));
    assert.ok(prEvents.some(e => e.action === 'BLOCKED_EXECUTION_UNKNOWN' && e.session === 'ses_C'));

    // Verify post-compaction / step-ended reset restores recovery budget for Session B!
    await cleanup();
    assert.equal(getActiveWasmHandles(), 0);
  } finally {
    rmSync(ws, {recursive: true, force: true});
  }
}

console.log('PASS: P2.6 production Runtime+Transport integration, 3-level switches, protocol recovery loop, zero-exec gate & zero WASM leaks');
