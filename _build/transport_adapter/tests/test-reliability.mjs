import assert from 'node:assert/strict';
import {setupTransportAdapter} from '../adapter.mjs';
import {createProtocolCodec} from '../codecs/index.mjs';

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

function makeByteSplitSSE(sseText, {step = 11} = {}) {
  const bytes = new TextEncoder().encode(sseText);
  const stream = new ReadableStream({
    start(controller) {
      for (let pos = 0; pos < bytes.length; pos += step) {
        controller.enqueue(bytes.subarray(pos, Math.min(bytes.length, pos + step)));
      }
      controller.close();
    },
  });
  return new Response(stream, {status: 200, headers: {'content-type': 'text/event-stream'}});
}

const READ_WRITE_TOOLS = [
  {type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}},
  {type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}},
];

// 1. P0: Deferred atomic commit — Call #1 is valid, Call #2 is truncated/invalid -> ZERO tool_calls emitted!
{
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'dsml',
    models: ['dsv4.1-flash-1017-nx14'],
    providers: ['corp_ds'],
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');

  const ev = {
    sessionID: 'ses_atomic',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: READ_WRITE_TOOLS, messages: [{role: 'user', content: 'do 2 calls'}]}),
  };
  await onReq(ev);

  // Call #1 complete & valid, Call #2 missing closing tag (simulating late stream failure!)
  const partialTwoCalls =
    '<｜DSML｜function_calls>\n'
    + '<｜DSML｜invoke name="read"><｜DSML｜parameter name="path" string="true">a.txt</｜DSML｜parameter></｜DSML｜invoke>\n'
    + '<｜DSML｜invoke name="write"><｜DSML｜parameter name="path" string="true">b.txt</｜DSML｜parameter><｜DSML｜parameter name="content" string="true">half...';
  const sse =
    `data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: partialTwoCalls}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const respEv = {sessionID: 'ses_atomic', kind: 'primary', request: ev.request, response: makeByteSplitSSE(sse)};
  await onResp(respEv);
  const out = await respEv.response.text();
  assert.equal(out.includes('"tool_calls"'), false, 'MUST NOT emit Call #1 when Call #2 is incomplete!');
  assert.equal(out.includes('[DONE]'), false);
  assert.ok(out.includes('INCOMPLETE_TOOL_CALL'));
  const summary = logs.find(l => l.step === 'response-stream-summary');
  assert.equal(summary.outcome, 'INCOMPLETE_TOOL_CALL');
  await cleanup();
}

// 2. P0: Silent failure eliminated — DSML under Sentinel codec fails with TOOL_PROTOCOL_MISMATCH (NOT finish_reason:stop!)
{
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'sentinel',
    models: ['dsv4.1-flash-1017-nx14'],
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');
  const ev = {
    sessionID: 'ses_mismatch',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: READ_WRITE_TOOLS, messages: [{role: 'user', content: 'read'}]}),
  };
  await onReq(ev);
  const dsmlOutput = '<｜DSML｜function_calls><｜DSML｜invoke name="read"><｜DSML｜parameter name="path" string="true">probe.txt</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜function_calls>';
  const sse =
    `data: ${JSON.stringify({id: 'c2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsmlOutput}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const respEv = {sessionID: 'ses_mismatch', kind: 'primary', request: ev.request, response: makeByteSplitSSE(sse)};
  await onResp(respEv);
  const out = await respEv.response.text();
  assert.ok(out.includes('TOOL_PROTOCOL_MISMATCH'));
  assert.equal(out.includes('"finish_reason":"stop"'), false);
  assert.equal(out.includes('[DONE]'), false);
  await cleanup();
}

// 3. P0: Strict SSE EOF check — finish_reason:"length" or unterminated SSE line MUST NOT succeed!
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
  const ev = {
    sessionID: 'ses_len',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: READ_WRITE_TOOLS, messages: [{role: 'user', content: 'write'}]}),
  };
  await onReq(ev);
  const sse =
    `data: ${JSON.stringify({id: 'c3', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: '<｜DSML｜function_calls><｜DSML｜invoke name="write">...'}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c3', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'length'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const respEv = {sessionID: 'ses_len', kind: 'primary', request: ev.request, response: makeByteSplitSSE(sse)};
  await onResp(respEv);
  const out = await respEv.response.text();
  assert.ok(out.includes('INCOMPLETE_TOOL_CALL'));
  assert.equal(out.includes('[DONE]'), false);
  await cleanup();
}

// 4. P0: NO unsafe FIFO guessing — if http.response lacks Request/Signal correlation, fail closed (502 CORRELATION_UNAVAILABLE)!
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
  const ev = {
    sessionID: 'ses_nofifo',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: READ_WRITE_TOOLS, messages: [{role: 'user', content: 'read'}]}),
  };
  await onReq(ev);
  const respEv = {
    sessionID: 'ses_nofifo',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    // Intentionally omit e.request to verify fail-closed behavior instead of unsafe FIFO guessing!
    response: makeByteSplitSSE('data: [DONE]\n\n'),
  };
  await onResp(respEv);
  assert.equal(respEv.response.status, 502);
  const body = await respEv.response.json();
  assert.equal(body.error.code, 'CORRELATION_UNAVAILABLE');
  assert.ok(logs.some(l => l.step === 'correlation-miss' && l.code === 'CORRELATION_UNAVAILABLE'));
  await cleanup();
}

// 5. P1: Bounded buffer limit prevents OOM on runaway stream
{
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    codec: 'dsml',
    models: ['dsv4.1-flash-1017-nx14'],
    maxBufferBytes: 4096,
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');
  const ev = {
    sessionID: 'ses_oom',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: READ_WRITE_TOOLS, messages: [{role: 'user', content: 'huge'}]}),
  };
  await onReq(ev);
  const huge = 'X'.repeat(6000);
  const sse =
    `data: ${JSON.stringify({id: 'c4', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: huge}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c4', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const respEv = {sessionID: 'ses_oom', kind: 'primary', request: ev.request, response: makeByteSplitSSE(sse, {step: 256})};
  await onResp(respEv);
  const out = await respEv.response.text();
  assert.ok(out.includes('buffer_limit_exceeded'));
  assert.equal(out.includes('[DONE]'), false);
  await cleanup();
}

// 6. Concurrent out-of-order requests on SAME session & across sessions correlate strictly via request_ref / signal_ref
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

  const ac1 = new AbortController();
  const ac2 = new AbortController();
  const ev1 = {
    sessionID: 'same_ses',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_WRITE_TOOLS[0]], messages: [{role: 'user', content: '1'}]}, {signal: ac1.signal}),
  };
  const ev2 = {
    sessionID: 'same_ses',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_WRITE_TOOLS[1]], messages: [{role: 'user', content: '2'}]}, {signal: ac2.signal}),
  };
  await onReq(ev1);
  await onReq(ev2);

  // Return ev2 FIRST (out of order!), with ev2 carrying only `write` tool, ev1 carrying only `read` tool!
  const sse2 =
    `data: ${JSON.stringify({id: 'c_2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'write', arguments: {path: 'w.txt', content: 'ok'}}])}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c_2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const r2 = {sessionID: 'same_ses', kind: 'primary', request: ev2.request, response: makeByteSplitSSE(sse2)};
  await onResp(r2);
  const out2 = await r2.response.text();
  assert.ok(out2.includes('"name":"write"'), 'Out-of-order response 2 must match ev2 schema (write), NOT ev1 (read)!');

  // Return ev1 SECOND, using a distinct request wrapper sharing the same AbortSignal to test signal_ref correlation!
  const sse1 =
    `data: ${JSON.stringify({id: 'c_1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'read', arguments: {path: 'r.txt'}}])}, finish_reason: null}]})}\n\n`
    + `data: ${JSON.stringify({id: 'c_1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`
    + 'data: [DONE]\n\n';
  const clonedReq1 = {url: ev1.request.url, method: 'POST', signal: ev1.request.signal};
  const r1 = {sessionID: 'same_ses', kind: 'primary', request: clonedReq1, response: makeByteSplitSSE(sse1)};
  await onResp(r1);
  const out1 = await r1.response.text();
  assert.ok(out1.includes('"name":"read"'));
  assert.ok(logs.some(l => l.step === 'response-stream-attached' && l.correlation === 'request_ref'));
  assert.ok(logs.some(l => l.step === 'response-stream-attached' && l.correlation === 'signal_ref'));
  assert.equal(JSON.stringify(logs).includes('never-log-this-secret'), false);
  await cleanup();
}

console.log('PASS: P0/P1 reliability (atomic deferred commit, no silent mismatch, strict EOF, fail-closed correlation without FIFO, bounded buffer, out-of-order same-session isolation)');
