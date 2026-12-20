// Live-Text Streaming + Atomic Protocol-Only Bounded Buffering Response Transform (P2.2).
//
// Invariants:
// 1. `reasoning_content` / `reasoning` streams LIVE immediately (strictly isolated from tool parsing).
// 2. Ordinary plain text AND Markdown fenced code blocks stream LIVE immediately (minimal prefix holdback).
// 3. Only once an un-fenced protocol trigger appears does it enter bounded `BUFFERING_PROTOCOL`
//    (<= maxBufferBytes), validating ALL tool calls atomically after clean EOF before emitting
//    ANY `delta.tool_calls` (zero partial tool execution risk!).
// 4. Enforces host `tool_choice` (`none` / `required` / named) and `parallel_tool_calls: false`.
// 5. Distinguishes error categories cleanly (`protocol.mismatch`, `protocol.schema_invalid`,
//    `protocol.incomplete_call`, `adapter.resource_limit`, `provider.transport`) so Runtime Retry
//    never treats model protocol/schema mistakes as network outages.
import {IncrementalSSEParser, formatSSEChunk, formatSSEUsageOnly} from './sse.mjs';
import {DSML_MARKER_RE} from './codecs/dsml.mjs';

export const DEFAULT_MAX_BUFFER_BYTES = 4 * 1024 * 1024; // 4 MiB per-request default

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

function findEarliestTrigger(text, triggers) {
  let best = -1;
  for (const t of triggers) {
    const idx = text.indexOf(t);
    if (idx >= 0 && (best < 0 || idx < best)) best = idx;
  }
  return best;
}

