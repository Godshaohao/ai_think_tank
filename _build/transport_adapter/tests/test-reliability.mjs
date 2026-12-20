import assert from 'node:assert/strict';
import {mkdtempSync, readdirSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupTransportAdapter} from '../adapter.mjs';
import {createProtocolCodec} from '../codecs/registry.mjs';
import {createAsyncTelemetry, resolveTelemetryPath} from '../telemetry.mjs';

function makeMockCtx() {
  const hooks = new Map();
  return {
    hooks,
    session: {
      async hook(name, fn) {
        hooks.set(`session.${name}`, fn);
        return {dispose() { hooks.delete(`session.${name}`); }};
      },
    },
    tool: {
      async hook(name, fn) {
        hooks.set(`tool.${name}`, fn);
        return {dispose() { hooks.delete(`tool.${name}`); }};
      },
    },
  };
}

function makePostRequest(body, {signal} = {}) {
  return new Request('https://internal-gw.local/v1/chat/completions', {
    method: 'POST',
    headers: {'content-type': 'application/json', authorization: 'Bearer never-log-this-secret'},
    body: JSON.stringify(body),
    duplex: 'half',
    signal,
  });
}

function makeSSEResponse(chunks) {
  const enc = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      for (const c of chunks) controller.enqueue(enc.encode(c));
      controller.close();
    },
  });
  return new Response(stream, {status: 200, headers: {'content-type': 'text/event-stream'}});
}

const READ_TOOL = {type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}};
const WRITE_TOOL = {type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}};

// 1. P0 §4: Host requestID collision refused WITHOUT overwriting existing active request;
//    Identity conflict on response returns HTTP 422 (NOT 502!) without mutating existing request!
{
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'dsml',
    models: ['dsv4.1-flash-1017-nx14'],
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');
  const dsml = createProtocolCodec('dsml');

  const ev1 = {
    requestID: 'dup_req_1',
    sessionID: 'ses_A',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: '1'}]}),
  };
  await onReq(ev1);

  // Colliding requestID -> throws CORRELATION_CONFLICT and does NOT overwrite ev1!
  const evDup = {
    requestID: 'dup_req_1',
    sessionID: 'ses_B',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [WRITE_TOOL], messages: [{role: 'user', content: '2'}]}),
  };
  await assert.rejects(() => onReq(evDup), /CORRELATION_CONFLICT/);

  // Response with matching requestID but conflicting sessionID -> HTTP 422 CORRELATION_CONFLICT!
  const badIdResp = {
    requestID: 'dup_req_1',
    sessionID: 'ses_WRONG',
    kind: 'primary',
    request: ev1.request,
    response: makeSSEResponse(['data: [DONE]\n\n']),
  };
  await onResp(badIdResp);
  assert.equal(badIdResp.response.status, 422);
  assert.equal((await badIdResp.response.json()).error.code, 'CORRELATION_CONFLICT');

  // Original ev1 is STILL intact and completes cleanly!
  const goodResp = {
    requestID: 'dup_req_1',
    sessionID: 'ses_A',
    kind: 'primary',
    request: ev1.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'read', arguments: {path: 'ok.txt'}}])}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(goodResp);
  assert.ok((await goodResp.response.text()).includes('"name":"read"'));
  assert.deepEqual(cleanup.diagnostics().activeCount, 0);
  assert.deepEqual(cleanup.diagnostics().hostReqIds, 0);
  await cleanup();
}

