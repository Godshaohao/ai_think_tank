import assert from 'node:assert/strict';
import {mkdtempSync, readdirSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupTransportAdapter} from '../adapter.mjs';
import {createProtocolCodec} from '../codecs/index.mjs';
import {createAsyncTelemetry} from '../telemetry.mjs';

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

function makeSSEResponse(chunks, {delayMs = 0} = {}) {
  const enc = new TextEncoder();
  const stream = new ReadableStream({
    async start(controller) {
      for (const c of chunks) {
        if (delayMs > 0) await new Promise(r => setTimeout(r, delayMs));
        controller.enqueue(enc.encode(c));
      }
      controller.close();
    },
  });
  return new Response(stream, {status: 200, headers: {'content-type': 'text/event-stream'}});
}

const READ_TOOL = {type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}};
const WRITE_TOOL = {type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}};

// 1. P0: Shared AbortSignal across TWO concurrent requests -> NEVER cross-correlates!
//    - With Request ref / host requestID: resolves cleanly.
//    - Without Request ref when 2 requests share the same Signal: fails closed with CORRELATION_AMBIGUOUS!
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
  const sharedAC = new AbortController();

  const req1 = makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: '1'}]});
  const req2 = makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [WRITE_TOOL], messages: [{role: 'user', content: '2'}]});
  // Force exact shared AbortSignal reference (simulating a host sharing one session AbortSignal across requests)
  Object.defineProperty(req1, 'signal', {value: sharedAC.signal, configurable: true});
  Object.defineProperty(req2, 'signal', {value: sharedAC.signal, configurable: true});
  const ev1 = {
    sessionID: 'ses_shared',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: req1,
  };
  const ev2 = {
    sessionID: 'ses_shared',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: req2,
  };
  await onReq(ev1);
  await onReq(ev2);

  // Ambiguous response carrying ONLY the shared raw AbortSignal (no Request ref, no requestID) -> MUST fail closed!
  const ambRespEv = {
    sessionID: 'ses_shared',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: {url: ev1.request.url, method: 'POST', signal: sharedAC.signal},
    response: makeSSEResponse(['data: [DONE]\n\n']),
  };
  await onResp(ambRespEv);
  assert.equal(ambRespEv.response.status, 502);
  const ambJson = await ambRespEv.response.json();
  assert.equal(ambJson.error.code, 'CORRELATION_AMBIGUOUS');
  assert.equal(ambJson.error.type, 'adapter.infrastructure');

  // Both original ev1 & ev2 MUST STILL be intact (no premature double-decrement or deletion!)
  const dsml = createProtocolCodec('dsml');
  const r2 = {
    sessionID: 'ses_shared',
    kind: 'primary',
    request: ev2.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'c2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'write', arguments: {path: 'w.py', content: 'ok'}}])}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'c2', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(r2);
  assert.ok((await r2.response.text()).includes('"name":"write"'));

  // Duplicate http.response hook on already-consumed r2 -> idempotently ignored (no double transform, no 502!)
  const beforeDupCount = logs.filter(l => l.step === 'response-duplicate-ignored').length;
  await onResp(r2);
  assert.equal(logs.filter(l => l.step === 'response-duplicate-ignored').length, beforeDupCount + 1);

  await cleanup();
}

// 2. P0: One request cancels while another continues untouched; single Agent failure never interrupts sibling Agents!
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

  const acCancel = new AbortController();
  const acOk = new AbortController();
  const evCancel = {
    sessionID: 'builder_cancel',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'c'}]}, {signal: acCancel.signal}),
  };
  const evFail = {
    sessionID: 'builder_proto_fail',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'f'}]}),
  };
  const evOk = {
    sessionID: 'builder_ok',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [WRITE_TOOL], messages: [{role: 'user', content: 'ok'}]}, {signal: acOk.signal}),
  };
  await onReq(evCancel);
  await onReq(evFail);
  await onReq(evOk);

  acCancel.abort('user_stop');

  // builder_proto_fail emits schema-invalid call -> gets protocol.schema_invalid (NOT provider.transport!)
  const rFail = {
    sessionID: 'builder_proto_fail',
    kind: 'primary',
    request: evFail.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'cf', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: '<|DSML|calls><|DSML|invoke name="read"></|DSML|invoke></|DSML|calls>'}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'cf', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(rFail);
  const outFail = await rFail.response.text();
  assert.ok(outFail.includes('"type":"protocol.schema_invalid"'));
  assert.ok(outFail.includes('"code":"TOOL_SCHEMA_INVALID"'));

  // builder_ok completes completely unaffected!
  const rOk = {
    sessionID: 'builder_ok',
    kind: 'primary',
    request: evOk.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'co', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'write', arguments: {path: 'ok.py', content: '1'}}])}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'co', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(rOk);
  assert.ok((await rOk.response.text()).includes('"name":"write"'));
  const finalSummary = logs.find(l => l.step === 'response-stream-summary' && l.sessionID === 'builder_ok');
  assert.equal(finalSummary.active_requests, 0);
  assert.equal(finalSummary.cleanup_ok, true);
  await cleanup();
}

