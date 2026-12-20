// Unified Incremental DSML Argument Transcoder (P2.4 — Rust WASM default + JS parity engine).
//
// Default engine: Rust (`rust_transcoder/` compiled to `codecs/dsml_transcoder.wasm`,
// zero external deps, zero glibc/ABI dependency, works identically on OpenCode Bun and Node.js).
// Parity engine (`engine: 'js'`): exact-semantics pure-JS mirror for differential testing.
//
// Safety guarantees:
// - Deferred JSON Close (default ON): emits tool_start at Name-Lock and streams string="true"
//   arguments incrementally with O(1) holdback (<=20 bytes), while withholding the final `}` / `{}`
//   for ALL invokes until clean stream EOF (`cleanStop === true`) AND all host constraints pass.
//   If ANY later invoke aborts, truncates (`length`), or fails, ZERO closing `}` are emitted.
// - Never synthesizes `"}` on mid-stream abort (fail-closed only).
// - Safely accepts omitted outer `</｜DSML｜ calls>` ONLY at clean `finish_reason="stop"` when
//   >=1 inner `</｜DSML｜ invoke>` & all `</｜DSML｜ parameter>` tags were cleanly closed
//   (matching DeepSeek official `deepseek-recipe` & `vLLM v0.23.0`).
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {OutsideProtocolScanner} from './scanner.mjs';
import {coerceNonStringParam, validateToolCallLight} from '../validation.mjs';

export const DEFAULT_MAX_NON_STRING_BYTES = 4 * 1024 * 1024;
export const DEFAULT_MAX_TAG_BYTES = 8192;

const EV_TEXT = 1;
const EV_TOOL_START = 2;
const EV_TOOL_ARGS = 3;
const EV_INVOKE_READY = 4;
const EV_NON_STRING_PARAM = 5;
const EV_DEFERRED_CLOSE = 6;
const EV_ERROR = 7;

const wasmTextEncoder = new TextEncoder();
const wasmTextDecoder = new TextDecoder('utf-8');

let cachedWasmExports = null;
let cachedWasmLoadError = null;

function getWasmExports() {
  if (cachedWasmExports) return cachedWasmExports;
  if (cachedWasmLoadError) throw cachedWasmLoadError;
  try {
    const wasmBytes = readFileSync(new URL('./dsml_transcoder.wasm', import.meta.url));
    const mod = new WebAssembly.Module(wasmBytes);
    const inst = new WebAssembly.Instance(mod, {});
    cachedWasmExports = inst.exports;
    return cachedWasmExports;
  } catch (err) {
    cachedWasmLoadError = err;
    throw err;
  }
}

export function isWasmLoaded() {
  return cachedWasmExports !== null;
}

export function getActiveWasmHandles() {
  if (!cachedWasmExports) return 0;
  return cachedWasmExports.tx_active_handles();
}

function decodeBinaryFrames(memBuffer, ptr, byteLen) {
  if (byteLen === 0) return [];
  const view = new DataView(memBuffer, ptr, byteLen);
  const bytes = new Uint8Array(memBuffer, ptr, byteLen);
  const events = [];
  let off = 0;
  while (off + 13 <= byteLen) {
    const tag = view.getUint8(off);
    const index = view.getUint32(off + 1, true);
    const aLen = view.getUint32(off + 5, true);
    const bLen = view.getUint32(off + 9, true);
    off += 13;
    const a = aLen > 0 ? wasmTextDecoder.decode(bytes.subarray(off, off + aLen)) : '';
    off += aLen;
    const b = bLen > 0 ? wasmTextDecoder.decode(bytes.subarray(off, off + bLen)) : '';
    off += bLen;
    if (tag === EV_TEXT) events.push({type: 'text', text: a});
    else if (tag === EV_TOOL_START) events.push({type: 'tool_start', index, name: a});
    else if (tag === EV_TOOL_ARGS) events.push({type: 'tool_args', index, arguments: a});
    else if (tag === EV_INVOKE_READY) events.push({type: 'invoke_ready', index, name: a, closing: b});
    else if (tag === EV_NON_STRING_PARAM) events.push({type: 'non_string_param', index, paramName: a, rawValue: b});
    else if (tag === EV_DEFERRED_CLOSE) events.push({type: 'deferred_close', index, name: a, closing: b});
    else if (tag === EV_ERROR) events.push({type: 'error', code: a, reason: b});
  }
  return events;
}

