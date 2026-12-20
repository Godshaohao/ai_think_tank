// Incremental SSE TransformStream translating upstream text stream back to OpenAI native tool_calls.
// Isolates reasoning_content, preserves real usage, enforces incomplete-call abort, and records timing.
import {ProtocolStreamParser} from './protocol.mjs';
import {IncrementalSSEParser, formatSSEChunk, formatSSEUsageOnly} from './sse.mjs';

export function createResponseTransform(reqCtx, {onSummary = null, emitChunkSize = 16384, now = Date.now} = {}) {
  const sse = new IncrementalSSEParser();
  const parser = new ProtocolStreamParser(reqCtx.token, reqCtx.toolMap, {emitChunkSize});
  const encoder = new TextEncoder();

  let chunkId = `chatcmpl-tt-${reqCtx.token}`;
  let created = Math.floor(now() / 1000);
  let model = reqCtx.model || 'unknown';
  let roleSent = false;
  let seenDone = false;
  let upstreamFinishReason = null;
  let lastUsage = null;
  let upstreamEvents = 0;
  let transformedEvents = 0;

  const tStart = reqCtx.startedAtMs ?? now();
  let upstreamFirstAt = null;
  let upstreamLastAt = null;
  let transformedFirstAt = null;
  let transformedLastAt = null;
  let lastEmitAt = tStart;
  let finalized = false;

  const emitSummary = (extra = {}) => {
    if (finalized) return;
    finalized = true;
    if (typeof onSummary !== 'function') return;
    onSummary({
      requestId: reqCtx.requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      model,
      correlation: reqCtx.correlation ?? 'unknown',
      upstream_sse_events: upstreamEvents,
      transformed_sse_events: transformedEvents,
      upstream_first_sse_ms: upstreamFirstAt !== null ? upstreamFirstAt - tStart : null,
      upstream_last_sse_ms: upstreamLastAt !== null ? upstreamLastAt - tStart : null,
      transformed_first_sse_ms: transformedFirstAt !== null ? transformedFirstAt - tStart : null,
      transformed_last_sse_ms: transformedLastAt !== null ? transformedLastAt - tStart : null,
      usage: lastUsage,
      tool_calls: parser.emittedCalls.map(c => ({
        index: c.index,
        id: c.id,
        name: c.name,
        arg_bytes: c.argBytes,
        arg_sha256: c.argSha256,
        schema_valid: true,
      })),
      validation_errors: parser.validationErrors,
      ...extra,
    });
  };

  const enqueueChunk = (controller, str) => {
    const t = now();
    if (transformedFirstAt === null) transformedFirstAt = t;
    transformedLastAt = t;
    lastEmitAt = t;
    transformedEvents++;
    controller.enqueue(encoder.encode(str));
  };

  const emitDelta = (controller, delta, finishReason = null) => {
    const d = {...delta};
    if (!roleSent && finishReason === null) {
      if (d.role === undefined) d.role = 'assistant';
      roleSent = true;
    }
    enqueueChunk(controller, formatSSEChunk({id: chunkId, created, model, delta: d, finishReason}));
  };

  const processEventData = (dataStr, controller) => {
    const t = now();
    if (upstreamFirstAt === null) upstreamFirstAt = t;
    upstreamLastAt = t;
    if (dataStr === '[DONE]') {
      seenDone = true;
      return;
    }
    let obj;
    try {
      obj = JSON.parse(dataStr);
    } catch {
      return;
    }
    upstreamEvents++;
    if (typeof obj.id === 'string' && obj.id) chunkId = obj.id;
    if (Number.isInteger(obj.created)) created = obj.created;
    if (typeof obj.model === 'string' && obj.model) model = obj.model;
    if (obj.usage && typeof obj.usage === 'object') lastUsage = obj.usage;

    const choices = Array.isArray(obj.choices) ? obj.choices : [];
    if (choices.length === 0) return;
    const choice = choices[0];
    if (choice.finish_reason !== undefined && choice.finish_reason !== null) {
      upstreamFinishReason = String(choice.finish_reason);
    }
    const delta = choice.delta && typeof choice.delta === 'object' ? choice.delta : {};

    // 1. Strictly isolate reasoning_content / reasoning from sentinel parser.
    const reasoningOut = {};
    if (typeof delta.reasoning_content === 'string' && delta.reasoning_content.length > 0) {
      reasoningOut.reasoning_content = delta.reasoning_content;
    }
    if (typeof delta.reasoning === 'string' && delta.reasoning.length > 0) {
      reasoningOut.reasoning = delta.reasoning;
    }
    if (Object.keys(reasoningOut).length > 0) {
      emitDelta(controller, reasoningOut);
    }

    // 2. Feed delta.content incrementally into sentinel protocol state machine.
    if (typeof delta.content === 'string' && delta.content.length > 0) {
      const emitted = parser.feed(delta.content);
      for (const d of emitted) {
        emitDelta(controller, d);
      }
      if (emitted.length === 0 && parser.inToolCall && t - lastEmitAt >= 2000) {
        lastEmitAt = t;
        controller.enqueue(encoder.encode(': tt-keepalive\n\n'));
      }
    }
  };

  return new TransformStream({
    transform(chunk, controller) {
      for (const ev of sse.push(chunk)) {
        processEventData(ev, controller);
      }
    },
    flush(controller) {
      for (const ev of sse.flush()) {
        processEventData(ev, controller);
      }
      const upstreamOk = (seenDone || upstreamFinishReason !== null) && upstreamEvents > 0;
      try {
        const {tail, finishReason} = parser.finalize(upstreamFinishReason, {eofClean: upstreamOk});
        for (const d of tail) {
          emitDelta(controller, d);
        }
        emitDelta(controller, {}, finishReason);
        if (lastUsage) {
          enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
        }
        controller.enqueue(encoder.encode('data: [DONE]\n\n'));
        emitSummary({
          upstream_stream_ok: upstreamOk,
          local_synthesis_ok: true,
          incomplete_abort: false,
          finish_reason: finishReason,
        });
      } catch (err) {
        // Incomplete or interrupted tool call: NEVER emit finish_reason: tool_calls or [DONE].
        const errPayload = {
          error: {
            message: `Incomplete translated tool call: ${err?.message ?? String(err)}`,
            type: 'provider.transport',
            code: err?.code ?? 'INCOMPLETE_TOOL_CALL',
          },
        };
        controller.enqueue(encoder.encode(`data: ${JSON.stringify(errPayload)}\n\n`));
        emitSummary({
          upstream_stream_ok: upstreamOk,
          local_synthesis_ok: false,
          incomplete_abort: true,
          abort_reason: err?.message ?? String(err),
          finish_reason: null,
        });
      }
    },
    cancel(reason) {
      emitSummary({
        upstream_stream_ok: false,
        local_synthesis_ok: false,
        incomplete_abort: parser.inToolCall,
        cancelled: true,
        cancel_reason: String(reason ?? 'cancelled'),
      });
    },
  });
}

