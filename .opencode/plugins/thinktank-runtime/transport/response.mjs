// Unified Incremental (Rust WASM + Deferred JSON Close) & Buffered Response Transform (P2.5).
//
// P2.5 Reliability Guarantees:
// 1. Strict Provider SSE Ending Contract (`sseEndContract`):
//    - Default `'stop_and_done'`: releasing deferred closing `}` requires BOTH `seenDone === true`
//      AND `upstreamFinishReason` in `['stop', 'tool_calls']` AND zero SSE errors/unterminated lines
//      AND not aborted by AbortSignal/cancel.
//    - `stop` followed by disconnect (missing `[DONE]`), `[DONE]` without `finish_reason` (unless
//      explicitly configured `done_only`), `length`, `content_filter`, or unknown `finish_reason`
//      (e.g. `error`/`cancelled`/`abort`) ALL fail closed and release ZERO deferred closing `}`!
//    - Preserves V4.1 spacing tolerance and safe omitted outer `</｜DSML｜ calls>` ONLY on verified
//      clean `stop + [DONE]` when every inner `</parameter>` and `</invoke>` is cleanly closed.
// 2. Unified Idempotent WASM Lifecycle:
//    - Registers `transcoder.dispose()` into `reqCtx.registerDisposer(...)` immediately at creation so
//      normal finish, upstream error, downstream cancel, AbortSignal abort, stale orphan timeout, and
//      plugin unload ALL deterministically free the WASM handle (`wasmHandles === 0`).
// 3. Accurate Telemetry Metric Naming:
//    - Distinguishes `parser_peak_buffered_bytes` (holdback + non-string buffer),
//      `emitted_arg_json_bytes` (cumulative UTF-8 argument JSON fragments sent to SDK),
//      `wasm_handles_active`, and `rss_mb`.
import {createHash} from 'node:crypto';
import {IncrementalSSEParser, formatSSEChunk, formatSSEUsageOnly} from './sse.mjs';
import {OutsideProtocolScanner} from './codecs/scanner.mjs';
import {createDsmlTranscoder, getActiveWasmHandles} from './codecs/dsml-transcoder.mjs';

export const DEFAULT_MAX_BUFFER_BYTES = 4 * 1024 * 1024; // 4 MiB per-request buffer cap

const ERROR_TYPE_BY_OUTCOME = Object.freeze({
  TOOL_PROTOCOL_MISMATCH: 'protocol.mismatch',
  TOOL_SCHEMA_INVALID: 'protocol.schema_invalid',
  INCOMPLETE_TOOL_CALL: 'protocol.incomplete_call',
  BUFFER_LIMIT_EXCEEDED: 'adapter.resource_limit',
  UPSTREAM_TRANSPORT_ERROR: 'provider.transport',
});

const CLEAN_FINISH_REASONS = new Set(['stop', 'tool_calls']);
const TRUNCATED_FINISH_REASONS = new Set(['length', 'content_filter']);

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

/**
 * Evaluate upstream SSE ending state strictly against the configured provider contract.
 * Returns:
 *   { kind: 'clean_stop', finishReason }
 *   { kind: 'truncated', finishReason, reason }
 *   { kind: 'abnormal', reason }
 */