// ============================================================
// Pure-JS exact-parity backend (for differential tests / fallback)
// ============================================================
const JS_OPEN_TRIGGERS = Object.freeze([
  '<\uff5cDSML\uff5c',
  '<|DSML|',
  '</\uff5cDSML\uff5c',
  '</|DSML|',
]);
const JS_PARAM_CLOSERS = Object.freeze([
  '</\uff5cDSML\uff5c parameter>',
  '</\uff5cDSML\uff5cparameter>',
  '</|DSML| parameter>',
  '</|DSML|parameter>',
]);

function jsEscapeJsonString(s) {
  return JSON.stringify(s).slice(1, -1);
}

function jsPartialOverlap(buf, markers) {
  let maxHold = 0;
  for (const m of markers) {
    const cap = Math.min(buf.length, m.length - 1);
    for (let k = cap; k > maxHold; k--) {
      if (buf.endsWith(m.slice(0, k))) {
        maxHold = k;
        break;
      }
    }
  }
  return maxHold;
}

function jsFindEarliest(buf, markers) {
  let bestIdx = -1;
  let bestMarker = null;
  for (const m of markers) {
    const idx = buf.indexOf(m);
    if (idx >= 0 && (bestIdx < 0 || idx < bestIdx)) {
      bestIdx = idx;
      bestMarker = m;
    }
  }
  return bestIdx >= 0 ? {index: bestIdx, marker: bestMarker} : null;
}

function jsStripDsmlPrefix(tagInner) {
  let closing = false;
  let rest = '';
  if (tagInner.startsWith('</')) {
    closing = true;
    rest = tagInner.slice(2);
  } else if (tagInner.startsWith('<')) {
    rest = tagInner.slice(1);
  } else {
    return null;
  }
  if (rest.startsWith('\uff5cDSML\uff5c')) rest = rest.slice(6);
  else if (rest.startsWith('|DSML|')) rest = rest.slice(6);
  else return null;
  return {closing, rest: rest.trimStart()};
}

