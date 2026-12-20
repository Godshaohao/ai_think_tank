import assert from 'node:assert/strict';
import {extractToolSchemas, validateToolCall} from '../validation.mjs';
import {createProtocolCodec} from '../codecs/index.mjs';
import {rewriteChatRequestBody} from '../request.mjs';

const TOOLS = [
  {
    type: 'function',
    function: {
      name: 'read',
      description: 'Read a file',
      parameters: {
        type: 'object',
        properties: {
          path: {type: 'string', minLength: 1},
          limit: {type: 'integer', minimum: 1},
        },
        required: ['path'],
        additionalProperties: false,
      },
    },
  },
  {
    type: 'function',
    function: {
      name: 'write',
      description: 'Write file',
      parameters: {
        type: 'object',
        properties: {path: {type: 'string'}, content: {type: 'string'}},
        required: ['path', 'content'],
      },
    },
  },
  {
    type: 'function',
    function: {
      name: 'question',
      description: 'Ask structured nested questions',
      parameters: {
        type: 'object',
        properties: {
          questions: {
            type: 'array',
            minItems: 1,
            items: {
              type: 'object',
              properties: {
                text: {type: 'string'},
                options: {type: 'array', items: {type: 'string'}, minItems: 2},
                mode: {enum: ['single', 'multi']},
              },
              required: ['text', 'options'],
              additionalProperties: false,
            },
          },
        },
        required: ['questions'],
      },
    },
  },
];

const toolMap = extractToolSchemas(TOOLS);

// 1. Recursive nested JSON Schema validation (arrays, nested objects, enum, minItems, additionalProperties)
{
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['A', 'B'], mode: 'single'}]}, toolMap).ok,
    true,
  );
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['only_one']}]}, toolMap).reason,
    'minItems:question.questions[0].options',
  );
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['A', 'B'], mode: 'invalid'}]}, toolMap).reason,
    'enum_mismatch:question.questions[0].mode',
  );
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['A', 'B'], extra: 1}]}, toolMap).reason,
    'additional_property_forbidden:question.questions[0].extra',
  );
  assert.equal(validateToolCall('read', {path: 'a.txt', limit: 0}, toolMap).reason, 'minimum:read.limit');
}

// 2. DSML Codec: both fullwidth `｜` (U+FF5C) and ASCII `|` (U+007C), string="false" JSON, multiline 50KB content
{
  const dsml = createProtocolCodec('dsml', {dsmlBar: 'fullwidth'});
  const html50k = '<!doctype html>\n<div data-q="a\'b"><tool_call><name>decoy</name></tool_call></div>\n'
    + '<p>中文测试 &amp; XML <item>1</item></p>\n'.repeat(1400);
  assert.ok(html50k.length > 50000);

  // Fullwidth U+FF5C + function_calls
  const fw = dsml.formatTurnCalls([
    {name: 'write', arguments: {path: 'report.html', content: html50k}},
    {name: 'read', arguments: {path: 'probe.txt', limit: 25}},
    {name: 'question', arguments: {questions: [{text: 'Go?', options: ['Yes', 'No'], mode: 'single'}]}},
  ]);
  const resFw = dsml.parseCompleteContent('Let me write and verify.\n' + fw, toolMap);
  assert.equal(resFw.status, 'TOOL_CALL_VALIDATED');
  assert.equal(resFw.calls.length, 3);
  assert.equal(resFw.calls[0].arguments.content, html50k);
  assert.equal(resFw.calls[1].arguments.limit, 25);
  assert.deepEqual(resFw.calls[2].arguments.questions[0].options, ['Yes', 'No']);

  // ASCII `|` + `calls` envelope
  const asciiWire =
    '<|DSML|calls>\n<|DSML|invoke name="read">\n'
    + '<|DSML|parameter name="path" string="true">probe.txt</|DSML|parameter>\n'
    + '<|DSML|parameter name="limit" string="false">10</|DSML|parameter>\n'
    + '</|DSML|invoke>\n</|DSML|calls>';
  const resAsc = dsml.parseCompleteContent(asciiWire, toolMap);
  assert.equal(resAsc.status, 'TOOL_CALL_VALIDATED');
  assert.equal(resAsc.calls[0].name, 'read');
  assert.deepEqual(resAsc.calls[0].arguments, {path: 'probe.txt', limit: 10});

  // Duplicate parameter in DSML -> TOOL_SCHEMA_INVALID
  const dupWire =
    '<|DSML|calls><|DSML|invoke name="read">'
    + '<|DSML|parameter name="path" string="true">a.txt</|DSML|parameter>'
    + '<|DSML|parameter name="path" string="true">b.txt</|DSML|parameter>'
    + '</|DSML|invoke></|DSML|calls>';
  const resDup = dsml.parseCompleteContent(dupWire, toolMap);
  assert.equal(resDup.status, 'TOOL_SCHEMA_INVALID');
  assert.equal(resDup.reason, 'duplicate_parameter:path');

  // Unclosed DSML -> INCOMPLETE_TOOL_CALL
  const cutWire = '<｜DSML｜function_calls><｜DSML｜invoke name="write"><｜DSML｜parameter name="path" string="true">a.py</｜DSML｜parameter><｜DSML｜parameter name="content" string="true">partial';
  assert.equal(dsml.parseCompleteContent(cutWire, toolMap).status, 'INCOMPLETE_TOOL_CALL');

  // Stray unwrapped DSML invoke -> TOOL_PROTOCOL_MISMATCH (NEVER silently succeeds!)
  const strayWire = 'Sure! <|DSML|invoke name="read"><|DSML|parameter name="path" string="true">a.txt</|DSML|parameter></|DSML|invoke>';
  assert.equal(dsml.parseCompleteContent(strayWire, toolMap).status, 'TOOL_PROTOCOL_MISMATCH');
}

