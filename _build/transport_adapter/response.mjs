// Phase-1 Correctness-First Atomic SSE Response Transform.
//
// Key P0/P1 reliability invariants:
// 1. Upstream text streams continuously (avoiding 60s upstream gateway tool-buffer timeout);
//    local response buffers content within a strict bounded byte limit (`maxBufferBytes`, default 4 MiB)
//    and emits `: tt-keepalive` comments while receiving.
// 2. `reasoning_content` / `reasoning` streams immediately and is strictly isolated from tool parsing.
// 3. ZERO tool calls are emitted before the upstream stream terminates cleanly AND all tool calls
//    pass full recursive Schema validation — eliminating partial tool execution on late stream failure.
// 4. Explicit 6-state outcome taxonomy:
//    TEXT_RESPONSE_OK | TOOL_CALL_VALIDATED | TOOL_PROTOCOL_MISMATCH |
//    TOOL_SCHEMA_INVALID | INCOMPLETE_TOOL_CALL | UPSTREAM_TRANSPORT_ERROR
//    Protocol/schema/completeness failures NEVER masquerade as finish_reason:"stop" text success!
import {IncrementalSSEParser, formatSSEChunk, formatSSEUsageOnly} from './sse.mjs';
import {DSML_MARKER_RE} from './codecs/dsml.mjs';

export const DEFAULT_MAX_BUFFER_BYTES = 4 * 1024 * 1024; // 4 MiB bounded local buffer

function emitChunkedToolCall(emitDelta, index, call, chunkSize) {
  const args = call.serializedArgs;
  const step = Math.max(256, chunkSize);
  emitDelta({
    tool_calls: [
      {
        index,
        id: call.id,
        type: 'function',
        function: {name: call.name, arguments: args.slice(0, step)},
      },
    ],
  });
  for (let pos = step; pos < args.length; pos += step) {
    emitDelta({
      tool_calls: [
        {
          index,
          function: {arguments: args.slice(pos, pos + step)},
        },
      ],
    });
  }
}