function jsParseAttrsStrict(raw) {
  const attrs = [];
  const seen = new Set();
  const trimmed = raw.trim();
  if (!trimmed) return {ok: true, attrs};
  const re = /([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let lastIndex = 0;
  let m;
  while ((m = re.exec(trimmed)) !== null) {
    if (trimmed.slice(lastIndex, m.index).trim().length > 0) {
      return {ok: false, reason: 'malformed_dsml_attr_syntax'};
    }
    const k = m[1];
    if (seen.has(k)) return {ok: false, reason: `duplicate_dsml_attr:${k}`};
    seen.add(k);
    attrs.push([k, m[2] !== undefined ? m[2] : m[3]]);
    lastIndex = re.lastIndex;
  }
  if (trimmed.slice(lastIndex).trim().length > 0) {
    return {ok: false, reason: 'malformed_dsml_attr_tail'};
  }
  return {ok: true, attrs};
}

class JsLowLevelTranscoder {
  constructor({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose}) {
    this.maxNonStringBytes = Math.max(1024, maxNonStringBytes);
    this.maxTagBytes = Math.max(256, maxTagBytes);
    this.allowOmittedOuterClose = Boolean(allowOmittedOuterClose);
    this.deferredClose = Boolean(deferredClose);

    this.state = 'Outside';
    this.protoBuf = '';
    this.envelopeTag = null;
    this.envelopeCallCount = 0;
    this.nextToolIndex = 0;
    this.activeToolIndex = null;
    this.activeToolName = null;
    this.activeArgsStarted = false;
    this.seenParams = new Set();
    this.activeParamName = null;
    this.activeParamBuf = '';
    this.pendingCloses = [];
    this.totalCallsCompleted = 0;
    this.peakBufferedBytes = 0;

    this._events = [];
    this._scanner = this._makeScanner();
  }

  _makeScanner() {
    return new OutsideProtocolScanner({
      triggers: JS_OPEN_TRIGGERS,
      onPlainText: txt => {
        if (txt && this.state !== 'Failed') this._events.push({type: 'text', text: txt});
      },
      onProtocolChunk: chunk => {
        if (this.state === 'Failed') return;
        if (this.state === 'Outside') {
          this.state = 'InEnvelope';
          this.envelopeTag = null;
          this.envelopeCallCount = 0;
        }
        this.protoBuf += chunk;
        this._drainProtocol(false);
      },
    });
  }

  _trackPeak() {
    const cur = Buffer.byteLength(this.protoBuf, 'utf8') + Buffer.byteLength(this.activeParamBuf, 'utf8');
    if (cur > this.peakBufferedBytes) this.peakBufferedBytes = cur;
  }

  _fail(code, reason) {
    if (this.state === 'Failed') return;
    this.state = 'Failed';
    this.protoBuf = '';
    this.activeParamBuf = '';
    this.pendingCloses.length = 0;
    this._events.push({type: 'error', code, reason});
  }

  _emitParamPrefix(key, asString) {
    const prefix = this.activeArgsStarted ? ',' : '{';
    this.activeArgsStarted = true;
    const piece = `${prefix}"${jsEscapeJsonString(key)}":${asString ? '"' : ''}`;
    this._events.push({type: 'tool_args', index: this.activeToolIndex, arguments: piece});
  }

  feedText(text) {
    this._events = [];
    if (this.state === 'Failed' || !text) return this._events;
    if (this.state === 'Outside') {
      this._scanner.push(text);
    } else {
      this.protoBuf += text;
      this._drainProtocol(false);
    }
    this._trackPeak();
    return this._events;
  }

  finish(cleanStop) {
    this._events = [];
    if (this.state === 'Failed') return this._events;
    if (this.state === 'Outside') this._scanner.flush();
    if (this.state !== 'Outside' && this.state !== 'Failed') this._drainProtocol(true);
    if (this.state === 'Failed') return this._events;

    if (!cleanStop) {
      if (this.state !== 'Outside' || this.pendingCloses.length > 0 || this.totalCallsCompleted > 0) {
        this._fail('INCOMPLETE_TOOL_CALL', `aborted_or_non_stop_finish:${this.state}`);
      }
      return this._events;
    }

    if (this.state === 'Outside') {
      for (const item of this.pendingCloses) {
        this._events.push({type: 'deferred_close', index: item.index, name: item.name, closing: item.closing});
      }
      this.pendingCloses.length = 0;
    } else if (this.state === 'InEnvelope') {
      const onlyWs = this.protoBuf.trim().length === 0;
      if (this.allowOmittedOuterClose && onlyWs && this.envelopeCallCount > 0) {
        this.envelopeTag = null;
        this.protoBuf = '';
        this.state = 'Outside';
        for (const item of this.pendingCloses) {
          this._events.push({type: 'deferred_close', index: item.index, name: item.name, closing: item.closing});
        }
        this.pendingCloses.length = 0;
      } else if (!onlyWs) {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'malformed_dsml_envelope_tail');
      } else {
        this._fail('INCOMPLETE_TOOL_CALL', `unclosed_dsml_${this.envelopeTag || 'calls'}`);
      }
    } else if (this.state === 'InInvoke') {
      this._fail('INCOMPLETE_TOOL_CALL', `unclosed_dsml_invoke:${this.activeToolName || 'unknown'}`);
    } else if (this.state === 'InParamString' || this.state === 'InParamNonString') {
      this._fail('INCOMPLETE_TOOL_CALL', `unclosed_dsml_parameter:${this.activeParamName || 'unknown'}`);
    }
    return this._events;
  }

  _drainProtocol(isEof) {
    while (this.state !== 'Failed' && this.state !== 'Outside') {
      if (this.state === 'InEnvelope') {
        const ws = this.protoBuf.length - this.protoBuf.trimStart().length;
        if (ws > 0) this.protoBuf = this.protoBuf.slice(ws);
        if (!this.protoBuf) return;
        const gt = this.protoBuf.indexOf('>');
        if (gt < 0) {
          if (Buffer.byteLength(this.protoBuf, 'utf8') > this.maxTagBytes) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_tag');
          }
          return;
        }
        if (gt + 1 > this.maxTagBytes) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_tag');
          return;
        }
        const tag = this.protoBuf.slice(0, gt + 1);
        const parsed = jsStripDsmlPrefix(tag.slice(0, -1));
        if (this.envelopeTag === null) {
          const tn = parsed && !parsed.closing ? parsed.rest.trim().toLowerCase() : '';
          if (tn === 'function_calls' || tn === 'tool_calls' || tn === 'calls') {
            this.envelopeTag = tn;
            this.envelopeCallCount = 0;
            this.protoBuf = this.protoBuf.slice(gt + 1);
            continue;
          }
          this._fail('TOOL_PROTOCOL_MISMATCH', 'stray_or_unwrapped_dsml_marker');
          return;
        }
        if (parsed && parsed.closing) {
          const tn = parsed.rest.trim().toLowerCase();
          if (tn === 'function_calls' || tn === 'tool_calls' || tn === 'calls') {
            if (this.envelopeCallCount === 0) {
              this._fail('TOOL_PROTOCOL_MISMATCH', 'empty_dsml_envelope');
              return;
            }
            const tail = this.protoBuf.slice(gt + 1);
            this.protoBuf = '';
            this.envelopeTag = null;
            this.state = 'Outside';
            this._scanner = this._makeScanner();
            if (tail) {
              this._scanner.push(tail);
              if (isEof && this.state === 'Outside') this._scanner.flush();
            }
            return;
          }
          this._fail('TOOL_PROTOCOL_MISMATCH', 'unexpected_closing_tag_in_envelope');
          return;
        }
        if (parsed && !parsed.closing && parsed.rest.startsWith('invoke')) {
          const after = parsed.rest.slice(6);
          if (after.length > 0 && !/^\s/.test(after)) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'malformed_dsml_invoke_tag');
            return;
          }
          const attrRes = jsParseAttrsStrict(after);
          if (!attrRes.ok) {
            this._fail('TOOL_PROTOCOL_MISMATCH', attrRes.reason);
            return;
          }
          let toolName = null;
          for (const [k, v] of attrRes.attrs) {
            if (k !== 'name') {
              this._fail('TOOL_PROTOCOL_MISMATCH', `unknown_dsml_invoke_attr:${k}`);
              return;
            }
            toolName = v;
          }
          if (!toolName) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'missing_dsml_invoke_name');
            return;
          }
          const idx = this.nextToolIndex++;
          this.activeToolIndex = idx;
          this.activeToolName = toolName;
          this.activeArgsStarted = false;
          this.seenParams.clear();
          this.protoBuf = this.protoBuf.slice(gt + 1);
          this.state = 'InInvoke';
          this._events.push({type: 'tool_start', index: idx, name: toolName});
          continue;
        }
        this._fail('TOOL_PROTOCOL_MISMATCH', 'unexpected_content_inside_dsml_envelope');
        return;
      }

      if (this.state === 'InInvoke') {
        const ws = this.protoBuf.length - this.protoBuf.trimStart().length;
        if (ws > 0) this.protoBuf = this.protoBuf.slice(ws);
        if (!this.protoBuf) return;
        const gt = this.protoBuf.indexOf('>');
        if (gt < 0) {
          if (Buffer.byteLength(this.protoBuf, 'utf8') > this.maxTagBytes) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_tag');
          }
          return;
        }
        if (gt + 1 > this.maxTagBytes) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'oversized_dsml_tag');
          return;
        }
        const tag = this.protoBuf.slice(0, gt + 1);
        const parsed = jsStripDsmlPrefix(tag.slice(0, -1));
        if (parsed && parsed.closing && parsed.rest.trim() === 'invoke') {
          const idx = this.activeToolIndex;
          const name = this.activeToolName;
          const closing = this.activeArgsStarted ? '}' : '{}';
          this.activeToolIndex = null;
          this.activeToolName = null;
          this.activeArgsStarted = false;
          this.seenParams.clear();
          this.envelopeCallCount++;
          this.totalCallsCompleted++;
          this.protoBuf = this.protoBuf.slice(gt + 1);
          this.state = 'InEnvelope';
          this._events.push({type: 'invoke_ready', index: idx, name, closing});
          if (this.deferredClose) {
            this.pendingCloses.push({index: idx, name, closing});
          } else {
            this._events.push({type: 'deferred_close', index: idx, name, closing});
          }
          continue;
        }
        if (parsed && !parsed.closing && parsed.rest.startsWith('parameter')) {
          const after = parsed.rest.slice(9);
          if (after.length > 0 && !/^\s/.test(after)) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'malformed_dsml_parameter_tag');
            return;
          }
          const attrRes = jsParseAttrsStrict(after);
          if (!attrRes.ok) {
            this._fail('TOOL_PROTOCOL_MISMATCH', attrRes.reason);
            return;
          }
          let pname = null;
          let sflag = 'true';
          for (const [k, v] of attrRes.attrs) {
            if (k === 'name') pname = v;
            else if (k === 'string') sflag = v;
            else {
              this._fail('TOOL_PROTOCOL_MISMATCH', `unknown_dsml_parameter_attr:${k}`);
              return;
            }
          }
          if (!pname) {
            this._fail('TOOL_PROTOCOL_MISMATCH', 'missing_dsml_parameter_name');
            return;
          }
          if (sflag !== 'true' && sflag !== 'false') {
            this._fail('TOOL_PROTOCOL_MISMATCH', `invalid_dsml_string_attr:${sflag}`);
            return;
          }
          if (this.seenParams.has(pname)) {
            this._fail('TOOL_SCHEMA_INVALID', `duplicate_parameter:${pname}`);
            return;
          }
          this.seenParams.add(pname);
          this.protoBuf = this.protoBuf.slice(gt + 1);
          this.activeParamName = pname;
          this.activeParamBuf = '';
          if (sflag === 'true') {
            this._emitParamPrefix(pname, true);
            this.state = 'InParamString';
          } else {
            this.state = 'InParamNonString';
          }
          continue;
        }
        this._fail('TOOL_PROTOCOL_MISMATCH', 'unexpected_text_or_tag_inside_dsml_invoke');
        return;
      }

      if (this.state === 'InParamString') {
        const hit = jsFindEarliest(this.protoBuf, JS_PARAM_CLOSERS);
        if (hit) {
          const piece = this.protoBuf.slice(0, hit.index);
          const escaped = piece ? jsEscapeJsonString(piece) : '';
          this.protoBuf = this.protoBuf.slice(hit.index + hit.marker.length);
          this._events.push({type: 'tool_args', index: this.activeToolIndex, arguments: `${escaped}"`});
          this.activeParamName = null;
          this.state = 'InInvoke';
          continue;
        }
        if (isEof) return;
        const hold = jsPartialOverlap(this.protoBuf, JS_PARAM_CLOSERS);
        const safe = this.protoBuf.length - hold;
        if (safe > 0) {
          const piece = this.protoBuf.slice(0, safe);
          this.protoBuf = this.protoBuf.slice(safe);
          this._events.push({type: 'tool_args', index: this.activeToolIndex, arguments: jsEscapeJsonString(piece)});
        }
        return;
      }

      if (this.state === 'InParamNonString') {
        const hit = jsFindEarliest(this.protoBuf, JS_PARAM_CLOSERS);
        if (hit) {
          const totalBytes = Buffer.byteLength(this.activeParamBuf, 'utf8') + Buffer.byteLength(this.protoBuf.slice(0, hit.index), 'utf8');
          if (totalBytes > this.maxNonStringBytes) {
            this._fail('BUFFER_LIMIT_EXCEEDED', 'non_string_param_buffer_exceeded');
            return;
          }
          this.activeParamBuf += this.protoBuf.slice(0, hit.index);
          this.protoBuf = this.protoBuf.slice(hit.index + hit.marker.length);
          const rawVal = this.activeParamBuf;
          const pname = this.activeParamName;
          this.activeParamBuf = '';
          this.activeParamName = null;
          this._emitParamPrefix(pname, false);
          this._events.push({type: 'non_string_param', index: this.activeToolIndex, paramName: pname, rawValue: rawVal});
          this.state = 'InInvoke';
          continue;
        }
        if (Buffer.byteLength(this.activeParamBuf, 'utf8') + Buffer.byteLength(this.protoBuf, 'utf8') > this.maxNonStringBytes) {
          this._fail('BUFFER_LIMIT_EXCEEDED', 'non_string_param_buffer_exceeded');
          return;
        }
        if (isEof) return;
        const hold = jsPartialOverlap(this.protoBuf, JS_PARAM_CLOSERS);
        const safe = this.protoBuf.length - hold;
        if (safe > 0) {
          this.activeParamBuf += this.protoBuf.slice(0, safe);
          this.protoBuf = this.protoBuf.slice(safe);
        }
        return;
      }
    }
  }

  dispose() {}
}

