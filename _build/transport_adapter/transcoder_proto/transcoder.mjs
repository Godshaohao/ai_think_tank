// Minimal Incremental DSML Argument Transcoder Prototype (P2.3A — Isolated Experiment).
//
// Converges proven designs from:
// - deepseek-ai/deepseek-recipe (MIT): V3.2 / V4 / V4.1 tag variants (including V4.1 leading-space
//   `<｜DSML｜ calls>`, `<｜DSML｜ invoke>`, `<｜DSML｜ parameter>`), incremental string JSON escaping.
// - vLLM v0.23.0 PR #42879 (Apache-2.0): emit id/type/name at invoke open, stream string="true"
//   progressively with partial-tag holdback, buffer scalar string="false" for non-streaming parity.
// - Project Maya #403 (MIT): holdback only the exact closing-tag prefix (`</｜DSML｜ ?parameter>`)
//   so literal `<` inside code/HTML/XML never stalls or corrupts string streaming.
// - Tesseract ADR-0020 (concepts only): engage at name-lock, NEVER emit a parseable strict JSON
//   prefix before invoke close (prevents AI SDK premature tool finalization).
//
// Safety invariant:
// - Default abortPolicy = 'fail_closed': if stream truncates/cancels mid-call, DO NOT synthesize
//   closing `}` for coding tools (prevents truncated Write/Edit/Shell execution).
// - Never executes tools directly; only produces standard OpenAI delta.tool_calls events.

import {OutsideProtocolScanner} from '../codecs/scanner.mjs';
import {coerceScalarBySchema} from './coerce.mjs';

const FULLWIDTH_BAR = '\uff5c';

export const DSML_PROTO_TRIGGERS = Object.freeze([
  '<|DSML|',
  '<\uff5cDSML\uff5c',
  '</|DSML|',
  '</\uff5cDSML\uff5c',
]);

// Matches all 3 official DeepSeek DSML generations (V3.2 function_calls, V4 tool_calls, V4.1 leading-space calls)
// plus ASCII `|` fallback.
const ENVELOPE_OPEN_RE = /^<[|\uff5c]DSML[|\uff5c]\s*(function_calls|tool_calls|calls)\s*>/i;
const ENVELOPE_CLOSE_RE = /^<\/[|\uff5c]DSML[|\uff5c]\s*(function_calls|tool_calls|calls)\s*>/i;
const INVOKE_OPEN_RE = /^<[|\uff5c]DSML[|\uff5c]\s*invoke\b([^>]*)>/i;
const INVOKE_CLOSE_RE = /^<\/[|\uff5c]DSML[|\uff5c]\s*invoke\s*>/i;
const PARAM_OPEN_RE = /^<[|\uff5c]DSML[|\uff5c]\s*parameter\b([^>]*)>/i;

// Exact closing markers for parameter body (V3.2/V4 no-space and V4.1 single-space, fullwidth + ASCII).
const PARAM_CLOSERS = Object.freeze([
  '</\uff5cDSML\uff5c parameter>',
  '</\uff5cDSML\uff5cparameter>',
  '</|DSML| parameter>',
  '</|DSML|parameter>',
]);

// Additional structural closers checked ONLY for detecting unclosed/malformed parameter tags.
const STRUCTURAL_INVOKE_CLOSERS = Object.freeze([
  '</\uff5cDSML\uff5c invoke>',
  '</\uff5cDSML\uff5cinvoke>',
  '</|DSML| invoke>',
  '</|DSML|invoke>',
  '</\uff5cDSML\uff5c calls>',
  '</\uff5cDSML\uff5ctool_calls>',
  '</\uff5cDSML\uff5cfunction_calls>',
]);

function jsonEscapeStringContent(str) {
  // JSON.stringify(str).slice(1, -1) is homomorphism-safe across arbitrary UTF-16 code-unit
  // splits (except lone surrogates, which UTF-8 TextDecoder never splits across valid chunks).
  return JSON.stringify(str).slice(1, -1);
}

