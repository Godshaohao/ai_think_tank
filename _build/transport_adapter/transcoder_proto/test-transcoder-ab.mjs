// A/B Comparison & Conformance Suite for IncrementalDsmlTranscoder vs Buffered P2.3 Mode.
import assert from 'node:assert/strict';
import {performance} from 'node:perf_hooks';
import {createDsmlCodec} from '../codecs/dsml.mjs';
import {extractToolSchemas} from '../validation.mjs';
import {IncrementalDsmlTranscoder} from './transcoder.mjs';

const B = '\uff5c';

const TOOLS = extractToolSchemas([
  {
    type: 'function',
    function: {
      name: 'write',
      parameters: {
        type: 'object',
        properties: {
          path: {type: 'string'},
          content: {type: 'string'},
          append: {type: 'boolean'},
          lineCount: {type: 'integer'},
        },
        required: ['path', 'content'],
      },
    },
  },
  {
    type: 'function',
    function: {
      name: 'read',
      parameters: {
        type: 'object',
        properties: {path: {type: 'string'}, offset: {type: 'integer'}},
        required: ['path'],
      },
    },
  },
]);

function runIncremental(text, chunkSizes, opts = {}) {
  const tx = new IncrementalDsmlTranscoder({toolMap: TOOLS, ...opts});
  let plain = '';
  const calls = new Map();
  let intermediateParseErrors = 0;
  let prematureParsablePrefixes = 0;
  let firstArgDeltaAtChunk = -1;
  let errors = [];

  function handle(ev, chunkIdx) {
    if (ev.type === 'text') plain += ev.text;
    else if (ev.type === 'tool_start') {
      calls.set(ev.index, {index: ev.index, id: ev.id, name: ev.name, argsRaw: '', closed: false});
    } else if (ev.type === 'tool_args') {
      const c = calls.get(ev.index);
      assert.ok(c, `tool_args without tool_start for index ${ev.index}`);
      c.argsRaw += ev.arguments;
      if (firstArgDeltaAtChunk < 0 && chunkIdx >= 0) firstArgDeltaAtChunk = chunkIdx;
    } else if (ev.type === 'tool_end') {
      const c = calls.get(ev.index);
      c.closed = true;
    } else if (ev.type === 'error') {
      errors.push(ev);
    }
  }

  let pos = 0;
  let ci = 0;
  while (pos < text.length) {
    const step = Array.isArray(chunkSizes) ? chunkSizes[ci % chunkSizes.length] : chunkSizes;
    const chunk = text.slice(pos, pos + step);
    pos += step;
    const evs = tx.feed(chunk);
    for (const ev of evs) {
      handle(ev, ci);
      // Verify NO PARSEABLE STRICT PREFIX while call is still open!
      if (ev.type === 'tool_args') {
        const c = calls.get(ev.index);
        if (!c.closed && ev.arguments !== '}' && ev.arguments !== '{}') {
          try {
            JSON.parse(c.argsRaw);
            prematureParsablePrefixes++;
          } catch {
            intermediateParseErrors++;
          }
        }
      }
    }
    ci++;
  }
  for (const ev of tx.finish(opts.finishOpts || {})) handle(ev, -1);

  return {
    plain,
    calls: [...calls.values()].sort((a, b) => a.index - b.index),
    errors,
    peakBufferedBytes: tx.peakBufferedBytes,
    firstArgDeltaAtChunk,
    totalChunks: ci,
    intermediateParseErrors,
    prematureParsablePrefixes,
  };
}

// 1. All 3 DeepSeek DSML generations (V3.2 function_calls, V4 tool_calls, V4.1 leading-space calls/invoke/parameter)
const richContent = [
  '# Spec 文档 🚀',
  '````markdown',
  '```python',
  'def f(x="a\\nb"):',
  '    return f"val=`{x}` <tag> & \\t \\"ok\\""',
  '```',
  '````',
  'cat << \'EOF\' > out.txt\nHELLO_HEREDOC\nEOF\n',
].join('\n');