function maxPartialPrefixHold(text, markers) {
  let hold = 0;
  for (const m of markers) {
    const limit = Math.min(text.length, m.length - 1);
    for (let k = limit; k > hold; k--) {
      if (text.endsWith(m.slice(0, k))) {
        hold = k;
        break;
      }
    }
  }
  return hold;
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
  const sse = new IncrementalSSEParser();
  const encoder = new TextEncoder();
  const triggers = Array.isArray(reqCtx.codec?.triggerPrefixes) && reqCtx.codec.triggerPrefixes.length > 0
    ? reqCtx.codec.triggerPrefixes
    : ['<|DSML|', '<\uff5cDSML\uff5c', '<<<TT_'];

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

  // Live-streaming state machine:
  // - LIVE_TEXT: streams plain text and fenced Markdown code blocks live immediately.
  // - BUFFERING_PROTOCOL: entered only when an un-fenced protocol trigger is detected;
  //   buffers up to maxBufferBytes until clean EOF + atomic validation.
  let streamState = 'LIVE_TEXT';
  let liveBuf = '';
  let atLineStart = true;
  let inFenceChar = null; // '`' or '~'
  let inFenceLen = 0;
  let inInlineTicks = 0;

  const protoParts = [];
  let bufferedBytes = 0;
  let bufferOverflowed = false;
  let liveTextBytesEmitted = 0;

  const tStart = reqCtx.startedAtMs ?? now();
  let upstreamFirstAt = null;
  let upstreamLastAt = null;
  let transformedFirstAt = null;
  let transformedLastAt = null;
  let lastEmitAt = tStart;
  let finalized = false;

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
      upstream_sse_events: upstreamEvents,
      invalid_json_events: invalidJsonEvents,
      transformed_sse_events: transformedEvents,
      live_text_bytes_emitted: liveTextBytesEmitted,
      buffered_bytes: bufferedBytes,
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

  const appendToProtoBuffer = (str, controller, t) => {
    if (!str) return;
    const nBytes = Buffer.byteLength(str, 'utf8');
    if (bufferedBytes + nBytes > maxBufferBytes) {
      bufferOverflowed = true;
      return;
    }
    bufferedBytes += nBytes;
    protoParts.push(str);
    if (t - lastEmitAt >= 2000) {
      lastEmitAt = t;
      controller.enqueue(encoder.encode(': tt-keepalive\n\n'));
    }
  };

  // Incrementally scan `liveBuf` line-by-line / char-by-char so plain text & Markdown code fences
  // stream live immediately while un-fenced protocol triggers switch to bounded BUFFERING_PROTOCOL.
  const drainLiveBuffer = (controller, t, {isEof = false} = {}) => {
    const holdMarkers = [...triggers, '```', '~~~'];
    while (liveBuf.length > 0 && streamState === 'LIVE_TEXT') {
      // Case A: inside fenced code block -> stream line-by-line until closing fence!
      if (inFenceChar !== null) {
        const nl = liveBuf.indexOf('\n');
        if (nl < 0) {
          if (!isEof) break; // wait for complete line to recognize closing fence cleanly
          emitDelta(controller, {content: liveBuf});
          liveBuf = '';
          break;
        }
        const lineWithNl = liveBuf.slice(0, nl + 1);
        liveBuf = liveBuf.slice(nl + 1);
        const trimmed = lineWithNl.replace(/\r?\n$/, '').replace(/^ {0,3}/, '');
        if (trimmed.length >= inFenceLen && trimmed.startsWith(inFenceChar.repeat(inFenceLen)) && new RegExp(`^\\${inFenceChar}+\\s*$`).test(trimmed)) {
          inFenceChar = null;
          inFenceLen = 0;
        }
        atLineStart = true;
        emitDelta(controller, {content: lineWithNl});
        continue;
      }

      // Case B: inside inline backtick span -> stream until matching closing backticks!
      if (inInlineTicks > 0) {
        const delim = '`'.repeat(inInlineTicks);
        const closeIdx = liveBuf.indexOf(delim);
        if (closeIdx >= 0) {
          const piece = liveBuf.slice(0, closeIdx + delim.length);
          liveBuf = liveBuf.slice(closeIdx + delim.length);
          inInlineTicks = 0;
          atLineStart = piece.endsWith('\n');
          emitDelta(controller, {content: piece});
          continue;
        }
        if (isEof) {
          emitDelta(controller, {content: liveBuf});
          liveBuf = '';
          inInlineTicks = 0;
          break;
        }
        const hold = Math.min(liveBuf.length, inInlineTicks);
        const safe = liveBuf.length - hold;
        if (safe > 0) {
          const piece = liveBuf.slice(0, safe);
          liveBuf = liveBuf.slice(safe);
          atLineStart = piece.endsWith('\n');
          emitDelta(controller, {content: piece});
        }
        break;
      }

      // Case C: normal prose outside fences/inline code
      // Check if line starts with potential fence (`   ``` ` or `~~~`)
      if (atLineStart) {
        const mLead = liveBuf.match(/^ {0,3}(`{1,}|~{1,})/);
        if (mLead) {
          const run = mLead[1];
          const ch = run[0];
          const nl = liveBuf.indexOf('\n');
          if (run.length < 3 && mLead[0].length === liveBuf.length && !isEof) {
            break; // wait for more chars to know if it's a 3+ fence
          }
          if (run.length >= 3) {
            if (nl < 0 && !isEof) break; // wait for end of opening fence info line
            const lineWithNl = nl >= 0 ? liveBuf.slice(0, nl + 1) : liveBuf;
            const info = lineWithNl.slice(mLead[0].length).replace(/\r?\n$/, '');
            if (ch === '~' || !info.includes('`')) {
              liveBuf = nl >= 0 ? liveBuf.slice(nl + 1) : '';
              inFenceChar = ch;
              inFenceLen = run.length;
              atLineStart = true;
              emitDelta(controller, {content: lineWithNl});
              continue;
            }
          }
        } else if (/^ {1,3}$/.test(liveBuf) && !isEof) {
          break; // wait to see if leading spaces precede a fence
        }
      }

      // Find earliest event of interest: un-fenced protocol trigger, newline (for next line's fence check), or backtick
      const trigIdx = findEarliestTrigger(liveBuf, triggers);
      const tickIdx = liveBuf.indexOf('`');
      const nlIdx = liveBuf.indexOf('\n');

      // Pick the earliest of trigger / backtick / newline
      let nextSpecial = liveBuf.length;
      let kind = 'none';
      if (trigIdx >= 0 && trigIdx < nextSpecial) { nextSpecial = trigIdx; kind = 'trigger'; }
      if (tickIdx >= 0 && tickIdx < nextSpecial) { nextSpecial = tickIdx; kind = 'tick'; }
      if (nlIdx >= 0 && nlIdx < nextSpecial) { nextSpecial = nlIdx; kind = 'nl'; }

      if (kind === 'trigger') {
        if (nextSpecial > 0) {
          const before = liveBuf.slice(0, nextSpecial);
          emitDelta(controller, {content: before});
          liveBuf = liveBuf.slice(nextSpecial);
        }
        streamState = 'BUFFERING_PROTOCOL';
        appendToProtoBuffer(liveBuf, controller, t);
        liveBuf = '';
        break;
      }

      if (kind === 'nl') {
        const piece = liveBuf.slice(0, nlIdx + 1);
        liveBuf = liveBuf.slice(nlIdx + 1);
        atLineStart = true;
        emitDelta(controller, {content: piece});
        continue;
      }

      if (kind === 'tick') {
        if (tickIdx > 0) {
          const before = liveBuf.slice(0, tickIdx);
          liveBuf = liveBuf.slice(tickIdx);
          atLineStart = false;
          emitDelta(controller, {content: before});
        }
        // Count consecutive backticks
        let endTicks = 0;
        while (endTicks < liveBuf.length && liveBuf[endTicks] === '`') endTicks++;
        if (endTicks === liveBuf.length && !isEof) break; // wait to finish backtick run
        const ticks = liveBuf.slice(0, endTicks);
        liveBuf = liveBuf.slice(endTicks);
        inInlineTicks = endTicks;
        atLineStart = false;
        emitDelta(controller, {content: ticks});
        continue;
      }

      // No trigger, no newline, no backtick in `liveBuf`: flush everything except potential marker prefix holdback!
      if (isEof) {
        emitDelta(controller, {content: liveBuf});
        liveBuf = '';
        break;
      }
      const hold = maxPartialPrefixHold(liveBuf, holdMarkers);
      const flushLen = liveBuf.length - hold;
      if (flushLen > 0) {
        const piece = liveBuf.slice(0, flushLen);
        liveBuf = liveBuf.slice(flushLen);
        atLineStart = false;
        emitDelta(controller, {content: piece});
      }
      break;
    }
  };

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

    // 1. Always forward reasoning_content / reasoning live immediately.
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

    // 2. Live plain-text streaming vs bounded protocol-only buffering.
    if (typeof delta.content === 'string' && delta.content.length > 0) {
      if (streamState === 'LIVE_TEXT') {
        liveBuf += delta.content;
        drainLiveBuffer(controller, t, {isEof: false});
      } else {
        appendToProtoBuffer(delta.content, controller, t);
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
          outcome: 'BUFFER_LIMIT_EXCEEDED',
          reason: `buffer_limit_exceeded:${maxBufferBytes}`,
          upstreamOk: false,
        });
        return;
      }

      const {events: tailEvents, hadUnterminatedLine} = sse.flush();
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
        const protoText = protoParts.join('');
        const looksLikeTool =
          streamState === 'BUFFERING_PROTOCOL'
          || DSML_MARKER_RE.test(liveBuf)
          || liveBuf.includes('<<<TT_CALL_')
          || protoText.length > 0;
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

      // Case 1: Pure plain text response (never entered BUFFERING_PROTOCOL)
      if (streamState === 'LIVE_TEXT') {
        drainLiveBuffer(controller, now(), {isEof: true});
        if (streamState === 'LIVE_TEXT') {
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
      }

      // Case 2: Protocol content buffered -> parse & validate ALL calls atomically!
      const protoContent = protoParts.join('');
      protoParts.length = 0;
      const parsed = reqCtx.codec.parseCompleteContent(protoContent, reqCtx.toolMap);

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
    },
    cancel(reason) {
      liveBuf = '';
      protoParts.length = 0;
      finishLifecycle('CANCELLED', {
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        upstream_stream_ok: false,
        local_synthesis_ok: false,
        incomplete_abort: streamState === 'BUFFERING_PROTOCOL',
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
    return {ok: true, data};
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
    return {ok: false, error: err};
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
    return {ok: false, error: err};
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
  onLifecycleEnd?.('COMPLETED');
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
