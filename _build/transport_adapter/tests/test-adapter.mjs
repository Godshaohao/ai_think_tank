import assert from 'node:assert/strict';
import {setupTransportAdapter} from '../adapter.mjs';
import {formatToolCallAsText} from '../protocol.mjs';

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
    headers: {'content-type': 'application/json', authorization: 'Bearer super-secret-key'},
    body: JSON.stringify(body),
    duplex: 'half',
    signal,
  });
}

function makeSSEResponse(lines, {delayMs = 0} = {}) {
  const enc = new TextEncoder();
  const stream = new ReadableStream({
    async start(controller) {
      for (const line of lines) {
        if (delayMs > 0) await new Promise(r => setTimeout(r, delayMs));
        controller.enqueue(enc.encode(line));
      }
      controller.close();
    },
  });
  return new Response(stream, {status: 200, headers: {'content-type': 'text/event-stream'}});
}

function extractTokenFromBody(body) {
  const sys = body.messages?.[0]?.content ?? '';
  const m = sys.match(/<<<TT_CALL_([0-9a-f]{8})>>>/);
  return m ? m[1] : null;
}

const logs = [];
const ctx = makeMockCtx();
const cleanup = await setupTransportAdapter(ctx, {
  enabled: true,
  models: ['dsv4.1-flash-1017-nx14'],
  providers: ['corp_ds'],
  requestKinds: ['primary'],
  report: row => logs.push(row),
});

const onReq = ctx.hooks.get('session.http.request');
const onResp = ctx.hooks.get('session.http.response');

// 1. Concurrent 2 Chiefs + 2 Subagents with DISTINCT tool schemas (interleaved async responses!)
{
  const actors = [
    {
      sid: 'chief_A', agent: 'chief', toolName: 'subagent_a', argKey: 'spec', argVal: 'docs/A.md', delayMs: 25,
      tools: [{type: 'function', function: {name: 'subagent_a', parameters: {type: 'object', properties: {spec: {type: 'string'}}, required: ['spec']}}}],
    },
    {
      sid: 'chief_B', agent: 'chief', toolName: 'subagent_b', argKey: 'spec', argVal: 'docs/B.md', delayMs: 5,
      tools: [{type: 'function', function: {name: 'subagent_b', parameters: {type: 'object', properties: {spec: {type: 'string'}}, required: ['spec']}}}],
    },
    {
      sid: 'builder_1', agent: 'builder', toolName: 'write', argKey: 'content', argVal: 'print("B1")', delayMs: 15,
      tools: [{type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}}],
    },
    {
      sid: 'builder_2', agent: 'builder', toolName: 'shell', argKey: 'command', argVal: 'pytest -q', delayMs: 10,
      tools: [{type: 'function', function: {name: 'shell', parameters: {type: 'object', properties: {command: {type: 'string'}}, required: ['command']}}}],
    },
  ];

  const reqEvents = [];
  for (const a of actors) {
    const ev = {
      sessionID: a.sid,
      agent: a.agent,
      kind: 'primary',
      model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
      request: makePostRequest({
        model: 'dsv4.1-flash-1017-nx14',
        stream: true,
        tools: a.tools,
        messages: [{role: 'user', content: `Task for ${a.sid}`}],
      }),
    };
    await onReq(ev);
    const sentBody = JSON.parse(await ev.request.clone().text());
    assert.equal('tools' in sentBody, false, `${a.sid} tools must be stripped`);
    const tok = extractTokenFromBody(sentBody);
    assert.ok(tok, `${a.sid} must have unique random sentinel token`);
    reqEvents.push({actor: a, ev, tok});
  }

  // All 4 tokens must be unique
  assert.equal(new Set(reqEvents.map(x => x.tok)).size, 4);

  // Fire all 4 responses concurrently out-of-order and verify ZERO cross-talk!
  await Promise.all(reqEvents.map(async ({actor, ev, tok}) => {
    const args = actor.toolName === 'write'
      ? {path: 'b1.py', content: actor.argVal}
      : {[actor.argKey]: actor.argVal};
    const wire = formatToolCallAsText(actor.toolName, args, tok);
    const respEv = {
      sessionID: actor.sid,
      agent: actor.agent,
      kind: 'primary',
      model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
      request: ev.request,
      response: makeSSEResponse([
        `data: ${JSON.stringify({id: `id_${actor.sid}`, object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
        `data: ${JSON.stringify({id: `id_${actor.sid}`, object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
        'data: [DONE]\n\n',
      ], {delayMs: actor.delayMs}),
    };
    await onResp(respEv);
    const text = await respEv.response.text();
    const chunks = text.split('\n\n').filter(l => l.startsWith('data: {')).map(l => JSON.parse(l.slice(6)));
    const tc = chunks.flatMap(c => c.choices ?? []).flatMap(ch => ch.delta?.tool_calls ?? []);
    assert.equal(tc[0].function.name, actor.toolName, `${actor.sid} got wrong tool!`);
    const parsedArgs = JSON.parse(tc.map(x => x.function?.arguments ?? '').join(''));
    assert.equal(parsedArgs[actor.argKey], actor.argVal, `${actor.sid} args cross-contaminated!`);
  }));

  // Confirm all 4 correlated via exact request_ref
  const attached = logs.filter(l => l.step === 'response-stream-attached');
  assert.equal(attached.length, 4);
  assert.ok(attached.every(l => l.correlation === 'request_ref'));
}

// 2. Non-target model, non-target provider, and kind=title MUST NOT be touched
{
  const untouchedCases = [
    {kind: 'primary', model: {providerID: 'corp_ds', id: 'gpt-4o-normal'}},
    {kind: 'primary', model: {providerID: 'other_provider', id: 'dsv4.1-flash-1017-nx14'}},
    {kind: 'title', model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'}},
  ];
  for (const c of untouchedCases) {
    const origReq = makePostRequest({
      model: c.model.id,
      stream: true,
      tools: [{type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {}}}}],
      messages: [{role: 'user', content: 'hi'}],
    });
    const ev = {sessionID: 'ses_pass', kind: c.kind, model: c.model, request: origReq};
    await onReq(ev);
    assert.equal(ev.request, origReq, 'Non-target request must keep exact Request instance (zero tee overhead)');
  }
}

// 3. Upstream HTTP 504 passes through untouched (never masked as 200)
{
  const ev = {
    sessionID: 'ses_504',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({
      model: 'dsv4.1-flash-1017-nx14',
      stream: true,
      tools: [{type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}}],
      messages: [{role: 'user', content: 'read'}],
    }),
  };
  await onReq(ev);
  const errResp = new Response('{"error":"504 Gateway Timeout"}', {status: 504, headers: {'content-type': 'application/json'}});
  const respEv = {sessionID: 'ses_504', kind: 'primary', request: ev.request, response: errResp};
  await onResp(respEv);
  assert.equal(respEv.response.status, 504);
}