export function createResponseTransform(
  reqCtx,
  {
    onSummary = null,
    emitChunkSize = 16384,
    maxBufferBytes = DEFAULT_MAX_BUFFER_BYTES,
    now = Date.now,
  } = {},
) {
  const sse = new IncrementalSSEParser();
  const encoder = new TextEncoder();

  let chunkId = `chatcmpl-tt-${reqCtx.requestId}`;
  let created = Math.floor(now() / 1000);
  let model = reqCtx.model || 'unknown';
  let roleSent = false;
  let seenDone = false;
  let upstreamFinishReason = null;
  let lastUsage = null;
  let upstreamEvents = 0;
  let invalidJsonEvents = 0;
  let transformedEvents = 0;

  const contentParts = [];
  let bufferedBytes = 0;
  let bufferOverflowed = false;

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
      codec: reqCtx.codecName,
      model,
      correlation: reqCtx.correlation ?? 'unknown',
      upstream_sse_events: upstreamEvents,
      invalid_json_events: invalidJsonEvents,
      transformed_sse_events: transformedEvents,
      buffered_bytes: bufferedBytes,
      upstream_first_sse_ms: upstreamFirstAt !== null ? upstreamFirstAt - tStart : null,
      upstream_last_sse_ms: upstreamLastAt !== null ? upstreamLastAt - tStart : null,
      transformed_first_sse_ms: transformedFirstAt !== null ? transformedFirstAt - tStart : null,
      transformed_last_sse_ms: transformedLastAt !== null ? transformedLastAt - tStart : null,
      usage: lastUsage,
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

  const emitErrorAndAbort = (controller, {outcome, reason, upstreamOk}) => {
    const errPayload = {
      error: {
        message: `${outcome}: ${reason}`,
        type: 'provider.transport',
        code: outcome,
      },
    };
    controller.enqueue(encoder.encode(`data: ${JSON.stringify(errPayload)}\n\n`));
    emitSummary({
      outcome,
      error_reason: reason,
      upstream_stream_ok: upstreamOk,
      local_synthesis_ok: false,
      incomplete_abort: outcome === 'INCOMPLETE_TOOL_CALL' || outcome === 'UPSTREAM_TRANSPORT_ERROR',
      finish_reason: null,
      tool_calls: [],
    });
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
      invalidJsonEvents++;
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

    // 1. Strictly isolate reasoning_content / reasoning from tool parsing and forward live.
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

    // 2. Bounded local accumulation of delta.content (atomic validation before emitting any tool_calls).
    if (typeof delta.content === 'string' && delta.content.length > 0) {
      const pieceBytes = Buffer.byteLength(delta.content, 'utf8');
      if (bufferedBytes + pieceBytes > maxBufferBytes) {
        bufferOverflowed = true;
        return;
      }
      bufferedBytes += pieceBytes;
      contentParts.push(delta.content);
      if (t - lastEmitAt >= 2000) {
        lastEmitAt = t;
        controller.enqueue(encoder.encode(': tt-keepalive\n\n'));
      }
    }
  };

  return new TransformStream({
    transform(chunk, controller) {
      if (bufferOverflowed) return;
      for (const ev of sse.push(chunk)) {
        processEventData(ev, controller);
        if (bufferOverflowed) break;
      }
    },
    flush(controller) {
      if (bufferOverflowed) {
        emitErrorAndAbort(controller, {
          outcome: 'UPSTREAM_TRANSPORT_ERROR',
          reason: `buffer_limit_exceeded:${maxBufferBytes}`,
          upstreamOk: false,
        });
        return;
      }

      const {events: tailEvents, hadUnterminatedLine} = sse.flush();
      for (const ev of tailEvents) {
        processEventData(ev, controller);
      }

      const fullContent = contentParts.join('');
      const hasCleanFinish =
        upstreamEvents > 0
        && !hadUnterminatedLine
        && invalidJsonEvents === 0
        && (seenDone || upstreamFinishReason === 'stop' || upstreamFinishReason === 'tool_calls')
        && upstreamFinishReason !== 'length';

      // Strict SSE completion check: abnormal EOF / length truncation / malformed JSON MUST fail explicitly.
      if (!hasCleanFinish) {
        const looksLikeTool =
          DSML_MARKER_RE.test(fullContent)
          || fullContent.includes('<<<TT_CALL_');
        const outcome = looksLikeTool ? 'INCOMPLETE_TOOL_CALL' : 'UPSTREAM_TRANSPORT_ERROR';
        const reason = upstreamFinishReason === 'length'
          ? 'upstream_truncated_length'
          : hadUnterminatedLine
            ? 'unterminated_sse_line'
            : invalidJsonEvents > 0
              ? `malformed_sse_json_events:${invalidJsonEvents}`
              : 'missing_upstream_done_or_finish_reason';
        emitErrorAndAbort(controller, {outcome, reason, upstreamOk: false});
        return;
      }

      // Full response cleanly received -> parse & validate ALL tool calls atomically via selected codec.
      const parsed = reqCtx.codec.parseCompleteContent(fullContent, reqCtx.toolMap);

      if (parsed.status !== 'TEXT_RESPONSE_OK' && parsed.status !== 'TOOL_CALL_VALIDATED') {
        emitErrorAndAbort(controller, {
          outcome: parsed.status,
          reason: parsed.reason ?? 'protocol_or_schema_error',
          upstreamOk: true,
        });
        return;
      }

      if (parsed.text) {
        // Stream plain text in bounded pieces
        const step = Math.max(256, emitChunkSize);
        for (let pos = 0; pos < parsed.text.length; pos += step) {
          emitDelta(controller, {content: parsed.text.slice(pos, pos + step)});
        }
      }

      const validatedCalls = parsed.calls ?? [];
      for (let i = 0; i < validatedCalls.length; i++) {
        emitChunkedToolCall(d => emitDelta(controller, d), i, validatedCalls[i], emitChunkSize);
      }

      const finalFinish = validatedCalls.length > 0 ? 'tool_calls' : (upstreamFinishReason || 'stop');
      emitDelta(controller, {}, finalFinish);
      if (lastUsage) {
        enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
      }
      controller.enqueue(encoder.encode('data: [DONE]\n\n'));

      emitSummary({
        outcome: parsed.status,
        upstream_stream_ok: true,
        local_synthesis_ok: true,
        incomplete_abort: false,
        finish_reason: finalFinish,
        tool_calls: validatedCalls.map((c, idx) => ({
          index: idx,
          id: c.id,
          name: c.name,
          arg_bytes: c.argBytes,
          arg_sha256: c.argSha256,
          schema_valid: true,
        })),
      });
    },
    cancel(reason) {
      contentParts.length = 0;
      emitSummary({
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        upstream_stream_ok: false,
        local_synthesis_ok: false,
        incomplete_abort: true,
        cancelled: true,
        cancel_reason: String(reason ?? 'cancelled'),
        tool_calls: [],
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
  if (choice.finish_reason === 'length') {
    const err = {
      error: {
        message: 'INCOMPLETE_TOOL_CALL: upstream_truncated_length',
        type: 'provider.transport',
        code: 'INCOMPLETE_TOOL_CALL',
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: 'INCOMPLETE_TOOL_CALL', upstream_stream_ok: false, local_synthesis_ok: false});
    return {ok: false, error: err};
  }

  const parsed = reqCtx.codec.parseCompleteContent(content, reqCtx.toolMap);
  if (parsed.status !== 'TEXT_RESPONSE_OK' && parsed.status !== 'TOOL_CALL_VALIDATED') {
    const err = {
      error: {
        message: `${parsed.status}: ${parsed.reason ?? 'protocol_error'}`,
        type: 'provider.transport',
        code: parsed.status,
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: parsed.status, upstream_stream_ok: true, local_synthesis_ok: false});
    return {ok: false, error: err};
  }

  const nextMsg = {...msg};
  const calls = parsed.calls ?? [];
  if (calls.length > 0) {
    nextMsg.content = parsed.text ? parsed.text : null;
    nextMsg.tool_calls = calls.map(c => ({
      id: c.id,
      type: 'function',
      function: {name: c.name, arguments: c.serializedArgs},
    }));
  } else {
    nextMsg.content = parsed.text;
  }
  const finalFinish = calls.length > 0 ? 'tool_calls' : (choice.finish_reason || 'stop');
  const out = {...data, choices: [{...choice, message: nextMsg, finish_reason: finalFinish}]};
  onSummary?.({
    requestId: reqCtx.requestId,
    outcome: parsed.status,
    upstream_stream_ok: true,
    local_synthesis_ok: true,
    finish_reason: finalFinish,
    tool_calls: calls.map((c, idx) => ({index: idx, id: c.id, name: c.name, arg_bytes: c.argBytes, arg_sha256: c.argSha256, schema_valid: true})),
  });
  return {ok: true, data: out};
}