// 3. P0: tool_choice="none" forbids tool execution; parallel_tool_calls=false rejects 2 calls
{
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {enabled: true, codec: 'dsml', models: ['dsv4.1-flash-1017-nx14'], report: () => {}});
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');
  const dsml = createProtocolCodec('dsml');

  const evNone = {
    sessionID: 'ses_tc_none',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], tool_choice: 'none', messages: [{role: 'user', content: 'no tools'}]}),
  };
  await onReq(evNone);
  const rNone = {
    sessionID: 'ses_tc_none',
    kind: 'primary',
    request: evNone.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'cn', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'read', arguments: {path: 'a.txt'}}])}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'cn', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(rNone);
  const outNone = await rNone.response.text();
  assert.ok(outNone.includes('tool_choice_none_violation'));
  assert.equal(outNone.includes('"tool_calls"'), false);

  const evNoPar = {
    sessionID: 'ses_nopar',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], parallel_tool_calls: false, messages: [{role: 'user', content: 'one'}]}),
  };
  await onReq(evNoPar);
  const rNoPar = {
    sessionID: 'ses_nopar',
    kind: 'primary',
    request: evNoPar.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'cp', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: dsml.formatTurnCalls([{name: 'read', arguments: {path: 'a.txt'}}, {name: 'read', arguments: {path: 'b.txt'}}])}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'cp', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(rNoPar);
  assert.ok((await rNoPar.response.text()).includes('parallel_tool_calls_forbidden'));
  await cleanup();
}

