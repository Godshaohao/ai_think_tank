// Isolated OpenCode HTTP Hook harness for IncrementalDsmlTranscoder (P2.3A prototype ONLY).
// Never merged into production runtime; used only by test_opencode_264_incremental.py.
import {writeFileSync} from 'node:fs';
import {IncrementalSSEParser, formatSSEChunk} from '../sse.mjs';
import {extractToolSchemas} from '../validation.mjs';
import {IncrementalDsmlTranscoder} from './transcoder.mjs';

function makeIncrementalSseStream({body, toolMap, abortPolicy, telemetry, flushTel}) {
  const encoder = new TextEncoder();
  const sse = new IncrementalSSEParser();
  const tx = new IncrementalDsmlTranscoder({toolMap, abortPolicy});
  let baseMeta = {id: 'chatcmpl-inc', created: Math.floor(Date.now() / 1000), model: 'dsv4.1-flash-1017-nx14'};
  let sawToolCalls = false;
  let sawDone = false;
  let deltaCount = 0;

  function makeChunk(delta, finishReason = null, usage = null) {
    return encoder.encode(formatSSEChunk({
      id: baseMeta.id,
      created: baseMeta.created,
      model: baseMeta.model,
      delta,
      finishReason,
      usage,
    }));
  }

  function emitEvents(controller, events) {
    for (const ev of events) {
      if (ev.type === 'text') {
        controller.enqueue(makeChunk({content: ev.text}));
      } else if (ev.type === 'tool_start') {
        sawToolCalls = true;
        deltaCount++;
        telemetry.push({t: Date.now(), kind: 'tool_start', index: ev.index, name: ev.name});
        controller.enqueue(makeChunk({
          tool_calls: [{index: ev.index, id: ev.id, type: 'function', function: {name: ev.name, arguments: ''}}],
        }));
      } else if (ev.type === 'tool_args') {
        deltaCount++;
        telemetry.push({t: Date.now(), kind: 'tool_args', index: ev.index, len: ev.arguments.length});
        controller.enqueue(makeChunk({
          tool_calls: [{index: ev.index, function: {arguments: ev.arguments}}],
        }));
      } else if (ev.type === 'tool_end') {
        telemetry.push({t: Date.now(), kind: 'tool_end', index: ev.index, name: ev.name, synthetic: !!ev.syntheticClose});
      } else if (ev.type === 'error') {
        telemetry.push({t: Date.now(), kind: 'error', code: ev.code, reason: ev.reason});
        controller.enqueue(encoder.encode(
          `data: ${JSON.stringify({error: {message: `${ev.code}: ${ev.reason}`, code: ev.code, type: 'protocol.incomplete_call'}})}\n\n`,
        ));
      }
    }
  }

  return body.pipeThrough(new TransformStream({
    transform(chunk, controller) {
      for (const rawEv of sse.push(chunk)) {
        if (rawEv === '[DONE]') {
          sawDone = true;
          continue;
        }
        let parsed;
        try {
          parsed = JSON.parse(rawEv);
        } catch {
          continue;
        }
        if (parsed.id) baseMeta.id = parsed.id;
        if (parsed.model) baseMeta.model = parsed.model;
        if (parsed.created) baseMeta.created = parsed.created;
        const choice = parsed.choices?.[0];
        const delta = choice?.delta;
        if (delta?.role) controller.enqueue(makeChunk({role: delta.role}));
        if (typeof delta?.reasoning_content === 'string' && delta.reasoning_content) {
          controller.enqueue(makeChunk({reasoning_content: delta.reasoning_content}));
        }
        if (typeof delta?.content === 'string' && delta.content) {
          emitEvents(controller, tx.feed(delta.content));
        }
      }
    },
    flush(controller) {
      const rem = sse.flush();
      for (const rawEv of rem.events) {
        if (rawEv === '[DONE]') sawDone = true;
      }
      const aborted = !sawDone || rem.hadUnterminatedLine;
      const endEvents = tx.finish({aborted});
      emitEvents(controller, endEvents);
      const hasErr = endEvents.some(e => e.type === 'error') || tx._failed;
      if (!hasErr) {
        controller.enqueue(makeChunk({}, sawToolCalls ? 'tool_calls' : 'stop'));
        controller.enqueue(encoder.encode('data: [DONE]\n\n'));
      }
      telemetry.push({t: Date.now(), kind: 'flush_done', sawDone, sawToolCalls, hasErr, deltaCount, peakBuf: tx.peakBufferedBytes});
      flushTel();
    },
  }));
}

export default async function incrementalProtoPlugin(ctx) {
  const abortPolicy = process.env.THINKTANK_PROTO_ABORT_POLICY || 'fail_closed';
  const telPath = process.env.THINKTANK_PROTO_TELEMETRY || '';
  const byRequest = new WeakMap();
  const bySignal = new WeakMap();
  const telemetry = [];
  const flushTel = () => {
    if (!telPath) return;
    writeFileSync(telPath, telemetry.map(r => JSON.stringify(r)).join('\n') + '\n');
  };

  await ctx.session.hook('http.request', async (event) => {
    if (event.kind && event.kind !== 'primary') return;
    const req = event.request;
    if (!req || req.method !== 'POST' || !req.body) return;
    const [a, b] = req.body.tee();
    let body;
    try {
      body = JSON.parse(await new Response(a).text());
    } catch {
      event.request = new Request(req.url, {method: req.method, headers: new Headers(req.headers), body: b, duplex: 'half', signal: req.signal});
      return;
    }
    if (!Array.isArray(body.tools) || body.tools.length === 0) {
      event.request = new Request(req.url, {method: req.method, headers: new Headers(req.headers), body: b, duplex: 'half', signal: req.signal});
      return;
    }
    b.cancel().catch(() => {});
    const toolMap = extractToolSchemas(body.tools);
    delete body.tools;
    delete body.tool_choice;
    const headers = new Headers(req.headers);
    headers.delete('content-length');
    const newReq = new Request(req.url, {
      method: req.method,
      headers,
      body: JSON.stringify(body),
      signal: req.signal,
    });
    const rec = {toolMap};
    byRequest.set(req, rec);
    byRequest.set(newReq, rec);
    if (req.signal) bySignal.set(req.signal, rec);
    if (newReq.signal) bySignal.set(newReq.signal, rec);
    event.request = newReq;
  });

  await ctx.session.hook('http.response', async (event) => {
    const rec = (event.request && byRequest.get(event.request))
      || (event.request?.signal && bySignal.get(event.request.signal))
      || null;
    if (!rec || !event.response?.body) return;
    const ct = event.response.headers.get('content-type') || '';
    if (!ct.includes('text/event-stream')) return;
    const transformed = makeIncrementalSseStream({
      body: event.response.body,
      toolMap: rec.toolMap,
      abortPolicy,
      telemetry,
      flushTel,
    });
    const headers = new Headers(event.response.headers);
    headers.delete('content-length');
    event.response = new Response(transformed, {
      status: event.response.status,
      statusText: event.response.statusText,
      headers,
    });
  });

  await ctx.session.hook('retry', async (event) => {
    const msg = String(event?.error?.message || event?.message || '');
    if (msg.includes('INCOMPLETE_TOOL_CALL')) {
      event.decision = {retry: false};
      flushTel();
    }
  });
}
