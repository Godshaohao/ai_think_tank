// Unified Incremental Live-Text + Atomic Protocol Response Transform (P2.3).
//
// Uses the EXACT SAME OutsideProtocolScanner as complete codec parsing (`parseCompleteContent`),
// guaranteeing 100% identical outputs across 1-byte, random-chunk, and full-SSE inputs.
import {IncrementalSSEParser, formatSSEChunk, formatSSEUsageOnly} from './sse.mjs';
import {OutsideProtocolScanner} from './codecs/scanner.mjs';

export const DEFAULT_MAX_BUFFER_BYTES = 4 * 1024 * 1024; // 4 MiB per-request protocol buffer

const ERROR_TYPE_BY_OUTCOME = Object.freeze({
  TOOL_PROTOCOL_MISMATCH: 'protocol.mismatch',
  TOOL_SCHEMA_INVALID: 'protocol.schema_invalid',
  INCOMPLETE_TOOL_CALL: 'protocol.incomplete_call',
  BUFFER_LIMIT_EXCEEDED: 'adapter.resource_limit',
  UPSTREAM_TRANSPORT_ERROR: 'provider.transport',
});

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

function enforceHostConstraints(parsed, reqCtx) {
  const calls = parsed.calls ?? [];
  const tc = reqCtx.toolChoice ?? {mode: 'auto', name: null};
  if (tc.mode === 'none' && calls.length > 0) {
    return {ok: false, outcome: 'TOOL_PROTOCOL_MISMATCH', reason: 'tool_choice_none_violation'};
  }
  if (tc.mode === 'required' && calls.length === 0) {
    return {ok: false, outcome: 'TOOL_PROTOCOL_MISMATCH', reason: 'tool_choice_required_missing'};
  }
  if (tc.mode === 'named' && tc.name) {
    if (calls.length === 0) {
      return {ok: false, outcome: 'TOOL_PROTOCOL_MISMATCH', reason: `tool_choice_named_missing:${tc.name}`};
    }
    const wrong = calls.find(c => c.name !== tc.name);
    if (wrong) {
      return {ok: false, outcome: 'TOOL_SCHEMA_INVALID', reason: `tool_choice_name_mismatch:expected_${tc.name}:got_${wrong.name}`};
    }
  }
  if (reqCtx.parallelToolCalls === false && calls.length > 1) {
    return {ok: false, outcome: 'TOOL_PROTOCOL_MISMATCH', reason: `parallel_tool_calls_forbidden:got_${calls.length}`};
  }
  return {ok: true};
}