function parseTagAttrsStrict(rawAttrs) {
  const attrs = Object.create(null);
  const trimmed = rawAttrs.trim();
  if (!trimmed) return {ok: true, attrs};
  const re = /([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let lastIndex = 0;
  let m;
  while ((m = re.exec(trimmed)) !== null) {
    if (trimmed.slice(lastIndex, m.index).trim().length > 0) {
      return {ok: false, reason: 'malformed_dsml_attr_syntax'};
    }
    const k = m[1];
    if (Object.hasOwn(attrs, k)) {
      return {ok: false, reason: `duplicate_dsml_attr:${k}`};
    }
    attrs[k] = m[2] !== undefined ? m[2] : m[3];
    lastIndex = re.lastIndex;
  }
  if (trimmed.slice(lastIndex).trim().length > 0) {
    return {ok: false, reason: 'malformed_dsml_attr_tail'};
  }
  return {ok: true, attrs};
}

function partialTagOverlap(text, markers) {
  let maxHold = 0;
  for (const marker of markers) {
    const cap = Math.min(text.length, marker.length - 1);
    for (let len = cap; len > maxHold; len--) {
      if (text.endsWith(marker.slice(0, len))) {
        maxHold = len;
        break;
      }
    }
  }
  return maxHold;
}

function findEarliestMarker(text, markers) {
  let bestIdx = -1;
  let bestMarker = null;
  for (const m of markers) {
    const idx = text.indexOf(m);
    if (idx >= 0 && (bestIdx < 0 || idx < bestIdx)) {
      bestIdx = idx;
      bestMarker = m;
    }
  }
  return bestIdx >= 0 ? {index: bestIdx, marker: bestMarker} : null;
}

/**
 * Pure, synchronous, per-request incremental DSML Argument Transcoder.
 *
 * Emits event objects:
 *   { type: 'text', text }
 *   { type: 'tool_start', index, id, name }
 *   { type: 'tool_args', index, arguments }
 *   { type: 'tool_end', index, name }
 *   { type: 'error', code, reason }
 */
export class IncrementalDsmlTranscoder {
  constructor({
    toolMap = null,
    toolChoice = null,
    parallelToolCalls = true,
    abortPolicy = 'fail_closed', // 'fail_closed' | 'wire_valid_close'
    maxNonStringParamBytes = 4 * 1024 * 1024,
    maxTagBytes = 8192,
    mintId = null,
  } = {}) {
    this.toolMap = toolMap;
    this.toolChoice = toolChoice;
    this.parallelToolCalls = parallelToolCalls;
    this.abortPolicy = abortPolicy;
    this.maxNonStringParamBytes = maxNonStringParamBytes;
    this.maxTagBytes = maxTagBytes;
    this._seq = 0;
    this._mintId = mintId || ((idx) => `call_inc_${idx}_${++this._seq}`);

    // Protocol FSM state
    // 'OUTSIDE' -> 'IN_ENVELOPE' -> 'IN_INVOKE' -> 'IN_PARAM_STRING' | 'IN_PARAM_NONSTRING' -> 'AFTER_ENVELOPE'
    this.state = 'OUTSIDE';
    this._protoBuf = '';
    this._envelopeTag = null;
    this._nextToolIndex = 0;
    this._activeToolIndex = null;
    this._activeToolName = null;
    this._activeToolArgsStarted = false;
    this._activeToolSeenParams = new Set();
    this._activeParamName = null;
    this._activeParamBuf = '';
    this._completedCalls = 0;
    this._failed = false;
    this._failure = null;
    this.peakBufferedBytes = 0;

    this._pendingEvents = [];
    this._scanner = new OutsideProtocolScanner({
      triggers: DSML_PROTO_TRIGGERS,
      onPlainText: (txt) => {
        if (txt && !this._failed) {
          this._pendingEvents.push({type: 'text', text: txt});
        }
      },
      onProtocolChunk: (chunk) => {
        this._feedProtocol(chunk);
      },
    });
  }

  _trackPeak(n) {
    if (n > this.peakBufferedBytes) this.peakBufferedBytes = n;
  }

  _fail(code, reason) {
    if (this._failed) return;
    this._failed = true;
    this._failure = {code, reason};
    this._pendingEvents.push({type: 'error', code, reason});
  }

  feed(text) {
    this._pendingEvents = [];
    if (this._failed || !text) return this._pendingEvents;
    this._scanner.push(text);
    this._trackPeak(Buffer.byteLength(this._protoBuf, 'utf8') + Buffer.byteLength(this._activeParamBuf, 'utf8'));
    return this._pendingEvents;
  }

  finish({aborted = false} = {}) {
    this._pendingEvents = [];
    if (this._failed) return this._pendingEvents;

    this._scanner.flush();
    if (this._failed) return this._pendingEvents;

    // Drain any remaining protocol buffer
    if (this._protoBuf.length > 0) {
      this._drainProtocol(true);
      if (this._failed) return this._pendingEvents;
    }

    const engaged = this._activeToolIndex !== null;
    const unfinishedProtocol = this.state !== 'OUTSIDE' && this.state !== 'AFTER_ENVELOPE';

    if (aborted || unfinishedProtocol) {
      if (engaged && this.abortPolicy === 'wire_valid_close') {
        // Optional Tesseract-style Wire-Valid Close (for A/B comparison ONLY; NOT default for coding agents!).
        let closer = '';
        if (this.state === 'IN_PARAM_STRING') closer += '"';
        closer += this._activeToolArgsStarted ? '}' : '{}';
        this._pendingEvents.push({type: 'tool_args', index: this._activeToolIndex, arguments: closer});
        this._pendingEvents.push({type: 'tool_end', index: this._activeToolIndex, name: this._activeToolName, syntheticClose: true});
        this._activeToolIndex = null;
        return this._pendingEvents;
      }
      this._fail('INCOMPLETE_TOOL_CALL', aborted ? 'stream_aborted_mid_tool_call' : `unclosed_dsml_state:${this.state}`);
      return this._pendingEvents;
    }

    // Enforce request-level tool_choice="required" / named when 0 calls emitted.
    if (this._completedCalls === 0) {
      if (this.toolChoice?.mode === 'required') {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'tool_choice_required_but_no_tool_called');
      } else if (this.toolChoice?.mode === 'named') {
        this._fail('TOOL_PROTOCOL_MISMATCH', `tool_choice_named_missing:${this.toolChoice.name}`);
      }
    }

    return this._pendingEvents;
  }

  _feedProtocol(chunk) {
    if (this._failed) return;
    this._protoBuf += chunk;
    this._drainProtocol(false);
  }

  _emitParamPrefix(paramName, asString) {
    const prefix = this._activeToolArgsStarted ? ',' : '{';
    this._activeToolArgsStarted = true;
    const piece = `${prefix}${JSON.stringify(paramName)}:${asString ? '"' : ''}`;
    this._pendingEvents.push({
      type: 'tool_args',
      index: this._activeToolIndex,
      arguments: piece,
    });
  }

  _drainProtocol(isEof) {
    while (!this._failed && this._protoBuf.length > 0) {
      if (this.state === 'OUTSIDE' || this.state === 'AFTER_ENVELOPE') {
        const trimmedLead = this._protoBuf.length - this._protoBuf.trimStart().length;
        if (trimmedLead > 0) {
          this._protoBuf = this._protoBuf.slice(trimmedLead);
          continue;
        }
        if (!this._protoBuf.includes('>')) {
          if (this._protoBuf.length > this.maxTagBytes) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_open_tag');
          }
          return;
        }
        const m = this._protoBuf.match(ENVELOPE_OPEN_RE);
        if (!m) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'stray_or_invalid_dsml_envelope_open');
          return;
        }
        if (this.toolChoice?.mode === 'none') {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'tool_choice_none_violated');
          return;
        }
        this._envelopeTag = m[1].toLowerCase();
        this._protoBuf = this._protoBuf.slice(m[0].length);
        this.state = 'IN_ENVELOPE';
        continue;
      }

      if (this.state === 'IN_ENVELOPE') {
        const leadWs = this._protoBuf.length - this._protoBuf.trimStart().length;
        if (leadWs > 0) {
          this._protoBuf = this._protoBuf.slice(leadWs);
          continue;
        }
        if (!this._protoBuf.includes('>')) {
          if (this._protoBuf.length > this.maxTagBytes) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_invoke_tag');
          }
          return;
        }
        const mClose = this._protoBuf.match(ENVELOPE_CLOSE_RE);
        if (mClose) {
          if (mClose[1].toLowerCase() !== this._envelopeTag) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'mismatched_dsml_envelope_close');
            return;
          }
          this._protoBuf = this._protoBuf.slice(mClose[0].length);
          this._envelopeTag = null;
          this.state = 'AFTER_ENVELOPE';
          continue;
        }
        const mInv = this._protoBuf.match(INVOKE_OPEN_RE);
        if (!mInv) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'unexpected_content_inside_dsml_envelope');
          return;
        }
        const attrRes = parseTagAttrsStrict(mInv[1]);
        if (!attrRes.ok || !attrRes.attrs.name || Object.keys(attrRes.attrs).some(k => k !== 'name')) {
          this._fail('TOOL_PROTOCOL_MISMATCH', attrRes.ok ? 'invalid_dsml_invoke_attrs' : attrRes.reason);
          return;
        }
        const toolName = attrRes.attrs.name;
        if (this.toolMap && !this.toolMap.has(toolName)) {
          this._fail('TOOL_SCHEMA_INVALID', `undeclared_tool:${toolName}`);
          return;
        }
        if (this.toolChoice?.mode === 'named' && toolName !== this.toolChoice.name) {
          this._fail('TOOL_SCHEMA_INVALID', `tool_choice_mismatch:${toolName}!=${this.toolChoice.name}`);
          return;
        }
        if (this.parallelToolCalls === false && this._nextToolIndex >= 1) {
          this._fail('TOOL_SCHEMA_INVALID', 'parallel_tool_calls_disabled');
          return;
        }

        // ENGAGE AT NAME-LOCK: emit id/type/name with empty arguments immediately!
        const index = this._nextToolIndex++;
        this._activeToolIndex = index;
        this._activeToolName = toolName;
        this._activeToolArgsStarted = false;
        this._activeToolSeenParams = new Set();
        this._protoBuf = this._protoBuf.slice(mInv[0].length);
        this.state = 'IN_INVOKE';
        this._pendingEvents.push({
          type: 'tool_start',
          index,
          id: this._mintId(index),
          name: toolName,
        });
        continue;
      }

      if (this.state === 'IN_INVOKE') {
        const leadWs = this._protoBuf.length - this._protoBuf.trimStart().length;
        if (leadWs > 0) {
          this._protoBuf = this._protoBuf.slice(leadWs);
          continue;
        }
        if (!this._protoBuf.includes('>')) {
          if (this._protoBuf.length > this.maxTagBytes) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_param_tag');
          }
          return;
        }
        const mEnd = this._protoBuf.match(INVOKE_CLOSE_RE);
        if (mEnd) {
          // Validate required params before closing JSON object (if missing, fail-closed WITHOUT emitting `}`!)
          const schema = this.toolMap?.get(this._activeToolName)?.parameters;
          if (schema && typeof schema === 'object' && Array.isArray(schema.required)) {
            for (const reqKey of schema.required) {
              if (!this._activeToolSeenParams.has(reqKey)) {
                this._fail('TOOL_SCHEMA_INVALID', `missing_required_param:${this._activeToolName}.${reqKey}`);
                return;
              }
            }
          }
          // NO PARSEABLE STRICT PREFIX: emit `}` (or `{}`) ONCE right here at invoke close!
          const closing = this._activeToolArgsStarted ? '}' : '{}';
          this._pendingEvents.push({
            type: 'tool_args',
            index: this._activeToolIndex,
            arguments: closing,
          });
          this._pendingEvents.push({
            type: 'tool_end',
            index: this._activeToolIndex,
            name: this._activeToolName,
          });
          this._completedCalls += 1;
          this._activeToolIndex = null;
          this._activeToolName = null;
          this._activeToolArgsStarted = false;
          this._activeToolSeenParams.clear();
          this._protoBuf = this._protoBuf.slice(mEnd[0].length);
          this.state = 'IN_ENVELOPE';
          continue;
        }
        const mParam = this._protoBuf.match(PARAM_OPEN_RE);
        if (!mParam) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'unexpected_content_inside_dsml_invoke');
          return;
        }
        const attrRes = parseTagAttrsStrict(mParam[1]);
        if (!attrRes.ok) {
          this._fail('TOOL_PROTOCOL_MISMATCH', attrRes.reason);
          return;
        }
        const attrs = attrRes.attrs;
        for (const ak of Object.keys(attrs)) {
          if (ak !== 'name' && ak !== 'string') {
            this._fail('TOOL_PROTOCOL_MISMATCH', `unknown_param_attr:${ak}`);
            return;
          }
        }
        const paramName = attrs.name;
        if (!paramName) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'missing_param_name');
          return;
        }
        if (this._activeToolSeenParams.has(paramName)) {
          this._fail('TOOL_PROTOCOL_MISMATCH', `duplicate_param:${paramName}`);
          return;
        }
        const strFlag = attrs.string === undefined ? 'true' : attrs.string;
        if (strFlag !== 'true' && strFlag !== 'false') {
          this._fail('TOOL_PROTOCOL_MISMATCH', `invalid_string_attr:${strFlag}`);
          return;
        }
        this._activeToolSeenParams.add(paramName);
        this._activeParamName = paramName;
        this._activeParamBuf = '';
        this._protoBuf = this._protoBuf.slice(mParam[0].length);

        if (strFlag === 'true') {
          // Stream string value incrementally: emit `{"k":"` or `,"k":"` now!
          this._emitParamPrefix(paramName, true);
          this.state = 'IN_PARAM_STRING';
        } else {
          // Buffer non-string scalar/JSON value until parameter close so schema coercion matches non-streaming!
          this.state = 'IN_PARAM_NONSTRING';
        }
        continue;
      }

      if (this.state === 'IN_PARAM_STRING') {
        const hit = findEarliestMarker(this._protoBuf, PARAM_CLOSERS);
        if (hit) {
          const piece = this._protoBuf.slice(0, hit.index);
          const escaped = piece ? jsonEscapeStringContent(piece) : '';
          this._pendingEvents.push({
            type: 'tool_args',
            index: this._activeToolIndex,
            arguments: `${escaped}"`,
          });
          this._protoBuf = this._protoBuf.slice(hit.index + hit.marker.length);
          this._activeParamName = null;
          this.state = 'IN_INVOKE';
          continue;
        }
        if (isEof) return;
        // Hold back ONLY the longest suffix that could grow into a `</｜DSML｜ ?parameter>` closer (~<=20 chars).
        const hold = partialTagOverlap(this._protoBuf, PARAM_CLOSERS);
        const safeLen = this._protoBuf.length - hold;
        if (safeLen > 0) {
          const piece = this._protoBuf.slice(0, safeLen);
          this._protoBuf = this._protoBuf.slice(safeLen);
          this._pendingEvents.push({
            type: 'tool_args',
            index: this._activeToolIndex,
            arguments: jsonEscapeStringContent(piece),
          });
        }
        return;
      }

      if (this.state === 'IN_PARAM_NONSTRING') {
        const hit = findEarliestMarker(this._protoBuf, PARAM_CLOSERS);
        if (hit) {
          this._activeParamBuf += this._protoBuf.slice(0, hit.index);
          this._protoBuf = this._protoBuf.slice(hit.index + hit.marker.length);
          const toolSchema = this.toolMap?.get(this._activeToolName)?.parameters;
          const propSchema = toolSchema && typeof toolSchema === 'object' ? toolSchema.properties?.[this._activeParamName] : null;
          const coerced = coerceScalarBySchema(this._activeParamBuf, propSchema);
          if (!coerced.ok) {
            this._fail('TOOL_SCHEMA_INVALID', `${this._activeToolName}.${this._activeParamName}:${coerced.reason}`);
            return;
          }
          this._emitParamPrefix(this._activeParamName, false);
          this._pendingEvents.push({
            type: 'tool_args',
            index: this._activeToolIndex,
            arguments: JSON.stringify(coerced.value),
          });
          this._activeParamName = null;
          this._activeParamBuf = '';
          this.state = 'IN_INVOKE';
          continue;
        }
        // Check bounded buffer for non-string param
        if (Buffer.byteLength(this._activeParamBuf, 'utf8') + Buffer.byteLength(this._protoBuf, 'utf8') > this.maxNonStringParamBytes) {
          this._fail('BUFFER_LIMIT_EXCEEDED', 'non_string_param_buffer_exceeded');
          return;
        }
        if (isEof) return;
        const hold = partialTagOverlap(this._protoBuf, PARAM_CLOSERS);
        const safeLen = this._protoBuf.length - hold;
        if (safeLen > 0) {
          this._activeParamBuf += this._protoBuf.slice(0, safeLen);
          this._protoBuf = this._protoBuf.slice(safeLen);
        }
        return;
      }
    }
  }
}

export {FULLWIDTH_BAR, STRUCTURAL_INVOKE_CLOSERS};