class RustWasmLowLevelTranscoder {
  constructor({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose}) {
    this._wasm = getWasmExports();
    const flags = (allowOmittedOuterClose ? 1 : 0) | (deferredClose ? 2 : 0);
    this._handle = this._wasm.tx_new(
      Math.max(1024, maxNonStringBytes >>> 0),
      Math.max(256, maxTagBytes >>> 0),
      flags,
    );
    this._disposed = false;
  }

  get peakBufferedBytes() {
    if (this._disposed) return this._lastPeak ?? 0;
    return this._wasm.tx_peak_buf(this._handle);
  }

  feedText(text) {
    if (this._disposed || !text) return [];
    const encoded = wasmTextEncoder.encode(text);
    const inPtr = this._wasm.tx_alloc_in(encoded.length);
    new Uint8Array(this._wasm.memory.buffer, inPtr, encoded.length).set(encoded);
    const outLen = this._wasm.tx_feed(this._handle, encoded.length);
    if (outLen === 0) return [];
    const outPtr = this._wasm.tx_out_ptr();
    return decodeBinaryFrames(this._wasm.memory.buffer, outPtr, outLen);
  }

  finish(cleanStop) {
    if (this._disposed) return [];
    const outLen = this._wasm.tx_finish(this._handle, cleanStop ? 1 : 0);
    if (outLen === 0) return [];
    const outPtr = this._wasm.tx_out_ptr();
    return decodeBinaryFrames(this._wasm.memory.buffer, outPtr, outLen);
  }