export function createResponseTransform(
  reqCtx,
  {
    onSummary = null,
    onLifecycleEnd = null,
    getActiveCount = null,
    emitChunkSize = 16384,
    maxBufferBytes = DEFAULT_MAX_BUFFER_BYTES,
    now = Date.now,
  } = {},
) {
  const sse = new IncrementalSSEParser({maxEventBytes: maxBufferBytes});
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

  const protoParts = [];
  let bufferedBytes = 0;
  let peakBufferedBytes = 0;
  let bufferOverflowed = false;
  let liveTextBytesEmitted = 0;

  const tStart = reqCtx.startedAtMs ?? now();
  let upstreamFirstAt = null;
  let upstreamLastAt = null;
  let transformedFirstAt = null;
  let transformedLastAt = null;
  let lastEmitAt = tStart;
  let finalized = false;
  let activeController = null;

  const finishLifecycle = (terminalState, summaryExtra) => {
    if (finalized) return;
    finalized = true;
    const cleanupOk = typeof onLifecycleEnd === 'function' ? Boolean(onLifecycleEnd(terminalState)) : true;
    if (typeof onSummary !== 'function') return;
    const rssMb = Math.round((process.memoryUsage().rss / (1024 * 1024)) * 10) / 10;
    onSummary({
      requestId: reqCtx.requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      codec: reqCtx.codecName,
      model,
      correlation: reqCtx.correlation ?? 'unknown',
      lifecycle_state: terminalState,
      cleanup_ok: cleanupOk,
      active_requests: typeof getActiveCount === 'function' ? getActiveCount() : null,
      rss_mb: rssMb,
      request_elapsed_ms: Math.max(0, now() - tStart),
      rewrite_ms: reqCtx.rewriteMs ?? null,
      upstream_sse_events: upstreamEvents,
      invalid_json_events: invalidJsonEvents,
      transformed_sse_events: transformedEvents,
      live_text_bytes_emitted: liveTextBytesEmitted,
      buffered_bytes: bufferedBytes,
      peak_buffered_bytes: peakBufferedBytes,
      upstream_first_sse_ms: upstreamFirstAt !== null ? upstreamFirstAt - tStart : null,
      upstream_last_sse_ms: upstreamLastAt !== null ? upstreamLastAt - tStart : null,
      transformed_first_sse_ms: transformedFirstAt !== null ? transformedFirstAt - tStart : null,
      transformed_last_sse_ms: transformedLastAt !== null ? transformedLastAt - tStart : null,
      usage: lastUsage,
      ...summaryExtra,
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
    if (typeof d.content === 'string') {
      liveTextBytesEmitted += Buffer.byteLength(d.content, 'utf8');
    }
    enqueueChunk(controller, formatSSEChunk({id: chunkId, created, model, delta: d, finishReason}));
  };

  const emitErrorAndAbort = (controller, {outcome, reason, upstreamOk, terminalState = 'FAILED'}) => {
    const errType = ERROR_TYPE_BY_OUTCOME[outcome] ?? 'provider.transport';
    const errPayload = {
      error: {
        message: `${outcome}: ${reason}`,
        type: errType,
        code: outcome,
      },
    };
    controller.enqueue(encoder.encode(`data: ${JSON.stringify(errPayload)}\n\n`));
    finishLifecycle(terminalState, {
      outcome,
      error_type: errType,
      error_reason: reason,
      upstream_stream_ok: upstreamOk,
      local_synthesis_ok: false,
      incomplete_abort: outcome === 'INCOMPLETE_TOOL_CALL' || outcome === 'UPSTREAM_TRANSPORT_ERROR',
      finish_reason: null,
      tool_calls: [],
    });
  };

  const scanner = new OutsideProtocolScanner({
    triggers: reqCtx.codec?.triggerPrefixes ?? [],
    onPlainText: text => {
      if (activeController && text) emitDelta(activeController, {content: text});
    },
    onProtocolChunk: chunk => {
      if (!chunk || bufferOverflowed) return;
      const nBytes = Buffer.byteLength(chunk, 'utf8');
      if (bufferedBytes + nBytes > maxBufferBytes) {
        bufferOverflowed = true;
        protoParts.length = 0;
        return;
      }
      bufferedBytes += nBytes;
      if (bufferedBytes > peakBufferedBytes) peakBufferedBytes = bufferedBytes;
      protoParts.push(chunk);
      const t = now();
      if (activeController && t - lastEmitAt >= 2000) {
        lastEmitAt = t;
        activeController.enqueue(encoder.encode(': tt-keepalive\n\n'));
      }
    },
  });

  const processEventData = (dataStr, controller) => {
    const t = now();
    if (upstreamFirstAt === null) {
      upstreamFirstAt = t;
      reqCtx.transition?.('STREAMING');
    }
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

    if (typeof delta.content === 'string' && delta.content.length > 0) {
      activeController = controller;
      scanner.push(delta.content);
    }
  };

  return new TransformStream({
    transform(chunk, controller) {
      try {
        if (bufferOverflowed || sse.overflowed) return;
        for (const ev of sse.push(chunk)) {
          processEventData(ev, controller);
          if (bufferOverflowed || sse.overflowed) break;
        }
      } catch (err) {
        emitErrorAndAbort(controller, {
          outcome: 'UPSTREAM_TRANSPORT_ERROR',
          reason: `stream_transform_exception:${err?.message ?? 'unknown'}`,
          upstreamOk: false,
        });
      }
    },
    flush(controller) {
      try {
        activeController = controller;
        if (bufferOverflowed || sse.overflowed) {
          emitErrorAndAbort(controller, {
            outcome: 'BUFFER_LIMIT_EXCEEDED',
            reason: `buffer_limit_exceeded:${maxBufferBytes}`,
            upstreamOk: false,
          });
          return;
        }

        const {events: tailEvents, hadUnterminatedLine, overflowed} = sse.flush();
        if (overflowed) {
          emitErrorAndAbort(controller, {
            outcome: 'BUFFER_LIMIT_EXCEEDED',
            reason: `sse_event_limit_exceeded:${maxBufferBytes}`,
            upstreamOk: false,
          });
          return;
        }
        for (const ev of tailEvents) {
          processEventData(ev, controller);
        }

        const hasCleanFinish =
          upstreamEvents > 0
          && !hadUnterminatedLine
          && invalidJsonEvents === 0
          && (seenDone || upstreamFinishReason === 'stop' || upstreamFinishReason === 'tool_calls')
          && upstreamFinishReason !== 'length';

        if (!hasCleanFinish) {
          const outcome = scanner.inProtocol ? 'INCOMPLETE_TOOL_CALL' : 'UPSTREAM_TRANSPORT_ERROR';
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

        scanner.flush();

        if (!scanner.inProtocol) {
          const constraint = enforceHostConstraints({status: 'TEXT_RESPONSE_OK', calls: []}, reqCtx);
          if (!constraint.ok) {
            emitErrorAndAbort(controller, {outcome: constraint.outcome, reason: constraint.reason, upstreamOk: true});
            return;
          }
          reqCtx.transition?.('VALIDATED');
          emitDelta(controller, {}, upstreamFinishReason || 'stop');
          if (lastUsage) {
            enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
          }
          controller.enqueue(encoder.encode('data: [DONE]\n\n'));
          finishLifecycle('COMPLETED', {
            outcome: 'TEXT_RESPONSE_OK',
            upstream_stream_ok: true,
            local_synthesis_ok: true,
            incomplete_abort: false,
            finish_reason: upstreamFinishReason || 'stop',
            tool_calls: [],
          });
          return;
        }

        // Entered protocol region -> parse & validate ALL calls atomically via the EXACT SAME codec parser!
        const protoContent = protoParts.join('');
        protoParts.length = 0;
        const parsed = reqCtx.codec.parseProtocolRegion(protoContent, reqCtx.toolMap);

        if (parsed.status !== 'TEXT_RESPONSE_OK' && parsed.status !== 'TOOL_CALL_VALIDATED') {
          emitErrorAndAbort(controller, {
            outcome: parsed.status,
            reason: parsed.reason ?? 'protocol_or_schema_error',
            upstreamOk: true,
          });
          return;
        }

        const constraint = enforceHostConstraints(parsed, reqCtx);
        if (!constraint.ok) {
          emitErrorAndAbort(controller, {outcome: constraint.outcome, reason: constraint.reason, upstreamOk: true});
          return;
        }

        reqCtx.transition?.('VALIDATED');
        if (parsed.text) {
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

        finishLifecycle('COMPLETED', {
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
      } catch (err) {
        emitErrorAndAbort(controller, {
          outcome: 'UPSTREAM_TRANSPORT_ERROR',
          reason: `stream_flush_exception:${err?.message ?? 'unknown'}`,
          upstreamOk: false,
        });
      }
    },
    cancel(reason) {
      protoParts.length = 0;
      finishLifecycle('CANCELLED', {
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        upstream_stream_ok: false,
        local_synthesis_ok: false,
        incomplete_abort: scanner.inProtocol,
        cancelled: true,
        cancel_reason: String(reason ?? 'cancelled'),
        tool_calls: [],
      });
    },
  });
}

export function transformNonStreamingJson(data, reqCtx, {onSummary = null, onLifecycleEnd = null} = {}) {
  const choices = Array.isArray(data?.choices) ? data.choices : [];
  if (choices.length === 0) {
    onLifecycleEnd?.('COMPLETED');
    return {ok: true, status: 200, data};
  }
  const choice = choices[0];
  const msg = choice.message && typeof choice.message === 'object' ? choice.message : {};
  const content = typeof msg.content === 'string' ? msg.content : '';
  if (choice.finish_reason === 'length') {
    onLifecycleEnd?.('FAILED');
    const err = {
      error: {
        message: 'INCOMPLETE_TOOL_CALL: upstream_truncated_length',
        type: ERROR_TYPE_BY_OUTCOME.INCOMPLETE_TOOL_CALL,
        code: 'INCOMPLETE_TOOL_CALL',
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: 'INCOMPLETE_TOOL_CALL', upstream_stream_ok: false, local_synthesis_ok: false});
    return {ok: false, status: 422, error: err};
  }

  const parsed = reqCtx.codec.parseCompleteContent(content, reqCtx.toolMap);
  if (parsed.status !== 'TEXT_RESPONSE_OK' && parsed.status !== 'TOOL_CALL_VALIDATED') {
    onLifecycleEnd?.('FAILED');
    const err = {
      error: {
        message: `${parsed.status}: ${parsed.reason ?? 'protocol_error'}`,
        type: ERROR_TYPE_BY_OUTCOME[parsed.status] ?? 'protocol.mismatch',
        code: parsed.status,
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: parsed.status, upstream_stream_ok: true, local_synthesis_ok: false});
    return {ok: false, status: 422, error: err};
  }

  const constraint = enforceHostConstraints(parsed, reqCtx);
  if (!constraint.ok) {
    onLifecycleEnd?.('FAILED');
    const err = {
      error: {
        message: `${constraint.outcome}: ${constraint.reason}`,
        type: ERROR_TYPE_BY_OUTCOME[constraint.outcome] ?? 'protocol.mismatch',
        code: constraint.outcome,
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: constraint.outcome, upstream_stream_ok: true, local_synthesis_ok: false});
    return {ok: false, status: 422, error: err};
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
  onLifecycleEnd?.('COMPLETED');
  onSummary?.({
    requestId: reqCtx.requestId,
    outcome: parsed.status,
    upstream_stream_ok: true,
    local_synthesis_ok: true,
    finish_reason: finalFinish,
    tool_calls: calls.map((c, idx) => ({index: idx, id: c.id, name: c.name, arg_bytes: c.argBytes, arg_sha256: c.argSha256, schema_valid: true})),
  });
  return {ok: true, status: 200, data: out};
}