// 4. Mid-stream disconnect emits INCOMPLETE_TOOL_CALL without finish_reason:tool_calls or [DONE]
{
  const ev = {
    sessionID: 'ses_cut',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({
      model: 'dsv4.1-flash-1017-nx14',
      stream: true,
      tools: [{type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}}],
      messages: [{role: 'user', content: 'write'}],
    }),
  };
  await onReq(ev);
  const tok = extractTokenFromBody(JSON.parse(await ev.request.clone().text()));
  const respEv = {
    sessionID: 'ses_cut',
    kind: 'primary',
    request: ev.request,
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'c_cut', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: `<<<TT_CALL_${tok}>>>\n{"name":"write","arguments":{"path":"half.py"}}\n<<<TT_FIELD_${tok}:content>>>\npartial`}, finish_reason: null}]})}\n\n`,
    ]),
  };
  await onResp(respEv);
  const raw = await respEv.response.text();
  assert.ok(raw.includes('INCOMPLETE_TOOL_CALL'));
  assert.equal(raw.includes('[DONE]'), false);
  assert.equal(raw.includes('"finish_reason":"tool_calls"'), false);
  const summary = logs.find(l => l.step === 'response-stream-summary' && l.sessionID === 'ses_cut');
  assert.equal(summary.upstream_stream_ok, false);
  assert.equal(summary.local_synthesis_ok, false);
  assert.equal(summary.incomplete_abort, true);
}

// 5. AbortController cancellation cleans up pending state and logs abort; never leaks secret Authorization header
{
  const ac = new AbortController();
  const ev = {
    sessionID: 'ses_abort',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({
      model: 'dsv4.1-flash-1017-nx14',
      stream: true,
      tools: [{type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}}],
      messages: [{role: 'user', content: 'read'}],
    }, {signal: ac.signal}),
  };
  await onReq(ev);
  ac.abort('user_cancelled');
  assert.ok(logs.some(l => l.step === 'request-aborted' && l.sessionID === 'ses_abort'));
  assert.equal(JSON.stringify(logs).includes('super-secret-key'), false, 'Secrets must NEVER appear in logs');
}

// 6. Fallback correlation when host does NOT pass e.request on http.response
{
  const ev = {
    sessionID: 'ses_fallback',
    kind: 'primary',
    model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'},
    request: makePostRequest({
      model: 'dsv4.1-flash-1017-nx14',
      stream: true,
      tools: [{type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}}],
      messages: [{role: 'user', content: 'read'}],
    }),
  };
  await onReq(ev);
  const tok = extractTokenFromBody(JSON.parse(await ev.request.clone().text()));
  const wire = formatToolCallAsText('read', {path: 'f.txt'}, tok);
  const respEv = {
    sessionID: 'ses_fallback',
    kind: 'primary',
    response: makeSSEResponse([
      `data: ${JSON.stringify({id: 'c_fb', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: wire}, finish_reason: null}]})}\n\n`,
      `data: ${JSON.stringify({id: 'c_fb', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`,
      'data: [DONE]\n\n',
    ]),
  };
  await onResp(respEv);
  const raw = await respEv.response.text();
  assert.ok(raw.includes('"name":"read"'));
  assert.ok(logs.some(l => l.step === 'response-stream-attached' && l.sessionID === 'ses_fallback' && l.correlation === 'session_kind_queue'));
}

await cleanup();
console.log('PASS: adapter concurrency (2 Chiefs + 2 Subagents), correlation, non-target passthrough, 504 preserve, abort, secret hygiene');