  dispose() {
    if (this._disposed) return;
    this._lastPeak = this._wasm.tx_peak_buf(this._handle);
    this._wasm.tx_free(this._handle);
    this._disposed = true;
  }
}

/**
 * High-level per-request Incremental DSML Argument Transcoder with host schema/constraint enforcement.
 *
 * Emitted high-level events:
 *   { type: 'text', text }
 *   { type: 'tool_start', index, id, name }
 *   { type: 'tool_args', index, arguments }
 *   { type: 'tool_closed', index, id, name, argumentsJson }
 *   { type: 'error', code, reason }
 */
export function createDsmlTranscoder({
  engine = 'rust', // 'rust' | 'js'
  toolMap = null,
  toolChoice = null,
  parallelToolCalls = true,
  maxNonStringBytes = DEFAULT_MAX_NON_STRING_BYTES,
  maxTagBytes = DEFAULT_MAX_TAG_BYTES,
  allowOmittedOuterClose = true,
  deferredClose = true,
  mintId = null,
} = {}) {
  const effectiveEngine = engine === 'js' ? 'js' : 'rust_wasm';
  const low = effectiveEngine === 'rust_wasm'
    ? new RustWasmLowLevelTranscoder({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose})
    : new JsLowLevelTranscoder({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose});

  const makeId = mintId || (() => `call_${randomUUID().replace(/-/g, '').slice(0, 24)}`);
  const callsByIndex = new Map(); // index -> { id, name, argsChunks, seenParams, closed }
  let failed = false;
  let failure = null;
  let enteredProtocol = false;
  let totalEmittedArgBytes = 0;

  function recordError(out, code, reason) {
    if (failed) return;
    failed = true;
    failure = {code, reason};
    out.push({type: 'error', code, reason});
  }

  function processLowEvents(rawEvents, out) {
    for (const ev of rawEvents) {
      if (failed) break;
      if (ev.type === 'text') {
        out.push(ev);
      } else if (ev.type === 'error') {
        enteredProtocol = true;
        recordError(out, ev.code, ev.reason);
      } else if (ev.type === 'tool_start') {
        enteredProtocol = true;
        if (toolChoice?.mode === 'none') {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', 'tool_choice_none_violation');
          break;
        }
        if (parallelToolCalls === false && callsByIndex.size >= 1) {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', `parallel_tool_calls_forbidden:got_${callsByIndex.size + 1}`);
          break;
        }
        if (toolMap && !toolMap.has(ev.name)) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `undeclared_tool:${ev.name}`);
          break;
        }
        if (toolChoice?.mode === 'named' && toolChoice.name && ev.name !== toolChoice.name) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `tool_choice_name_mismatch:expected_${toolChoice.name}:got_${ev.name}`);
          break;
        }
        const id = makeId(ev.index);
        callsByIndex.set(ev.index, {
          index: ev.index,
          id,
          name: ev.name,
          argsChunks: [],
          closed: false,
        });
        out.push({type: 'tool_start', index: ev.index, id, name: ev.name});
      } else if (ev.type === 'tool_args') {
        const rec = callsByIndex.get(ev.index);
        if (!rec) continue;
        rec.argsChunks.push(ev.arguments);
        totalEmittedArgBytes += Buffer.byteLength(ev.arguments, 'utf8');
        out.push({type: 'tool_args', index: ev.index, arguments: ev.arguments});
      } else if (ev.type === 'non_string_param') {
        const rec = callsByIndex.get(ev.index);
        if (!rec) continue;
        const toolSchema = toolMap?.get(rec.name)?.parameters;
        const propSchema = toolSchema && typeof toolSchema === 'object' ? toolSchema.properties?.[ev.paramName] : null;
        const coerced = coerceNonStringParam(ev.rawValue, propSchema);
        if (!coerced.ok) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `invalid_json_parameter:${ev.paramName}:${coerced.reason}`);
          break;
        }
        const serialized = JSON.stringify(coerced.value);
        rec.argsChunks.push(serialized);
        totalEmittedArgBytes += Buffer.byteLength(serialized, 'utf8');
        out.push({type: 'tool_args', index: ev.index, arguments: serialized});
      } else if (ev.type === 'invoke_ready') {
        const rec = callsByIndex.get(ev.index);
        if (!rec) continue;
        // Validate lightweight structural contract (required params, boolean schema false, top-level types)
        // BEFORE deferred close is ever released!
        const candidateJson = rec.argsChunks.join('') + ev.closing;
        let parsedArgs;
        try {
          parsedArgs = JSON.parse(candidateJson);
        } catch {
          recordError(out, 'TOOL_SCHEMA_INVALID', `invalid_assembled_json:${rec.name}`);
          break;
        }
        const check = validateToolCallLight(rec.name, parsedArgs, toolMap);
        if (!check.ok) {
          recordError(out, 'TOOL_SCHEMA_INVALID', check.reason);
          break;
        }
      } else if (ev.type === 'deferred_close') {
        const rec = callsByIndex.get(ev.index);
        if (!rec || rec.closed) continue;
        rec.argsChunks.push(ev.closing);
        totalEmittedArgBytes += Buffer.byteLength(ev.closing, 'utf8');
        rec.closed = true;
        out.push({type: 'tool_args', index: ev.index, arguments: ev.closing});
        out.push({
          type: 'tool_closed',
          index: ev.index,
          id: rec.id,
          name: rec.name,
          argumentsJson: rec.argsChunks.join(''),
        });
      }
    }
  }

  return {
    engine: effectiveEngine,
    get failed() {
      return failed;
    },
    get failure() {
      return failure;
    },
    get enteredProtocol() {
      return enteredProtocol;
    },
    get peakBufferedBytes() {
      return low.peakBufferedBytes;
    },
    get emittedArgJsonBytes() {
      return totalEmittedArgBytes;
    },
    get callCount() {
      return callsByIndex.size;
    },
    feed(text) {
      if (failed || !text) return [];
      const out = [];
      processLowEvents(low.feedText(text), out);
      return out;
    },
    finish({cleanStop = true} = {}) {
      if (failed) return [];
      const out = [];
      const rawEnd = low.finish(Boolean(cleanStop));
      // Enforce request-level tool_choice="required" / "named" BEFORE releasing deferred closes if 0 calls!
      if (cleanStop && callsByIndex.size === 0 && !rawEnd.some(e => e.type === 'error')) {
        if (toolChoice?.mode === 'required') {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', 'tool_choice_required_missing');
          return out;
        }
        if (toolChoice?.mode === 'named' && toolChoice.name) {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', `tool_choice_named_missing:${toolChoice.name}`);
          return out;
        }
      }
      processLowEvents(rawEnd, out);
      return out;
    },
    dispose() {
      low.dispose();
    },
  };
}
