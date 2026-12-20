import assert from 'node:assert/strict';
import {
  ProtocolStreamParser,
  extractToolSchemas,
  formatToolCallAsText,
  generateSentinelToken,
  parseCallBlock,
  validateToolCall,
} from '../protocol.mjs';
import {rewriteChatRequestBody} from '../request.mjs';
import {IncrementalSSEParser} from '../sse.mjs';
import {createResponseTransform} from '../response.mjs';

const DYNAMIC_TOOLS = [
  {
    type: 'function',
    function: {
      name: 'write',
      description: 'Write file',
      parameters: {
        type: 'object',
        properties: {filePath: {type: 'string'}, content: {type: 'string'}},
        required: ['filePath', 'content'],
        additionalProperties: false,
      },
    },
  },
  {
    type: 'function',
    function: {
      name: 'edit',
      description: 'Edit file',
      parameters: {
        type: 'object',
        properties: {
          filePath: {type: 'string'},
          oldString: {type: 'string'},
          newString: {type: 'string'},
          replaceAll: {type: 'boolean'},
        },
        required: ['filePath', 'oldString', 'newString'],
      },
    },
  },
  {
    type: 'function',
    function: {
      name: 'custom_shell_exec',
      description: 'Custom named shell tool (proves zero hardcoded tool names)',
      parameters: {
        type: 'object',
        properties: {command: {type: 'string'}, timeoutMs: {type: 'integer'}},
        required: ['command'],
      },
    },
  },
];

// 1. Dynamic tool schema extraction & strict validation (never hardcodes tool/arg names)
{
  const map = extractToolSchemas(DYNAMIC_TOOLS);
  assert.equal(map.size, 3);
  assert.equal(validateToolCall('custom_shell_exec', {command: 'echo hi', timeoutMs: 5000}, map).ok, true);
  assert.equal(validateToolCall('undeclared_rm', {command: 'rm -rf /'}, map).reason, 'undeclared_tool:undeclared_rm');
  assert.equal(validateToolCall('write', {filePath: 'a.py'}, map).reason, 'missing_required_arg:content');
  assert.equal(validateToolCall('custom_shell_exec', {command: 'ls', timeoutMs: 'not_int'}, map).reason, 'invalid_arg_type:timeoutMs:expected_integer');
  assert.equal(validateToolCall('write', {filePath: 'a.py', content: 'x', extra: 1}, map).reason, 'unexpected_arg:extra');
}

// 2. 2K / 5K / 15K / 50K byte payloads across arbitrary UTF-8 byte-split boundaries (splitting multi-byte Chinese mid-char!)
for (const targetLen of [2000, 5000, 15000, 50000]) {
  const tok = generateSentinelToken();
  const map = extractToolSchemas(DYNAMIC_TOOLS);
  const unit = '<tr data-q="a\'b\\c"><td>中文QoR验证</td><td><tool_call><name>decoy</name></tool_call></td></tr>\n';
  const payload = '<!doctype html>\n' + unit.repeat(Math.ceil(targetLen / unit.length));
  assert.ok(payload.length >= targetLen);

  const wire =
    'Preparing output...\n'
    + formatToolCallAsText('write', {filePath: `out_${targetLen}.html`, content: payload}, tok)
    + '\n'
    + formatToolCallAsText('custom_shell_exec', {command: `ls -la out_${targetLen}.html`, timeoutMs: 3000}, tok);

  // Build upstream SSE stream where bytes are sliced at 7-byte boundaries (guaranteed to split UTF-8 Chinese chars & SSE lines!)
  const sseChunks = [];
  sseChunks.push(`data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {role: 'assistant', reasoning_content: `Thought: <<<TT_CALL_${tok}>>> decoy`}, finish_reason: null}]})}\n\n`);
  for (let i = 0; i < wire.length; i += 311) {
    sseChunks.push(`data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {content: wire.slice(i, i + 311)}, finish_reason: null}]})}\n\n`);
  }
  sseChunks.push(`data: ${JSON.stringify({id: 'c1', object: 'chat.completion.chunk', created: 1, model: 'dsv4.1-flash-1017-nx14', choices: [{index: 0, delta: {}, finish_reason: 'stop'}], usage: {prompt_tokens: 111, completion_tokens: 999, total_tokens: 1110}})}\n\n`);
  sseChunks.push('data: [DONE]\n\n');

  const rawBytes = new TextEncoder().encode(sseChunks.join(''));
  let summary = null;
  const srcStream = new ReadableStream({
    start(controller) {
      // Split at prime byte sizes (7, 13, 29...) to stress-test multi-byte UTF-8 TextDecoder + SSE line framing
      let pos = 0;
      let step = 7;
      while (pos < rawBytes.length) {
        controller.enqueue(rawBytes.subarray(pos, Math.min(rawBytes.length, pos + step)));
        pos += step;
        step = (step * 17) % 509 + 7;
      }
      controller.close();
    },
  });

  const outStream = srcStream.pipeThrough(
    createResponseTransform(
      {requestId: `req_${targetLen}`, sessionID: 'ses_1', agent: 'builder', kind: 'primary', model: 'dsv4.1-flash-1017-nx14', token: tok, toolMap: map, startedAtMs: 0},
      {onSummary: s => { summary = s; }, emitChunkSize: 8192},
    ),
  );
  const outText = await new Response(outStream).text();
  const sseOut = new IncrementalSSEParser();
  const events = [...sseOut.push(outText), ...sseOut.flush()];
  assert.equal(events.at(-1), '[DONE]');

  const parsedEvents = events.slice(0, -1).map(s => JSON.parse(s));
  const reasoning = parsedEvents.flatMap(e => e.choices ?? []).map(c => c.delta?.reasoning_content ?? '').join('');
  assert.ok(reasoning.includes('decoy'), 'reasoning_content must pass through untouched');

  const callsByIdx = new Map();
  let finishReason = null;
  let seenUsage = null;
  for (const ev of parsedEvents) {
    if (ev.usage) seenUsage = ev.usage;
    for (const ch of ev.choices ?? []) {
      if (ch.finish_reason) finishReason = ch.finish_reason;
      for (const tc of ch.delta?.tool_calls ?? []) {
        const slot = callsByIdx.get(tc.index) ?? {id: null, name: null, args: ''};
        if (tc.id) slot.id = tc.id;
        if (tc.function?.name) slot.name = tc.function.name;
        if (tc.function?.arguments) slot.args += tc.function.arguments;
        callsByIdx.set(tc.index, slot);
      }
    }
  }
  assert.equal(finishReason, 'tool_calls');
  assert.deepEqual(seenUsage, {prompt_tokens: 111, completion_tokens: 999, total_tokens: 1110});
  assert.equal(callsByIdx.size, 2);
  const wArgs = JSON.parse(callsByIdx.get(0).args);
  assert.equal(callsByIdx.get(0).name, 'write');
  assert.equal(wArgs.filePath, `out_${targetLen}.html`);
  assert.equal(wArgs.content, payload);
  const sArgs = JSON.parse(callsByIdx.get(1).args);
  assert.equal(callsByIdx.get(1).name, 'custom_shell_exec');
  assert.equal(sArgs.timeoutMs, 3000);
  assert.equal(summary.upstream_stream_ok, true);
  assert.equal(summary.local_synthesis_ok, true);
  assert.equal(summary.incomplete_abort, false);
  assert.equal(summary.tool_calls.length, 2);
}