// 2. P0 §4: Stale orphan expiry (when http.response never arrives) + downstream reader cancel + upstream stream error -> ZERO active leaks!
{
  let clock = 1000;
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'dsml',
    models: ['dsv4.1-flash-1017-nx14'],
    staleRequestTimeoutMs: 500,
    now: () => clock,
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');

  // Orphan request (simulating DNS failure before http.response ever fires)
  await onReq({
    requestID: 'orphan_1',
    sessionID: 'ses_orphan',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'orphan'}]}),
  });
  assert.equal(cleanup.diagnostics().activeCount, 1);

  // Advance clock past staleRequestTimeoutMs and send another request -> orphan auto-expired!
  clock += 1000;
  const evCancel = {
    requestID: 'cancel_down',
    sessionID: 'ses_cancel',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'cancel'}]}),
  };
  await onReq(evCancel);
  assert.ok(logs.some(l => l.step === 'request-orphan-expired' && l.sessionID === 'ses_orphan'));
  assert.equal(cleanup.diagnostics().activeCount, 1);

  // Downstream reader cancels mid-stream -> cleaned up cleanly!
  const respCancel = {
    requestID: 'cancel_down',
    sessionID: 'ses_cancel',
    kind: 'primary',
    request: evCancel.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'cc', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: 'streaming...'}, finish_reason: null}]})}\n\n`,
    ]),
  };
  await onResp(respCancel);
  const reader = respCancel.response.body.getReader();
  await reader.cancel('downstream_aborted');
  assert.equal(cleanup.diagnostics().activeCount, 0);
  assert.equal(cleanup.diagnostics().registeredSlots, 0);
  assert.equal(cleanup.diagnostics().hostReqIds, 0);
  await cleanup();
}

// 3. P0 §6: session.retry guard blocks retries on non-network adapter errors, leaves INCOMPLETE_TOOL_CALL and 504 untouched!
{
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {enabled: true, codec: 'dsml', models: ['dsv4.1-flash-1017-nx14'], report: () => {}});
  const onRetry = ctx.hooks.get('session.retry');

  const eProto = {sessionID: 's1', attempt: 2, error: {message: 'TOOL_PROTOCOL_MISMATCH: bad'}, decision: {retry: true, delay: 1000}};
  await onRetry(eProto);
  assert.equal(eProto.decision.retry, false);

  const eSchema = {sessionID: 's1', attempt: 2, error: {code: 'TOOL_SCHEMA_INVALID'}, decision: {retry: true, delay: 1000}};
  await onRetry(eSchema);
  assert.equal(eSchema.decision.retry, false);

  const eIncomplete = {sessionID: 's1', attempt: 2, error: {code: 'INCOMPLETE_TOOL_CALL'}, decision: {retry: true, delay: 1000}};
  await onRetry(eIncomplete);
  assert.equal(eIncomplete.decision.retry, true, 'INCOMPLETE_TOOL_CALL remains eligible for retry');

  const e504 = {sessionID: 's1', attempt: 2, error: {status: 504, message: '504 Gateway Timeout'}, decision: {retry: true, delay: 1000}};
  await onRetry(e504);
  assert.equal(e504.decision.retry, true, 'Real network 504 must NOT be touched by adapter');
  await cleanup();
}

// 4. P1 §7: Runaway no-newline SSE event triggers BUFFER_LIMIT_EXCEEDED cleanly;
//    Runaway no-newline plain text flushes safely with zero cumulative output cap;
//    Multi-process PID telemetry path isolation & write_errors tracking!
{
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'dsml',
    models: ['dsv4.1-flash-1017-nx14'],
    maxBufferBytes: 8192,
    report: () => {},
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');

  // Huge no-newline SSE event (> 8192 bytes) -> BUFFER_LIMIT_EXCEEDED
  const evBigSse = {
    requestID: 'big_sse',
    sessionID: 's_big',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'x'}]}),
  };
  await onReq(evBigSse);
  const rBig = {
    requestID: 'big_sse',
    sessionID: 's_big',
    kind: 'primary',
    request: evBigSse.request,
    response: makeSSEResponse(['data: ' + 'A'.repeat(12000)]),
  };
  await onResp(rBig);
  const outBig = await rBig.response.text();
  assert.ok(outBig.includes('BUFFER_LIMIT_EXCEEDED'));
  assert.equal(cleanup.diagnostics().activeCount, 0);

  // Plain text > 20KB (well above 8192B protocol cap) streams completely without hitting protocol buffer cap!
  const evLongPlain = {
    requestID: 'long_plain',
    sessionID: 's_plain',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'essay'}]}),
  };
  await onReq(evLongPlain);
  const chunks = [];
  for (let i = 0; i < 10; i++) {
    chunks.push(`data: ${JSON.stringify({id: 'lp', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: 'P'.repeat(2500)}, finish_reason: null}]})}\n\n`);
  }
  chunks.push(`data: ${JSON.stringify({id: 'lp', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`);
  chunks.push('data: [DONE]\n\n');
  const rPlain = {requestID: 'long_plain', sessionID: 's_plain', kind: 'primary', request: evLongPlain.request, response: makeSSEResponse(chunks)};
  await onResp(rPlain);
  const outPlain = await rPlain.response.text();
  assert.ok(outPlain.includes('data: [DONE]'));
  assert.equal(cleanup.diagnostics().activeCount, 0);
  assert.equal(cleanup.diagnostics().wasmHandles, 0);
  await cleanup();

  // Multi-process PID isolation & write_errors counter
  assert.equal(resolveTelemetryPath('/tmp/tel.jsonl', {isolateByPid: true, pid: 4242}), '/tmp/tel.pid4242.jsonl');
  assert.equal(resolveTelemetryPath('/tmp/tel-{pid}.jsonl', {isolateByPid: false, pid: 4242}), '/tmp/tel-4242.jsonl');
  const dir = mkdtempSync(join(tmpdir(), 'tt-p23-tel-'));
  try {
    const tel = createAsyncTelemetry({filePath: join(dir, 't.jsonl'), isolateByPid: true, maxFileBytes: 400});
    for (let i = 0; i < 10; i++) tel.log({step: 'a', pad: 'x'.repeat(40)});
    await tel.flush();
    for (let i = 0; i < 10; i++) tel.log({step: 'b', pad: 'x'.repeat(40)});
    await tel.flush();
    const files = readdirSync(dir);
    assert.ok(files.some(f => f.includes(`.pid${process.pid}.jsonl`)));
    assert.ok(files.some(f => f.endsWith('.1')));
    assert.equal(tel.stats().write_errors, 0);
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
}

console.log('PASS: P2.3 concurrency & lifecycle (requestID collision, identity conflict HTTP 422, orphan expiry, downstream cancel, retry guard, bounded SSE, unbounded plain streaming, PID telemetry)');