// 3. False-positive XML / HTML / log / code documentation safety under DSML AND Sentinel!
{
  const nonToolSamples = [
    'Here is an HTML snippet:\n<div class="box"><p>Hello</p><xml><item name="read">probe.txt</item></xml></div>',
    'Log output:\n[INFO] <tool_call>{"name":"read","arguments":{"path":"probe.txt"}}</tool_call>',
    'Tool result echo:\n[Tool Result id=c1 name=read]\n<config><invoke name="read"/></config>\n[/Tool Result]',
  ];
  for (const codecName of ['dsml', 'sentinel', 'fixed-sentinel']) {
    const codec = createProtocolCodec(codecName);
    for (const sample of nonToolSamples) {
      const r = codec.parseCompleteContent(sample, toolMap);
      assert.equal(r.status, 'TEXT_RESPONSE_OK', `${codecName} must NOT misparse ordinary XML/logs as tool calls`);
      assert.equal(r.calls.length, 0);
      assert.equal(r.text, sample);
    }
  }
}

// 4. Sentinel codec rejects unexpected DSML (no silent success!) & rejects duplicate params
{
  const sent = createProtocolCodec('fixed-sentinel');
  const dsmlLeak = '<｜DSML｜function_calls><｜DSML｜invoke name="read"><｜DSML｜parameter name="path" string="true">probe.txt</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜function_calls>';
  const resLeak = sent.parseCompleteContent(dsmlLeak, toolMap);
  assert.equal(resLeak.status, 'TOOL_PROTOCOL_MISMATCH');
  assert.equal(resLeak.reason, 'unexpected_dsml_under_sentinel_codec');

  const dupSent =
    '<<<TT_CALL_ttv1call>>>\n{"name":"write","arguments":{"path":"a.py","content":"first"}}\n'
    + '<<<TT_FIELD_ttv1call:content>>>\nsecond\n<<<TT_END_ttv1call>>>';
  const resDup = sent.parseCompleteContent(dupSent, toolMap);
  assert.equal(resDup.status, 'TOOL_SCHEMA_INVALID');
  assert.equal(resDup.reason, 'duplicate_parameter:content');
}

// 5. Codec-consistent history conversion (DSML history uses DSML; Sentinel history uses Sentinel)
{
  const body = {
    model: 'dsv4.1-flash-1017-nx14',
    stream: true,
    tools: TOOLS,
    messages: [
      {role: 'system', content: 'HOST_SYSTEM_PROMPT'},
      {
        role: 'assistant',
        content: null,
        reasoning_content: 'Checking probe.txt',
        tool_calls: [{id: 'c1', type: 'function', function: {name: 'read', arguments: '{"path":"probe.txt"}'}}],
      },
      {role: 'tool', tool_call_id: 'c1', content: 'READ_OK'},
    ],
  };
  const rwDsml = rewriteChatRequestBody(body, {codecName: 'dsml'});
  assert.ok(rwDsml.rewrittenBody.messages[0].content.includes('HOST_SYSTEM_PROMPT'));
  assert.ok(rwDsml.rewrittenBody.messages[1].content.includes('DSML'));
  assert.equal(rwDsml.rewrittenBody.messages[1].reasoning_content, 'Checking probe.txt');
  assert.ok(rwDsml.rewrittenBody.messages[2].content.includes('[Tool Result id=c1 name=read]'));

  const rwSent = rewriteChatRequestBody(body, {codecName: 'fixed-sentinel'});
  assert.ok(rwSent.rewrittenBody.messages[1].content.includes('<<<TT_CALL_ttv1call>>>'));
}

console.log('PASS: recursive schema validation, DSML (fullwidth+ASCII+50KB+dup+unclosed), Sentinel+DSML mismatch, XML false-positive safety, codec history');