// 4. P1: Live plain-text streaming — first text chunk arrives BEFORE upstream closes!
{
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {enabled: true, codec: 'dsml', models: ['dsv4.1-flash-1017-nx14'], report: () => {}});
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');

  const ev = {
    sessionID: 'ses_live',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: 'chat'}]}),
  };
  await onReq(ev);

  let releaseSecond;
  const gate = new Promise(r => { releaseSecond = r; });
  const enc = new TextEncoder();
  const slowStream = new ReadableStream({
    async start(controller) {
      controller.enqueue(enc.encode(`data: ${JSON.stringify({id: 'cl', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: 'Hello streaming world! This arrives live before EOF.\n'}, finish_reason: null}]})}\n\n`));
      await gate;
      controller.enqueue(enc.encode(`data: ${JSON.stringify({id: 'cl', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {content: 'Second part.\n'}, finish_reason: null}]})}\n\n`));
      controller.enqueue(enc.encode(`data: ${JSON.stringify({id: 'cl', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`));
      controller.enqueue(enc.encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  const respEv = {sessionID: 'ses_live', kind: 'primary', request: ev.request, response: new Response(slowStream, {status: 200, headers: {'content-type': 'text/event-stream'}})};
  await onResp(respEv);
  const reader = respEv.response.body.getReader();
  const first = await reader.read();
  assert.equal(first.done, false);
  assert.ok(new TextDecoder().decode(first.value).includes('Hello streaming world!'), 'Plain text MUST stream live BEFORE upstream EOF!');
  releaseSecond();
  while (!(await reader.read()).done) {}
  await cleanup();
}

// 5. P1/P2: 4 Chiefs + 8 Subagents concurrent + Multi-Model/Multi-Provider profiles + 100-turn zero-leak loop
{
  const logs = [];
  const ctx = makeMockCtx();
  const cleanup = await setupTransportAdapter(ctx, {
    enabled: true,
    profiles: [
      {provider: 'corp_ds', model: 'dsv4.1-flash-1017-nx14', mode: 'text-tool', codec: 'dsml'},
      {provider: 'corp_alt', model: 'alt-buffered', mode: 'text-tool', codec: 'fixed-sentinel'},
      {provider: 'corp_ok', model: 'gpt-4o-normal', mode: 'native'},
    ],
    report: r => logs.push(r),
  });
  const onReq = ctx.hooks.get('session.http.request');
  const onResp = ctx.hooks.get('session.http.response');
  const dsml = createProtocolCodec('dsml');
  const sent = createProtocolCodec('fixed-sentinel');

  // 4 Chiefs + 8 Subagents = 12 concurrent requests across mixed models!
  const tasks = [];
  for (let i = 0; i < 12; i++) {
    const isAlt = i % 3 === 1;
    const isNative = i % 3 === 2;
    const prov = isNative ? 'corp_ok' : isAlt ? 'corp_alt' : 'corp_ds';
    const mod = isNative ? 'gpt-4o-normal' : isAlt ? 'alt-buffered' : 'dsv4.1-flash-1017-nx14';
    const sid = i < 4 ? `chief_${i}` : `sub_${i}`;
    tasks.push((async () => {
      const origReq = makePostRequest({model: mod, stream: true, tools: [WRITE_TOOL], messages: [{role: 'user', content: sid}]});
      const ev = {requestID: `req_${i}`, sessionID: sid, agent: i < 4 ? 'chief' : 'builder', kind: 'primary', model: {providerID: prov, id: mod}, request: origReq};
      await onReq(ev);
      if (isNative) {
        assert.equal(ev.request, origReq, 'Native model must not be touched');
        return;
      }
      const wire = isAlt
        ? sent.formatTurnCalls([{name: 'write', arguments: {path: `${sid}.txt`, content: `OK_${sid}`}}])
        : dsml.formatTurnCalls([{name: 'write', arguments: {path: `${sid}.txt`, content: `OK_${sid}`}}]);
      const rEv = {
        requestID: `req_${i}`,
        sessionID: sid,
        kind: 'primary',
        request: ev.request,
        response: makeSSEResponse([
          `data: ${JSON.stringify({id: `c_${i}`, object: 'chat.completion.chunk', created: 1, model: mod, choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
          `data: ${JSON.stringify({id: `c_${i}`, object: 'chat.completion.chunk', created: 1, model: mod, choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
          'data: [DONE]\n\n',
        ], {delayMs: (12 - i) % 5}),
      };
      await onResp(rEv);
      const out = await rEv.response.text();
      assert.ok(out.includes(`OK_${sid}`), `Cross-talk detected for ${sid}`);
    })());
  }
  await Promise.all(tasks);

  // 100 continuous turns -> verify active_requests returns strictly to 0 (no leak!)
  for (let turn = 1; turn <= 100; turn++) {
    const ev = {
      requestID: `turn_${turn}`,
      sessionID: 'ses_100',
      kind: 'primary',
      model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
      request: makePostRequest({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: [READ_TOOL], messages: [{role: 'user', content: `t${turn}`}]}),
    };
    await onReq(ev);
    const wire = dsml.formatTurnCalls([{name: 'read', arguments: {path: `f_${turn}.py`}}]);
    const rEv = {
      requestID: `turn_${turn}`,
      sessionID: 'ses_100',
      kind: 'primary',
      request: ev.request,
      response: makeSSEResponse([
        `data: ${JSON.stringify({id: `t_${turn}`, object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
        `data: ${JSON.stringify({id: `t_${turn}`, object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
        'data: [DONE]\n\n',
      ]),
    };
    await onResp(rEv);
    assert.ok((await rEv.response.text()).includes(`f_${turn}.py`));
  }
  const lastTurnSummary = logs.filter(l => l.step === 'response-stream-summary' && l.sessionID === 'ses_100').at(-1);
  assert.equal(lastTurnSummary.active_requests, 0);
  assert.equal(lastTurnSummary.correlation, 'request_id');
  await cleanup();
}

// 6. P1: Async telemetry bounded queue + size-based rotation
{
  const dir = mkdtempSync(join(tmpdir(), 'tt-tel-rot-'));
  try {
    const f = join(dir, 'tel.jsonl');
    const tel = createAsyncTelemetry({filePath: f, maxQueue: 50, maxFileBytes: 512});
    for (let i = 0; i < 15; i++) tel.log({step: 'tick', i, pad: 'x'.repeat(40)});
    await tel.flush();
    for (let i = 15; i < 30; i++) tel.log({step: 'tick', i, pad: 'x'.repeat(40)});
    await tel.flush();
    const files = readdirSync(dir);
    assert.ok(files.includes('tel.jsonl'));
    assert.ok(files.includes('tel.jsonl.1'), 'Expected rotated tel.jsonl.1 backup');
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
}

console.log('PASS: P2.2 concurrency & reliability (shared AbortSignal, duplicate hook, cancel/failure isolation, tool_choice, live text streaming, 4 Chief + 8 Subagent, 100-turn zero-leak, async telemetry rotation)');