const v32Wire = `Prose before.\n<${B}DSML${B}function_calls>\n<${B}DSML${B}invoke name="write">\n<${B}DSML${B}parameter name="path" string="true">a.md</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="content" string="true">${richContent}</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="append" string="false">false</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="lineCount" string="false">42</${B}DSML${B}parameter>\n</${B}DSML${B}invoke>\n</${B}DSML${B}function_calls>`;

const v4Wire = `Prose before.\n<${B}DSML${B}tool_calls>\n<${B}DSML${B}invoke name="write">\n<${B}DSML${B}parameter name="path" string="true">a.md</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="content" string="true">${richContent}</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="append" string="false">false</${B}DSML${B}parameter>\n<${B}DSML${B}parameter name="lineCount" string="false">42</${B}DSML${B}parameter>\n</${B}DSML${B}invoke>\n</${B}DSML${B}tool_calls>`;

const v41Wire = `Prose before.\n<${B}DSML${B} calls>\n<${B}DSML${B} invoke name="write">\n<${B}DSML${B} parameter name="path" string="true">a.md</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="content" string="true">${richContent}</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="append" string="false">false</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="lineCount" string="false">42</${B}DSML${B} parameter>\n</${B}DSML${B} invoke>\n</${B}DSML${B} calls>`;

// Compare against Mode A (buffered P2.3 codec) on v32Wire:
const bufferedCodec = createDsmlCodec();
const modeA = bufferedCodec.parseCompleteContent(v32Wire, TOOLS);
assert.equal(modeA.status, 'TOOL_CALL_VALIDATED');
assert.equal(modeA.calls.length, 1);

for (const [label, wire] of [['V3.2', v32Wire], ['V4', v4Wire], ['V4.1-spaced', v41Wire]]) {
  for (const [splitLabel, sizes] of [['1-char', 1], ['prime-[3,7,13,37]', [3, 7, 13, 37]], ['full', 999999]]) {
    const res = runIncremental(wire, sizes);
    assert.equal(res.errors.length, 0, `${label}/${splitLabel} errors: ${JSON.stringify(res.errors)}`);
    assert.equal(res.plain, 'Prose before.\n', `${label}/${splitLabel} plain mismatch`);
    assert.equal(res.calls.length, 1);
    assert.equal(res.calls[0].closed, true);
    assert.equal(res.prematureParsablePrefixes, 0, `${label}/${splitLabel} emitted a parseable strict prefix mid-call!`);
    const parsed = JSON.parse(res.calls[0].argsRaw);
    assert.deepEqual(parsed, modeA.calls[0].arguments, `${label}/${splitLabel} must match Mode A byte-for-byte!`);
    assert.equal(parsed.content, richContent);
    assert.equal(parsed.append, false);
    assert.equal(parsed.lineCount, 42);
  }
}

// 2. 50,000-char A/B Peak Buffer & First-Argument-Delta Latency Test
const bigContent = Array.from({length: 1000}, (_, i) => `line_${String(i).padStart(4, '0')}: "quote" \\backslash\\ \`tick\` <div>中文</div>\n`).join('');
const big50k = bigContent.slice(0, 50000);
assert.equal(big50k.length, 50000);
const bigWire = `<${B}DSML${B} calls>\n<${B}DSML${B} invoke name="write">\n<${B}DSML${B} parameter name="path" string="true">big50k.txt</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="content" string="true">${big50k}</${B}DSML${B} parameter>\n</${B}DSML${B} invoke>\n</${B}DSML${B} calls>`;

const tA0 = performance.now();
const bigV32 = bigWire.replaceAll(`${B} calls>`, `${B}calls>`).replaceAll(`${B} invoke`, `${B}invoke`).replaceAll(`${B} parameter`, `${B}parameter`);
const resA = bufferedCodec.parseCompleteContent(bigV32, TOOLS);
const tA1 = performance.now();
assert.equal(resA.status, 'TOOL_CALL_VALIDATED');
const modeAPeakBytes = Buffer.byteLength(bigV32, 'utf8');