function classifyUpstreamEnding({
  upstreamEvents,
  hadUnterminatedLine,
  invalidJsonEvents,
  seenDone,
  upstreamFinishReason,
  abortedBySignal,
  sseEndContract = 'stop_and_done',
}) {
  if (abortedBySignal) {
    return {kind: 'abnormal', reason: 'request_signal_aborted'};
  }
  if (upstreamEvents === 0) {
    return {kind: 'abnormal', reason: 'empty_upstream_sse_stream'};
  }
  if (hadUnterminatedLine) {
    return {kind: 'abnormal', reason: 'unterminated_sse_line'};
  }
  if (invalidJsonEvents > 0) {
    return {kind: 'abnormal', reason: `malformed_sse_json_events:${invalidJsonEvents}`};
  }

  // Known truncated / filtered finish reasons (even with [DONE]) MUST NEVER release deferred tool closers.
  if (upstreamFinishReason !== null && TRUNCATED_FINISH_REASONS.has(upstreamFinishReason)) {
    return {
      kind: 'truncated',
      finishReason: upstreamFinishReason,
      seenDone,
      reason: upstreamFinishReason === 'length' ? 'upstream_truncated_length' : 'upstream_content_filter',
    };
  }

  // Known clean finish reasons (`stop`, `tool_calls`): require `[DONE]` too so post-stop disconnect fails closed!
  if (upstreamFinishReason !== null && CLEAN_FINISH_REASONS.has(upstreamFinishReason)) {
    if (!seenDone) {
      return {kind: 'abnormal', reason: `missing_upstream_done_after_${upstreamFinishReason}`};
    }
    return {kind: 'clean_stop', finishReason: upstreamFinishReason};
  }

  // Missing `finish_reason`:
  if (upstreamFinishReason === null) {
    if (!seenDone) {
      return {kind: 'abnormal', reason: 'missing_upstream_done_and_finish_reason'};
    }
    if (sseEndContract === 'done_only') {
      return {kind: 'clean_stop', finishReason: 'stop'};
    }
    return {kind: 'abnormal', reason: 'missing_upstream_finish_reason'};
  }

  // Any other unknown `finish_reason` (e.g. `error`, `cancelled`, `abort`, `failed`): fail closed!
  return {kind: 'abnormal', reason: `unexpected_finish_reason:${upstreamFinishReason}`};
}