// 3. Bidirectional history conversion preserves system/agent context, compaction summary, tool_calls, and tool results
{
  const body = {
    model: 'dsv4.1-flash-1017-nx14',
    stream: true,
    tools: DYNAMIC_TOOLS,
    tool_choice: 'auto',
    parallel_tool_calls: true,
    messages: [
      {role: 'system', content: 'ORIGINAL_AGENT_SYSTEM_KNOWLEDGE'},
      {role: 'user', content: '[Compaction Summary] Previous 10 turns completed module A.'},
      {
        role: 'assistant',
        content: 'Editing now.',
        reasoning_content: 'Need to patch parser.py',
        tool_calls: [
          {id: 'call_h1', type: 'function', function: {name: 'edit', arguments: JSON.stringify({filePath: 'parser.py', oldString: 'a\nb', newString: 'a\nc'})}},
        ],
      },
      {role: 'tool', tool_call_id: 'call_h1', content: 'Edit applied successfully.'},
      {role: 'user', content: 'Now run tests.'},
    ],
  };
  const rw = rewriteChatRequestBody(body);
  assert.ok(rw);
  assert.equal('tools' in rw.rewrittenBody, false);
  assert.equal('tool_choice' in rw.rewrittenBody, false);
  assert.equal('parallel_tool_calls' in rw.rewrittenBody, false);
  assert.ok(rw.rewrittenBody.messages[0].content.includes('ORIGINAL_AGENT_SYSTEM_KNOWLEDGE'));
  assert.ok(rw.rewrittenBody.messages[0].content.includes(`<<<TT_CALL_${rw.token}>>>`));
  assert.equal(rw.rewrittenBody.messages[1].content, '[Compaction Summary] Previous 10 turns completed module A.');
  assert.equal(rw.rewrittenBody.messages[2].reasoning_content, 'Need to patch parser.py');
  assert.ok(rw.rewrittenBody.messages[2].content.includes(`<<<TT_FIELD_${rw.token}:oldString>>>`));
  assert.equal(rw.rewrittenBody.messages[3].role, 'user');
  assert.ok(rw.rewrittenBody.messages[3].content.includes('[Tool Result id=call_h1 name=edit]'));
  assert.equal(rw.rewrittenBody.messages[4].content, 'Now run tests.');
}

// 4. Incomplete call at EOF MUST reject (never finish_reason: tool_calls)
{
  const tok = 'feedface';
  const map = extractToolSchemas(DYNAMIC_TOOLS);
  const p = new ProtocolStreamParser(tok, map);
  p.feed(`<<<TT_CALL_${tok}>>>\n{"name":"write","arguments":{"filePath":"x.py"}}\n<<<TT_FIELD_${tok}:content>>>\nhalf`);
  assert.throws(() => p.finalize('length', {eofClean: false}), err => err.code === 'INCOMPLETE_TOOL_CALL');

  // Invalid schema inside closed call block surfaces as text, zero emitted tool calls
  const badRes = parseCallBlock('{"name":"write","arguments":{"filePath":"x.py"}}', tok, map);
  assert.equal(badRes.ok, false);
  assert.equal(badRes.reason, 'missing_required_arg:content');
}

console.log('PASS: protocol dynamic schema, 2K/5K/15K/50K UTF-8 byte-split fuzz, multi-tool, history+compaction, incomplete abort');