const tB0 = performance.now();
const resB = runIncremental(bigWire, 64);
const tB1 = performance.now();
assert.equal(resB.errors.length, 0);
assert.equal(resB.prematureParsablePrefixes, 0);
assert.equal(JSON.parse(resB.calls[0].argsRaw).content, big50k);
assert.ok(resB.firstArgDeltaAtChunk <= 3, `Expected early streaming delta, got chunk #${resB.firstArgDeltaAtChunk} / ${resB.totalChunks}`);
assert.ok(resB.peakBufferedBytes < 256, `Expected O(1) holdback buffer (<256 B), got ${resB.peakBufferedBytes} B`);

// 3. Multi-tool ordering (index 0, 1, 2) + unique IDs
const multiWire = [
  `<${B}DSML${B} calls>`,
  `<${B}DSML${B} invoke name="read"><${B}DSML${B} parameter name="path" string="true">p0.txt</${B}DSML${B} parameter></${B}DSML${B} invoke>`,
  `<${B}DSML${B} invoke name="read"><${B}DSML${B} parameter name="path" string="true">p1.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="offset" string="false">10</${B}DSML${B} parameter></${B}DSML${B} invoke>`,
  `<${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">p2.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">ok</${B}DSML${B} parameter></${B}DSML${B} invoke>`,
  `</${B}DSML${B} calls>`,
].join('\n');
const multiRes = runIncremental(multiWire, [5, 11]);
assert.equal(multiRes.errors.length, 0);
assert.deepEqual(multiRes.calls.map(c => [c.index, c.name, JSON.parse(c.argsRaw)]), [
  [0, 'read', {path: 'p0.txt'}],
  [1, 'read', {path: 'p1.txt', offset: 10}],
  [2, 'write', {path: 'p2.txt', content: 'ok'}],
]);
assert.equal(new Set(multiRes.calls.map(c => c.id)).size, 3);

// 4. Markdown fenced DSML example outside protocol MUST stay plain text (zero tool calls!)
const mdExample = `Here is how DSML looks:\n\`\`\`xml\n<${B}DSML${B} calls>\n<${B}DSML${B} invoke name="read"><${B}DSML${B} parameter name="path" string="true">nope.txt</${B}DSML${B} parameter></${B}DSML${B} invoke>\n</${B}DSML${B} calls>\n\`\`\`\nDone.`;
const mdRes = runIncremental(mdExample, 7);
assert.equal(mdRes.errors.length, 0);
assert.equal(mdRes.calls.length, 0);
assert.equal(mdRes.plain, mdExample);

// 5. Abrupt disconnect mid-string: fail_closed vs wire_valid_close A/B
const truncatedWire = `<${B}DSML${B} calls>\n<${B}DSML${B} invoke name="write">\n<${B}DSML${B} parameter name="path" string="true">bad.txt</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="content" string="true">HALF_WRITTEN_CONTENT`;
const fcRes = runIncremental(truncatedWire, 17, {abortPolicy: 'fail_closed', finishOpts: {aborted: true}});
assert.equal(fcRes.errors[0]?.code, 'INCOMPLETE_TOOL_CALL');
assert.equal(fcRes.calls[0].closed, false);
assert.throws(() => JSON.parse(fcRes.calls[0].argsRaw), 'fail_closed MUST leave JSON unclosed so SDK cannot execute!');

const wvcRes = runIncremental(truncatedWire, 17, {abortPolicy: 'wire_valid_close', finishOpts: {aborted: true}});
assert.equal(wvcRes.errors.length, 0);
assert.equal(wvcRes.calls[0].closed, true);
assert.deepEqual(JSON.parse(wvcRes.calls[0].argsRaw), {path: 'bad.txt', content: 'HALF_WRITTEN_CONTENT'});

