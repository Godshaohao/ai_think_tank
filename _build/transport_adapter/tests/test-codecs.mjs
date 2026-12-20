import assert from 'node:assert/strict';
import {extractToolSchemas, validateToolCall, validateValueAgainstSchema} from '../validation.mjs';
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
          path: {type: 'string', minLength: 1, pattern: '^[A-Za-z0-9_./-]+$'},
          limit: {type: 'integer', exclusiveMinimum: 0, exclusiveMaximum: 10000},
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
            uniqueItems: true,
            items: {
              type: 'object',
              properties: {
                text: {type: 'string'},
                options: {type: 'array', items: {type: 'string'}, minItems: 2, uniqueItems: true},
                meta: {enum: [{a: 1, b: 2}]},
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

// 1. Structural pre-validation: canonical key-order enum, allOf, not, pattern, exclusive bounds, uniqueItems, boolean schema, $ref passthrough
{
  // Object enum with reversed key order MUST match!
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['A', 'B'], meta: {b: 2, a: 1}}]}, toolMap).ok,
    true,
  );
  assert.equal(
    validateToolCall('question', {questions: [{text: 'Pick', options: ['A', 'A']}]}, toolMap).reason,
    'uniqueItems:question.questions[0].options',
  );
  assert.equal(validateToolCall('read', {path: 'bad path!'}, toolMap).reason, 'pattern_mismatch:read.path');
  assert.equal(validateToolCall('read', {path: 'ok.txt', limit: 0}, toolMap).reason, 'exclusiveMinimum:read.limit');
  assert.equal(validateValueAgainstSchema(5, {allOf: [{type: 'integer'}, {minimum: 1}], not: {const: 3}}).ok, true);
  assert.equal(validateValueAgainstSchema(3, {not: {const: 3}}).ok, false);
  assert.equal(validateValueAgainstSchema('x', false).ok, false);
  assert.equal(validateValueAgainstSchema('x', true).ok, true);
  assert.equal(validateValueAgainstSchema({any: 'shape'}, {$ref: '#/$defs/Foo'}).ok, true);
}

// 2. Unambiguous DSML format compatibility: attribute order, single quotes, blank lines, indentation, mixed bars, verbatim Write content
{
  const dsml = createProtocolCodec('dsml', {dsmlBar: 'fullwidth'});
  const rawCode = '  def keep_indent():\n      return "x"\n\n';
  const flexibleWire = `
  <|DSML|calls>

    <｜DSML｜invoke name='write'>
      <|DSML|parameter string="true" name="path">src/a.py</|DSML|parameter>

      <｜DSML｜parameter string='true' name='content'>${rawCode}</｜DSML｜parameter>
    </｜DSML｜invoke>

    <|DSML|invoke name="read">
      <|DSML|parameter string="false" name="limit">42</|DSML|parameter>
      <|DSML|parameter name="path">probe.txt</|DSML|parameter>
    </|DSML|invoke>

  </|DSML|calls>
  `;
  const res = dsml.parseCompleteContent(flexibleWire, toolMap);
  assert.equal(res.status, 'TOOL_CALL_VALIDATED');
  assert.equal(res.calls.length, 2);
  // Verbatim Write content preserved with ZERO trimming or repair!
  assert.equal(res.calls[0].arguments.content, rawCode);
  assert.deepEqual(res.calls[1].arguments, {limit: 42, path: 'probe.txt'});
}

// 3. P0: DSML examples inside Markdown fenced code blocks, tilde fences, inline backticks, logs -> NEVER executed & NEVER flagged as protocol error!
{
  const docWithCompleteDsmlExample = [
    '# DSML Protocol Specification',
    '',
    'Inline reference: `<｜DSML｜invoke name="read">` and `<|DSML|parameter name="path">`.',
    '',
    'Complete example in fenced block (matches read schema exactly, MUST NOT execute!):',
    '```xml',
    '<｜DSML｜function_calls>',
    '<｜DSML｜invoke name="read">',
    '<｜DSML｜parameter name="path" string="true">probe.txt</｜DSML｜parameter>',
    '</｜DSML｜invoke>',
    '</｜DSML｜function_calls>',
    '```',
    '',
    'Incomplete example in tilde fence (MUST NOT raise INCOMPLETE_TOOL_CALL!):',
    '~~~text',
    '<|DSML|calls><|DSML|invoke name="write">',
    '~~~',
  ].join('\n');

  for (const codecName of ['dsml', 'sentinel', 'fixed-sentinel']) {
    const codec = createProtocolCodec(codecName);
    const res = codec.parseCompleteContent(docWithCompleteDsmlExample, toolMap);
    assert.equal(res.status, 'TEXT_RESPONSE_OK', `${codecName} must treat Markdown DSML examples as plain text`);
    assert.equal(res.calls.length, 0);
    assert.equal(res.text, docWithCompleteDsmlExample);
  }
}

// 4. Duplicate params, unclosed live DSML, and stray un-fenced DSML under Sentinel are STILL strictly rejected!
{
  const dsml = createProtocolCodec('dsml');
  const dup = '<|DSML|calls><|DSML|invoke name="read"><|DSML|parameter name="path">a.txt</|DSML|parameter><|DSML|parameter name="path">b.txt</|DSML|parameter></|DSML|invoke></|DSML|calls>';
  assert.equal(dsml.parseCompleteContent(dup, toolMap).status, 'TOOL_SCHEMA_INVALID');
  assert.equal(dsml.parseCompleteContent('<|DSML|calls><|DSML|invoke name="read">', toolMap).status, 'INCOMPLETE_TOOL_CALL');

  const sent = createProtocolCodec('fixed-sentinel');
  const strayDsml = '<｜DSML｜function_calls><｜DSML｜invoke name="read"><｜DSML｜parameter name="path" string="true">a.txt</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜function_calls>';
  assert.equal(sent.parseCompleteContent(strayDsml, toolMap).status, 'TOOL_PROTOCOL_MISMATCH');
}

// 5. Request rewrite preserves tool_choice & parallel_tool_calls metadata
{
  const rwNone = rewriteChatRequestBody({
    model: 'dsv4.1-flash-1017-nx14',
    tools: TOOLS,
    tool_choice: 'none',
    parallel_tool_calls: false,
    messages: [{role: 'user', content: 'explain'}],
  });
  assert.equal(rwNone.toolChoice.mode, 'none');
  assert.equal(rwNone.parallelToolCalls, false);
  assert.ok(rwNone.rewrittenBody.messages[0].content.includes('tool_choice="none"'));

  const rwNamed = rewriteChatRequestBody({
    model: 'dsv4.1-flash-1017-nx14',
    tools: TOOLS,
    tool_choice: {type: 'function', function: {name: 'read'}},
    messages: [{role: 'user', content: 'read'}],
  });
  assert.deepEqual(rwNamed.toolChoice, {mode: 'named', name: 'read'});
}

console.log('PASS: P2.2 codecs (unambiguous DSML compat, Markdown fence/inline immunity, canonical schema validation, tool_choice preservation)');
