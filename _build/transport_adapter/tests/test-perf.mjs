// P1 §7: Performance & memory benchmark across 32K, 100K, and 200K history contexts.
// Measures rewrite_ms, TTFB, peak RSS, peak protocol buffer bytes, and confirms zero leaked contexts.
import assert from 'node:assert/strict';
import {performance} from 'node:perf_hooks';
import {setupTransportAdapter} from '../adapter.mjs';
import {createProtocolCodec} from '../codecs/registry.mjs';

function makeMockCtx() {
  const hooks = new Map();
  return {
    hooks,
    session: {async hook(name, fn) { hooks.set(`session.${name}`, fn); return {dispose() {}}; }},
    tool: {async hook(name, fn) { hooks.set(`tool.${name}`, fn); return {dispose() {}}; }},
  };
}

const TOOLS = [
  {type: 'function', function: {name: 'read', parameters: {type: 'object', properties: {path: {type: 'string'}}, required: ['path']}}},
  {type: 'function', function: {name: 'write', parameters: {type: 'object', properties: {path: {type: 'string'}, content: {type: 'string'}}, required: ['path', 'content']}}},
];

function buildLargeHistory(targetChars) {
  const msgs = [{role: 'system', content: 'Agent system prompt.'}];
  let total = 20;
  let i = 0;
  while (total < targetChars) {
    const id = `call_hist_${i}`;
    const body = `// historical file chunk ${i}\n` + 'x'.repeat(2000);
    msgs.push({
      role: 'assistant',
      content: null,
      tool_calls: [{id, type: 'function', function: {name: 'read', arguments: JSON.stringify({path: `src/f_${i}.py`})}}],
    });
    msgs.push({role: 'tool', tool_call_id: id, content: body});
    total += body.length + 120;
    i++;
  }
  msgs.push({role: 'user', content: 'Continue task.'});
  return msgs;
}

const ctx = makeMockCtx();
const summaries = [];
const cleanup = await setupTransportAdapter(ctx, {
  enabled: true,
  codec: 'dsml',
  models: ['dsv4.1-flash-1017-nx14'],
  report: r => { if (r.step === 'response-stream-summary') summaries.push(r); },
});
const onReq = ctx.hooks.get('session.http.request');
const onResp = ctx.hooks.get('session.http.response');
const dsml = createProtocolCodec('dsml');
const results = [];

for (const historyChars of [32000, 100000, 200000]) {
  const msgs = buildLargeHistory(historyChars);
  const req = new Request('https://internal-gw.local/v1/chat/completions', {
    method: 'POST',
    headers: {'content-type': 'application/json'},
    body: JSON.stringify({model: 'dsv4.1-flash-1017-nx14', stream: true, tools: TOOLS, messages: msgs}),
    duplex: 'half',
  });
  const t0 = performance.now();
  const ev = {requestID: `perf_${historyChars}`, sessionID: `ses_${historyChars}`, kind: 'primary', model: {providerID: 'corp_ds', id: 'dsv4.1-flash-1017-nx14'}, request: req};
  await onReq(ev);
  const rewriteMs = Math.round((performance.now() - t0) * 100) / 100;

  const payload = 'def f():\n    return 1\n'.repeat(600); // ~13KB code payload
  const wire = 'Writing file...\n' + dsml.formatTurnCalls([{name: 'write', arguments: {path: 'out.py', content: payload}}]);
  const enc = new TextEncoder();
  const sseStream = new ReadableStream({
    start(controller) {
      for (let p = 0; p < wire.length; p += 1024) {
        controller.enqueue(enc.encode(`data: ${JSON.stringify({id: 'p', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', content: wire.slice(p, p + 1024)}, finish_reason: null}]})}\n\n`));
      }
      controller.enqueue(enc.encode(`data: ${JSON.stringify({id: 'p', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}]})}\n\n`));
      controller.enqueue(enc.encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  const tResp0 = performance.now();
  const rEv = {requestID: `perf_${historyChars}`, sessionID: `ses_${historyChars}`, kind: 'primary', request: ev.request, response: new Response(sseStream, {status: 200, headers: {'content-type': 'text/event-stream'}})};
  await onResp(rEv);
  const reader = rEv.response.body.getReader();
  const first = await reader.read();
  const ttfbMs = Math.round((performance.now() - tResp0) * 100) / 100;
  assert.equal(first.done, false);
  while (!(await reader.read()).done) {}
  const last = summaries.at(-1);
  results.push({
    history_chars: historyChars,
    rewrite_ms: rewriteMs,
    ttfb_ms: ttfbMs,
    peak_buffered_bytes: last.peak_buffered_bytes,
    rss_mb: last.rss_mb,
    active_after: cleanup.diagnostics().activeCount,
    cleanup_ok: last.cleanup_ok,
  });
  assert.equal(cleanup.diagnostics().activeCount, 0);
  assert.equal(last.cleanup_ok, true);
}

await cleanup();
console.log('PASS: 32K/100K/200K history performance benchmark');
console.log(JSON.stringify(results, null, 2));
