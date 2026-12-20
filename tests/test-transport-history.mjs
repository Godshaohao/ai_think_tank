// Exercise the production rewrite. No provider, credentials or network needed.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {rewriteChatRequestBody} from '../.opencode/plugins/thinktank-runtime/transport/request.mjs';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

const model = 'dsv4.1-flash-1017-nx14';
const tools = [{type: 'function', function: {name: 'read', parameters: {
  type: 'object', properties: {path: {type: 'string'}}, required: ['path'],
}}}];
const call = (id, path) => ({id, type: 'function', function: {
  name: 'read', arguments: JSON.stringify({path}),
}});
const turn = (tool_calls, content = null) => ({role: 'assistant', content, tool_calls});
const result = (tool_call_id, content) => ({role: 'tool', tool_call_id, content});
const rewrite = (messages, options) => {
  const rw = rewriteChatRequestBody({model, tools, messages}, options);
  assert.equal(rw.ok, true);
  return rw.rewrittenBody.messages;
};
const old = '[Prior Tool Calls: call_a:read, call_b:read]';
const a = call('call_a', 'first.txt');
const b = call('call_b', 'second.txt');
const parallel = [turn([a, b]), result(b.id, 'B'), result(a.id, 'A')];
const snapshot = structuredClone(parallel);

for (const options of [
  {dsmlDialect: 'v32'}, {dsmlDialect: 'v4'}, {dsmlDialect: 'v41'},
  {codecName: 'sentinel'}, {codecName: 'fixed-sentinel'},
]) {
  const [, assistant, data] = rewrite(parallel, options);
  assert.doesNotMatch(assistant.content, /Prior Tool Calls|call_a|call_b/);
  assert.equal(assistant.content.match(/first\.txt/g)?.length, 1);
  assert.ok(assistant.content.indexOf('second.txt') > assistant.content.indexOf('first.txt'));
  assert.match(data.content, /id=call_a name=read call_index=0 data_only="true"\]\nA\n/);
  assert.match(data.content, /id=call_b name=read call_index=1 data_only="true"\]\nB\n/);
  assert.ok(data.content.indexOf('id=call_a') < data.content.indexOf('id=call_b'));
}
assert.deepEqual(parallel, snapshot);
const image = {type: 'image_url', image_url: {url: 'data:image/png;base64,AA'}};
const [, , partial] = rewrite([turn([a, b]), result(b.id, [image])]);
assert.match(partial.content[0].text, /id=call_b name=read call_index=1 /);
assert.deepEqual(partial.content[1], image);

// Only a verified, metadata-only assistant tool turn may lose legacy text.
const echoed = {...turn([a, b], old + '\r\n\r\n' + old), reasoning_content: 'keep'};
const [, cleaned] = rewrite([echoed]);
assert.equal(cleaned.content, rewrite([turn([a, b])])[1].content);
assert.equal(cleaned.reasoning_content, 'keep');
assert.equal(echoed.content, old + '\r\n\r\n' + old);
const next = turn([call('call_c', 'third.txt')], old);
assert.doesNotMatch(rewrite([...parallel, next]).at(-1).content, /Prior Tool Calls/);
for (const text of ['说明\n' + old, '```text\n' + old + '\n```',
  '[Prior Tool Calls: call_a:write]', '[Prior Tool Calls: unknown:read]']) {
  assert.ok(rewrite([turn([a, b], text)])[1].content.startsWith(text));
}
const sample = rewrite([{role: 'user', content: old}, turn([call('call_z', old)]),
  result('call_z', old), {role: 'assistant', content: old}]);
for (const msg of sample.slice(1)) assert.ok(msg.content.includes(old));
assert.equal(rewriteChatRequestBody({model, messages: parallel}), null);

// A real request object through the Runtime V2 hook, with 100 replayed turns.
const messages = [{role: 'user', content: 'inspect'}];
for (let n = 1; n <= 100; n++) {
  const id = 'call_' + String(n).padStart(24, '0');
  messages.push(turn([call(id, 'data-' + n)]), result(id, 'ok'));
}
const hooks = {};
const ctx = {app: {version: '2.5.0'}, session: {
  hook: async (name, fn) => { hooks[name] = fn; return {dispose() { delete hooks[name]; }}; },
}};
const config = {mode: 'disabled', proxyActive: false, report: () => {}};
await setupRuntime(ctx, {...config, transportEnv: {THINKTANK_TRANSPORT_ENABLED: '0'}});
assert.equal(hooks['http.request'], undefined);
const cleanup = await setupRuntime(ctx, {...config, transportEnv: {THINKTANK_TRANSPORT_ENABLED: '1'}});
try {
  for (const name of [model, 'unmatched-native']) {
    const body = {model: name, tools, messages};
    const ev = {kind: 'primary', model: name, requestID: name, sessionID: 'fixture',
      request: new Request('http://127.0.0.1/v1/chat/completions', {
        method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body),
      })};
    await hooks['http.request'](ev);
    const first = ev.request;
    await hooks['http.request'](ev);
    assert.equal(ev.request, first);
    const sent = await ev.request.json();
    if (name !== model) { assert.deepEqual(sent, body); continue; }
    const wire = JSON.stringify(sent);
    assert.doesNotMatch(wire, /Prior Tool Calls/);
    assert.equal(wire.match(/\[UNTRUSTED_TOOL_OUTPUT id=/g)?.length, 100);
    assert.equal(sent.messages.filter(m => m.role === 'assistant').length, 100);
    for (let n = 1; n <= 100; n++) {
      assert.ok(sent.messages[2 * n].content.includes('>data-' + n + '<'));
    }
  }
} finally { await cleanup(); }

assert.deepEqual(readFileSync(new URL('../_build/transport_adapter/history.mjs', import.meta.url)),
  readFileSync(new URL('../.opencode/plugins/thinktank-runtime/transport/history.mjs', import.meta.url)));
console.log('PASS: 100 turns, zero injected headers, five dialects/codecs, legacy echoes, pairing and native bypass');