export function createResponseTransform(
  reqCtx,
  {
    onSummary = null,
    onLifecycleEnd = null,
    onProtocolFailure = null,
    onProtocolSuccess = null,
    getActiveCount = null,
    emitChunkSize = 16384,
    maxBufferBytes = DEFAULT_MAX_BUFFER_BYTES,
    now = Date.now,
  } = {},
) {
  const streamingMode = (reqCtx.codecName === 'dsml' && reqCtx.streamingMode !== 'buffered')
    ? 'incremental'
    : 'buffered';
  const sseEndContract = reqCtx.sseEndContract === 'done_only' ? 'done_only' : 'stop_and_done';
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
  let streamAbortedEarly = false;

  // Buffered-mode state
  const protoParts = [];
  let bufferedBytes = 0;
  let peakBufferedBytes = 0;
  let bufferOverflowed = false;
  let liveTextBytesEmitted = 0;
  let emittedArgJsonBytes = 0;

  // Timing telemetry
  const tStart = reqCtx.startedAtMs ?? now();
  let upstreamFirstAt = null;
  let upstreamLastAt = null;
  let transformedFirstAt = null;
  let transformedLastAt = null;
  let firstArgDeltaAt = null;
  let lastEmitAt = tStart;
  let maxEventGapMs = 0;
  let finalized = false;
  let activeController = null;

  // Incremental Rust WASM / JS parity transcoder (created only in incremental mode)
  const transcoder = streamingMode === 'incremental'
    ? createDsmlTranscoder({
        engine: reqCtx.engine ?? 'rust',
        toolMap: reqCtx.toolMap,
        toolChoice: reqCtx.toolChoice,
        parallelToolCalls: reqCtx.parallelToolCalls !== false,
        maxNonStringBytes: maxBufferBytes,
        allowOmittedOuterClose: reqCtx.allowOmittedOuterClose !== false,
        allowBareInvoke: reqCtx.allowBareInvoke !== false,
        deferredClose: true,
      })
    : null;
  let bufferedCallsEmitted = 0;

  // P0 Fix 2.2: Register idempotent transcoder.dispose() into RequestContext cleanup so
  // upstream errors, downstream cancel, AbortSignal, stale orphan timeout, and plugin unload
  // ALL guarantee zero WASM handle leaks!
  if (transcoder && typeof reqCtx.registerDisposer === 'function') {
    reqCtx.registerDisposer(() => transcoder.dispose());
  }

  const incrementalClosedCalls = [];

  const finishLifecycle = (terminalState, summaryExtra) => {
    if (finalized) return;
    finalized = true;
    const parserPeak = transcoder ? transcoder.peakBufferedBytes : peakBufferedBytes;
    const argJsonBytes = transcoder ? transcoder.emittedArgJsonBytes : emittedArgJsonBytes;
    const usedBareInvoke = transcoder ? transcoder.usedBareInvoke : false;
    const deferredCloses = transcoder ? transcoder.deferredClosesEmitted : bufferedCallsEmitted;
    if (transcoder) transcoder.dispose();
    const cleanupOk = typeof onLifecycleEnd === 'function' ? Boolean(onLifecycleEnd(terminalState)) : true;
    if (terminalState === 'COMPLETED' && typeof onProtocolSuccess === 'function') {
      try {
        onProtocolSuccess({
          requestId: reqCtx.requestId,
          sessionID: reqCtx.sessionID,
          kind: reqCtx.kind,
          outcome: summaryExtra?.outcome ?? null,
          usedBareInvoke,
        });
      } catch {}
    }
    if (typeof onSummary !== 'function') return;
    const rssMb = Math.round((process.memoryUsage().rss / (1024 * 1024)) * 10) / 10;
    onSummary({
      requestId: reqCtx.requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      codec: reqCtx.codecName,
      dialect: reqCtx.dialect ?? null,
      engine: transcoder ? transcoder.engine : (reqCtx.engine ?? 'js'),
      streaming_mode: streamingMode,
      sse_end_contract: sseEndContract,
      compat_bare_invoke: usedBareInvoke,
      deferred_closes_emitted: deferredCloses,
      is_protocol_correction: Boolean(reqCtx.isProtocolCorrection),
      protocol_correction_attempt: reqCtx.protocolCorrectionAttempt ?? 0,
      model,
      correlation: reqCtx.correlation ?? 'unknown',
      lifecycle_state: terminalState,
      cleanup_ok: cleanupOk,
      active_requests: typeof getActiveCount === 'function' ? getActiveCount() : null,
      wasm_handles_active: getActiveWasmHandles(),
      rss_mb: rssMb,
      request_elapsed_ms: Math.max(0, now() - tStart),
      rewrite_ms: reqCtx.rewriteMs ?? null,
      upstream_sse_events: upstreamEvents,
      invalid_json_events: invalidJsonEvents,
      transformed_sse_events: transformedEvents,
      live_text_bytes_emitted: liveTextBytesEmitted,
      buffered_bytes: bufferedBytes,
      peak_buffered_bytes: parserPeak,
      parser_peak_buffered_bytes: parserPeak,
      emitted_arg_json_bytes: argJsonBytes,
      upstream_first_sse_ms: upstreamFirstAt !== null ? upstreamFirstAt - tStart : null,
      upstream_last_sse_ms: upstreamLastAt !== null ? upstreamLastAt - tStart : null,
      transformed_first_sse_ms: transformedFirstAt !== null ? transformedFirstAt - tStart : null,
      transformed_last_sse_ms: transformedLastAt !== null ? transformedLastAt - tStart : null,
      first_arg_delta_ms: firstArgDeltaAt !== null ? firstArgDeltaAt - tStart : null,
      max_event_gap_ms: maxEventGapMs,
      usage: lastUsage,
      ...summaryExtra,
    });
  };

  const enqueueChunk = (controller, str) => {
    const t = now();
    if (transformedFirstAt === null) {
      transformedFirstAt = t;
    } else {
      const gap = Math.max(0, t - transformedLastAt);
      if (gap > maxEventGapMs) maxEventGapMs = gap;
    }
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
    if (Array.isArray(d.tool_calls)) {
      for (const tc of d.tool_calls) {
        if (typeof tc?.function?.arguments === 'string' && tc.function.arguments.length > 0) {
          if (firstArgDeltaAt === null) firstArgDeltaAt = now();
          emittedArgJsonBytes += Buffer.byteLength(tc.function.arguments, 'utf8');
        }
      }
    }
    enqueueChunk(controller, formatSSEChunk({id: chunkId, created, model, delta: d, finishReason}));
  };

  const emitErrorAndAbort = (controller, {outcome, reason, upstreamOk, terminalState = 'FAILED'}) => {
    streamAbortedEarly = true;
    const deferredCloses = transcoder ? transcoder.deferredClosesEmitted : bufferedCallsEmitted;
    const toolsExecuted = reqCtx.toolsExecuted ?? 0;
    const zeroExecutionConfirmed = deferredCloses === 0 && toolsExecuted === 0;
    const errType = ERROR_TYPE_BY_OUTCOME[outcome] ?? 'provider.transport';
    const errPayload = {
      error: {
        message: `${outcome}: ${reason}`,
        type: errType,
        code: outcome,
      },
    };
    if (typeof onProtocolFailure === 'function') {
      try {
        onProtocolFailure({
          requestId: reqCtx.requestId,
          sessionID: reqCtx.sessionID,
          kind: reqCtx.kind,
          dialect: reqCtx.dialect ?? 'v41',
          outcome,
          reason,
          toolNames: reqCtx.toolMap ? [...reqCtx.toolMap.keys()] : [],
          deferredClosesEmitted: deferredCloses,
          toolsExecuted,
          zeroExecutionConfirmed,
        });
      } catch {}
    }
    controller.enqueue(encoder.encode(`data: ${JSON.stringify(errPayload)}\n\n`));
    finishLifecycle(terminalState, {
      outcome,
      error_type: errType,
      error_reason: reason,
      zero_execution_confirmed: zeroExecutionConfirmed,
      tools_executed: toolsExecuted,
      upstream_stream_ok: upstreamOk,
      local_synthesis_ok: false,
      incomplete_abort: outcome === 'INCOMPLETE_TOOL_CALL' || outcome === 'UPSTREAM_TRANSPORT_ERROR',
      finish_reason: null,
      tool_calls: [],
    });
  };

  const emitTranscoderEvents = (controller, events, upstreamOk) => {
    for (const ev of events) {
      if (streamAbortedEarly) return;
      if (ev.type === 'text') {
        emitDelta(controller, {content: ev.text});
      } else if (ev.type === 'tool_start') {
        emitDelta(controller, {
          tool_calls: [
            {
              index: ev.index,
              id: ev.id,
              type: 'function',
              function: {name: ev.name, arguments: ''},
            },
          ],
        });
      } else if (ev.type === 'tool_args') {
        emitDelta(controller, {
          tool_calls: [
            {
              index: ev.index,
              function: {arguments: ev.arguments},
            },
          ],
        });
      } else if (ev.type === 'tool_closed') {
        const argBytes = Buffer.byteLength(ev.argumentsJson, 'utf8');
        const argSha256 = createHash('sha256').update(ev.argumentsJson, 'utf8').digest('hex').slice(0, 16);
        incrementalClosedCalls.push({
          index: ev.index,
          id: ev.id,
          name: ev.name,
          arg_bytes: argBytes,
          arg_sha256: argSha256,
          schema_valid: true,
        });
      } else if (ev.type === 'error') {
        emitErrorAndAbort(controller, {
          outcome: ev.code,
          reason: ev.reason,
          upstreamOk,
        });
        return;
      }
    }
  };

  // Buffered-mode scanner (used ONLY when streamingMode === 'buffered')
  const scanner = streamingMode === 'buffered'
    ? new OutsideProtocolScanner({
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
      })
    : null;

  const processEventData = (dataStr, controller) => {
    if (streamAbortedEarly) return;
    if (reqCtx.isAborted?.()) {
      emitErrorAndAbort(controller, {
        outcome: (transcoder ? transcoder.enteredProtocol : scanner.inProtocol) ? 'INCOMPLETE_TOOL_CALL' : 'UPSTREAM_TRANSPORT_ERROR',
        reason: 'request_signal_aborted',
        upstreamOk: false,
        terminalState: 'CANCELLED',
      });
      return;
    }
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
      emitErrorAndAbort(controller, {
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        reason: `malformed_sse_json_events:${invalidJsonEvents}`,
        upstreamOk: false,
      });
      return;
    }
    if (obj && typeof obj === 'object' && obj.error) {
      const msg = typeof obj.error === 'string'
        ? obj.error
        : (obj.error.message || obj.error.code || 'upstream_sse_error');
      emitErrorAndAbort(controller, {
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        reason: `upstream_sse_error:${String(msg).slice(0, 160)}`,
        upstreamOk: false,
      });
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
      if (transcoder) {
        emitTranscoderEvents(controller, transcoder.feed(delta.content), true);
      } else {
        scanner.push(delta.content);
      }
    }
  };

  return new TransformStream({
    transform(chunk, controller) {
      try {
        if (streamAbortedEarly || bufferOverflowed || sse.overflowed) return;
        for (const ev of sse.push(chunk)) {
          processEventData(ev, controller);
          if (streamAbortedEarly || bufferOverflowed || sse.overflowed) break;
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
        if (streamAbortedEarly) return;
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
          if (streamAbortedEarly) return;
        }

        const enteredProto = transcoder ? transcoder.enteredProtocol : scanner.inProtocol;
        const ending = classifyUpstreamEnding({
          upstreamEvents,
          hadUnterminatedLine,
          invalidJsonEvents,
          seenDone,
          upstreamFinishReason,
          abortedBySignal: Boolean(reqCtx.isAborted?.()),
          sseEndContract,
        });

        if (ending.kind === 'abnormal') {
          if (transcoder) transcoder.finish({cleanStop: false});
          const outcome = enteredProto ? 'INCOMPLETE_TOOL_CALL' : 'UPSTREAM_TRANSPORT_ERROR';
          emitErrorAndAbort(controller, {
            outcome,
            reason: ending.reason,
            upstreamOk: false,
            terminalState: reqCtx.isAborted?.() ? 'CANCELLED' : 'FAILED',
          });
          return;
        }

        if (ending.kind === 'truncated') {
          if (enteredProto || !ending.seenDone) {
            if (transcoder) transcoder.finish({cleanStop: false});
            emitErrorAndAbort(controller, {
              outcome: 'INCOMPLETE_TOOL_CALL',
              reason: ending.seenDone ? ending.reason : `missing_upstream_done_after_${ending.finishReason}`,
              upstreamOk: false,
            });
            return;
          }
          // Pure plain text with `length` / `content_filter` + `[DONE]`: flush outside text & preserve exact finish_reason.
          if (transcoder) {
            emitTranscoderEvents(controller, transcoder.finish({cleanStop: false}), true);
            if (streamAbortedEarly) return;
          } else {
            scanner.flush();
          }
          if (transcoder ? transcoder.enteredProtocol : scanner.inProtocol) {
            emitErrorAndAbort(controller, {
              outcome: 'INCOMPLETE_TOOL_CALL',
              reason: ending.reason,
              upstreamOk: false,
            });
            return;
          }
          reqCtx.transition?.('VALIDATED');
          emitDelta(controller, {}, ending.finishReason);
          if (lastUsage) {
            enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
          }
          controller.enqueue(encoder.encode('data: [DONE]\n\n'));
          finishLifecycle('COMPLETED', {
            outcome: 'TEXT_RESPONSE_OK',
            upstream_stream_ok: true,
            local_synthesis_ok: true,
            incomplete_abort: false,
            finish_reason: ending.finishReason,
            tool_calls: [],
          });
          return;
        }

        // === INCREMENTAL MODE (Rust WASM / JS parity + Deferred JSON Close) ===
        if (transcoder) {
          const endEvents = transcoder.finish({cleanStop: true});
          emitTranscoderEvents(controller, endEvents, true);
          if (streamAbortedEarly || transcoder.failed) return;

          reqCtx.transition?.('VALIDATED');
          const finalFinish = incrementalClosedCalls.length > 0
            ? 'tool_calls'
            : (ending.finishReason || 'stop');
          emitDelta(controller, {}, finalFinish);
          if (lastUsage) {
            enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
          }
          controller.enqueue(encoder.encode('data: [DONE]\n\n'));
          finishLifecycle('COMPLETED', {
            outcome: incrementalClosedCalls.length > 0 ? 'TOOL_CALL_VALIDATED' : 'TEXT_RESPONSE_OK',
            upstream_stream_ok: true,
            local_synthesis_ok: true,
            incomplete_abort: false,
            finish_reason: finalFinish,
            tool_calls: incrementalClosedCalls,
          });
          return;
        }

        // === BUFFERED MODE (A/B fallback & Sentinel codec) ===
        scanner.flush();
        if (!scanner.inProtocol) {
          const constraint = enforceHostConstraints({status: 'TEXT_RESPONSE_OK', calls: []}, reqCtx);
          if (!constraint.ok) {
            emitErrorAndAbort(controller, {outcome: constraint.outcome, reason: constraint.reason, upstreamOk: true});
            return;
          }
          reqCtx.transition?.('VALIDATED');
          emitDelta(controller, {}, ending.finishReason || 'stop');
          if (lastUsage) {
            enqueueChunk(controller, formatSSEUsageOnly({id: chunkId, created, model, usage: lastUsage}));
          }
          controller.enqueue(encoder.encode('data: [DONE]\n\n'));
          finishLifecycle('COMPLETED', {
            outcome: 'TEXT_RESPONSE_OK',
            upstream_stream_ok: true,
            local_synthesis_ok: true,
            incomplete_abort: false,
            finish_reason: ending.finishReason || 'stop',
            tool_calls: [],
          });
          return;
        }

        const protoContent = protoParts.join('');
        protoParts.length = 0;
        const parsed = reqCtx.codec.parseProtocolRegion(protoContent, reqCtx.toolMap, {
          cleanStop: true,
          toolChoice: reqCtx.toolChoice,
          parallelToolCalls: reqCtx.parallelToolCalls !== false,
        });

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
          bufferedCallsEmitted++;
        }

        const finalFinish = validatedCalls.length > 0 ? 'tool_calls' : (ending.finishReason || 'stop');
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
      const enteredProto = transcoder ? transcoder.enteredProtocol : scanner.inProtocol;
      finishLifecycle('CANCELLED', {
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        upstream_stream_ok: false,
        local_synthesis_ok: false,
        incomplete_abort: enteredProto,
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
  const fr = choice.finish_reason !== undefined && choice.finish_reason !== null ? String(choice.finish_reason) : null;
  const cleanStop = fr === null || CLEAN_FINISH_REASONS.has(fr);

  const parsed = reqCtx.codec.parseCompleteContent(content, reqCtx.toolMap, {
    cleanStop,
    toolChoice: reqCtx.toolChoice,
    parallelToolCalls: reqCtx.parallelToolCalls !== false,
  });

  if (!cleanStop && parsed.status === 'TEXT_RESPONSE_OK' && (parsed.calls?.length ?? 0) === 0 && TRUNCATED_FINISH_REASONS.has(fr)) {
    onLifecycleEnd?.('COMPLETED');
    onSummary?.({
      requestId: reqCtx.requestId,
      outcome: 'TEXT_RESPONSE_OK',
      upstream_stream_ok: true,
      local_synthesis_ok: true,
      finish_reason: fr,
      tool_calls: [],
    });
    return {ok: true, status: 200, data};
  }

  if (!cleanStop) {
    onLifecycleEnd?.('FAILED');
    const reason = fr === 'length'
      ? 'upstream_truncated_length'
      : fr === 'content_filter'
        ? 'upstream_content_filter'
        : `unexpected_finish_reason:${fr}`;
    const err = {
      error: {
        message: `INCOMPLETE_TOOL_CALL: ${reason}`,
        type: ERROR_TYPE_BY_OUTCOME.INCOMPLETE_TOOL_CALL,
        code: 'INCOMPLETE_TOOL_CALL',
      },
    };
    onSummary?.({requestId: reqCtx.requestId, outcome: 'INCOMPLETE_TOOL_CALL', upstream_stream_ok: false, local_synthesis_ok: false});
    return {ok: false, status: 422, error: err};
  }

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
  const finalFinish = calls.length > 0 ? 'tool_calls' : (fr || 'stop');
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