// 6. 12-way concurrent interleaved isolation
const concurrent = Array.from({length: 12}, (_, i) => ({
  tx: new IncrementalDsmlTranscoder({toolMap: TOOLS}),
  wire: `agent_${i}:\n<${B}DSML${B} calls>\n<${B}DSML${B} invoke name="write">\n<${B}DSML${B} parameter name="path" string="true">f_${i}.txt</${B}DSML${B} parameter>\n<${B}DSML${B} parameter name="content" string="true">payload_${i}_${'X'.repeat(200 + i * 17)}</${B}DSML${B} parameter>\n</${B}DSML${B} invoke>\n</${B}DSML${B} calls>`,
  pos: 0,
  plain: '',
  args: '',
}));
while (concurrent.some(c => c.pos < c.wire.length)) {
  for (const c of concurrent) {
    if (c.pos >= c.wire.length) continue;
    const evs = c.tx.feed(c.wire.slice(c.pos, c.pos + 19));
    c.pos += 19;
    for (const ev of evs) {
      if (ev.type === 'text') c.plain += ev.text;
      if (ev.type === 'tool_args') c.args += ev.arguments;
    }
  }
}
for (let i = 0; i < concurrent.length; i++) {
  const endEvs = concurrent[i].tx.finish();
  assert.equal(endEvs.filter(e => e.type === 'error').length, 0);
  assert.equal(concurrent[i].plain, `agent_${i}:\n`);
  assert.deepEqual(JSON.parse(concurrent[i].args), {path: `f_${i}.txt`, content: `payload_${i}_${'X'.repeat(200 + i * 17)}`});
}

// 7. JS throughput microbenchmark (50 KB, 500 KB, 5 MB in 64-byte chunks)
const benchRows = [];
for (const sizeKb of [50, 500, 5000]) {
  const payload = 'a"b\\c\nd\t中文🚀'.repeat(Math.ceil((sizeKb * 1024) / 16)).slice(0, sizeKb * 1024);
  const w = `<${B}DSML${B} calls><${B}DSML${B} invoke name="write"><${B}DSML${B} parameter name="path" string="true">b.txt</${B}DSML${B} parameter><${B}DSML${B} parameter name="content" string="true">${payload}</${B}DSML${B} parameter></${B}DSML${B} invoke></${B}DSML${B} calls>`;
  const t0 = performance.now();
  const tx = new IncrementalDsmlTranscoder({toolMap: TOOLS});
  let outBytes = 0;
  for (let p = 0; p < w.length; p += 64) {
    for (const ev of tx.feed(w.slice(p, p + 64))) {
      if (ev.type === 'tool_args') outBytes += ev.arguments.length;
    }
  }
  tx.finish();
  const dt = performance.now() - t0;
  benchRows.push({
    size_kb: sizeKb,
    js_ms: Number(dt.toFixed(2)),
    js_mb_s: Number(((w.length / (1024 * 1024)) / (dt / 1000)).toFixed(1)),
    peak_buf_bytes: tx.peakBufferedBytes,
    out_chars: outBytes,
  });
}

console.log('PASS: P2.3A IncrementalDsmlTranscoder A/B suite');
console.log(JSON.stringify({
  ab_50k: {
    modeA_buffered_peak_bytes: modeAPeakBytes,
    modeA_parse_ms: Number((tA1 - tA0).toFixed(2)),
    modeB_incremental_peak_bytes: resB.peakBufferedBytes,
    modeB_total_ms: Number((tB1 - tB0).toFixed(2)),
    modeB_first_arg_delta_chunk: `${resB.firstArgDeltaAtChunk}/${resB.totalChunks}`,
    modeB_premature_parsable_prefixes: resB.prematureParsablePrefixes,
  },
  js_bench: benchRows,
}, null, 2));