export function transformNonStreamingJson(data, reqCtx, {onSummary = null} = {}) {
  const choices = Array.isArray(data?.choices) ? data.choices : [];
  if (choices.length === 0) return {ok: true, data};
  const choice = choices[0];
  const msg = choice.message && typeof choice.message === 'object' ? choice.message : {};
  const content = typeof msg.content === 'string' ? msg.content : '';
  const parser = new ProtocolStreamParser(reqCtx.token, reqCtx.toolMap);
  const deltas = parser.feed(content);
  let tail;
  let finishReason;
  try {
    ({tail, finishReason} = parser.finalize(choice.finish_reason || 'stop', {eofClean: true}));
  } catch (err) {
    if (typeof onSummary === 'function') {
      onSummary({
        requestId: reqCtx.requestId,
        sessionID: reqCtx.sessionID,
        upstream_stream_ok: true,
        local_synthesis_ok: false,
        incomplete_abort: true,
        abort_reason: err?.message ?? String(err),
      });
    }
    return {
      ok: false,
      error: {
        error: {
          message: `Incomplete translated tool call: ${err?.message ?? String(err)}`,
          type: 'provider.transport',
          code: 'INCOMPLETE_TOOL_CALL',
        },
      },
    };
  }
  const textParts = [...deltas, ...tail].filter(d => typeof d.content === 'string').map(d => d.content);
  const nextMsg = {...msg};
  if (parser.emittedCalls.length > 0) {
    nextMsg.content = textParts.length ? textParts.join('') : null;
    nextMsg.tool_calls = parser.emittedCalls.map(c => ({
      id: c.id,
      type: 'function',
      function: {name: c.name, arguments: c.serializedArgs},
    }));
  } else {
    nextMsg.content = textParts.join('');
  }
  const out = {...data, choices: [{...choice, message: nextMsg, finish_reason: finishReason}]};
  if (typeof onSummary === 'function') {
    onSummary({
      requestId: reqCtx.requestId,
      sessionID: reqCtx.sessionID,
      upstream_stream_ok: true,
      local_synthesis_ok: true,
      incomplete_abort: false,
      finish_reason: finishReason,
      tool_calls: parser.emittedCalls.map(c => ({
        index: c.index,
        id: c.id,
        name: c.name,
        arg_bytes: c.argBytes,
        arg_sha256: c.argSha256,
        schema_valid: true,
      })),
    });
  }
  return {ok: true, data: out};
}
