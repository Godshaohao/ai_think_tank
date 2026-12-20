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
const JS_HOLD_OUTSIDE_MARKERS = Object.freeze([
  '<\uff5cDSML\uff5c',
  '<|DSML|',
  '</\uff5cDSML\uff5c',
  '</|DSML|',
  '```',
  '~~~',
]);
const JS_PARAM_CLOSERS = Object.freeze([
  '</\uff5cDSML\uff5c parameter>',
  '</\uff5cDSML\uff5cparameter>',
  '</|DSML| parameter>',
  '</|DSML|parameter>',
]);
const QUOTE_CLOSE_MAP = Object.freeze({
  '"': '"',
  "'": "'",
  '\u201c': '\u201d',
  '\u2018': '\u2019',
  '\u300c': '\u300d',
  '\u300e': '\u300f',
  '\u3010': '\u3011',
  '(': ')',
  '\uff08': '\uff09',
});

function jsMatchingCloseQuote(ch) {
  return ch && Object.hasOwn(QUOTE_CLOSE_MAP, ch) ? QUOTE_CLOSE_MAP[ch] : null;
}

function jsIsPlaceholderName(name) {
  const t = String(name || '').trim();
  return !t || t === '...' || t.includes('<') || t.includes('>') || t.includes('...');
}

function jsSplitTagWord(rest) {
  const m = rest.match(/^([A-Za-z_]*)(.*)$/s);
  return m ? [m[1], m[2]] : ['', rest];
}

function jsStartsWithAnyTrigger(s) {
  return JS_OPEN_TRIGGERS.some(t => s.startsWith(t));
}

function jsIsPrefixOfAnyTrigger(s) {
  return s.length > 0 && JS_OPEN_TRIGGERS.some(t => t.startsWith(s));
}

function jsIsEnvelopeTag(name) {
  return name === 'function_calls' || name === 'tool_calls' || name === 'calls';
}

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
  constructor({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose, allowBareInvoke = true}) {
    this.maxPlainLineBytes = 64 * 1024;
    this.maxNonStringBytes = Math.max(1024, maxNonStringBytes);
    this.maxTagBytes = Math.max(256, maxTagBytes);
    this.allowOmittedOuterClose = Boolean(allowOmittedOuterClose);
    this.deferredClose = Boolean(deferredClose);
    this.allowBareInvoke = Boolean(allowBareInvoke);

    this.outsideBuf = '';
    this.atLineStart = true;
    this.lineHasProse = false;
    this.inBlockquoteLine = false;
    this.prevOutsideChar = null;
    this.inFenceChar = null;
    this.inFenceLen = 0;
    this.inInlineTicks = 0;

    this.candidateBuf = '';
    this.candidatePrevChar = null;
    this.candidateLineHasProse = false;

    this.state = 'Outside';
    this.protoBuf = '';
    this.envelopeTag = null;
    this.envelopeCallCount = 0;
    this.inBareInvoke = false;
    this.usedBareInvoke = false;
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
  }

  _trackPeak() {
    const cur =
      Buffer.byteLength(this.protoBuf, 'utf8') +
      Buffer.byteLength(this.activeParamBuf, 'utf8') +
      Buffer.byteLength(this.candidateBuf, 'utf8');
    if (cur > this.peakBufferedBytes) this.peakBufferedBytes = cur;
  }

  _fail(code, reason) {
    if (this.state === 'Failed') return;
    this.state = 'Failed';
    this.protoBuf = '';
    this.candidateBuf = '';
    this.activeParamBuf = '';
    this.pendingCloses.length = 0;
    this._events.push({type: 'error', code, reason});
  }

  _emitPlain(s) {
    if (!s) return;
    const chars = Array.from(s);
    this.prevOutsideChar = chars[chars.length - 1];
    for (const ch of chars) {
      if (ch === '\n') this.lineHasProse = false;
      else if (ch !== ' ' && ch !== '\t' && ch !== '\r') this.lineHasProse = true;
    }
    this._events.push({type: 'text', text: s});
  }

  _returnCandidateAsPlain(plainLen, isEof) {
    const emitPart = this.candidateBuf.slice(0, plainLen);
    const rest = this.candidateBuf.slice(plainLen);
    this.candidateBuf = '';
    this.state = 'Outside';
    this.atLineStart = emitPart.endsWith('\n');
    this._emitPlain(emitPart);
    if (rest) {
      this.outsideBuf += rest;
      this._drainOutside(isEof);
    }
  }

  _drainOutside(isEof) {
    while (this.outsideBuf.length > 0 && this.state === 'Outside') {
      if (this.inBlockquoteLine) {
        const nl = this.outsideBuf.indexOf('\n');
        if (nl >= 0) {
          const line = this.outsideBuf.slice(0, nl + 1);
          this.outsideBuf = this.outsideBuf.slice(nl + 1);
          this.inBlockquoteLine = false;
          this.atLineStart = true;
          this._emitPlain(line);
          continue;
        }
        if (isEof || this.outsideBuf.length >= this.maxPlainLineBytes) {
          const safe = isEof ? this.outsideBuf.length : Math.max(0, this.outsideBuf.length - 16);
          if (safe > 0) {
            const piece = this.outsideBuf.slice(0, safe);
            this.outsideBuf = this.outsideBuf.slice(safe);
            this.atLineStart = false;
            this._emitPlain(piece);
          }
        }
        return;
      }

      if (this.inFenceChar !== null) {
        const nl = this.outsideBuf.indexOf('\n');
        if (nl >= 0) {
          const line = this.outsideBuf.slice(0, nl + 1);
          this.outsideBuf = this.outsideBuf.slice(nl + 1);
          if (this.atLineStart) {
            const trimmed = line.replace(/\r?\n$/, '').replace(/^ {0,3}/, '');
            if (
              trimmed.length >= this.inFenceLen
              && trimmed.startsWith(this.inFenceChar.repeat(this.inFenceLen))
              && new RegExp(`^\\${this.inFenceChar}+\\s*$`).test(trimmed)
            ) {
              this.inFenceChar = null;
              this.inFenceLen = 0;
            }
          }
          this.atLineStart = true;
          this._emitPlain(line);
          continue;
        }
        if (isEof || this.outsideBuf.length >= this.maxPlainLineBytes) {
          const safe = isEof ? this.outsideBuf.length : Math.max(0, this.outsideBuf.length - 16);
          if (safe > 0) {
            const piece = this.outsideBuf.slice(0, safe);
            this.outsideBuf = this.outsideBuf.slice(safe);
            this.atLineStart = false;
            this._emitPlain(piece);
          }
        }
        return;
      }

      if (this.inInlineTicks > 0) {
        const delim = '`'.repeat(this.inInlineTicks);
        let search = 0;
        let closeIdx = -1;
        while (search < this.outsideBuf.length) {
          const hit = this.outsideBuf.indexOf(delim, search);
          if (hit < 0) break;
          const beforeOk = hit === 0 || this.outsideBuf[hit - 1] !== '`';
          const afterPos = hit + delim.length;
          if (afterPos >= this.outsideBuf.length && !isEof) break;
          const afterOk = afterPos >= this.outsideBuf.length || this.outsideBuf[afterPos] !== '`';
          if (beforeOk && afterOk) {
            closeIdx = afterPos;
            break;
          }
          search = hit + 1;
        }
        if (closeIdx > 0) {
          const piece = this.outsideBuf.slice(0, closeIdx);
          this.outsideBuf = this.outsideBuf.slice(closeIdx);
          this.inInlineTicks = 0;
          this.atLineStart = piece.endsWith('\n');
          this._emitPlain(piece);
          continue;
        }
        if (isEof) {
          const rest = this.outsideBuf;
          this.outsideBuf = '';
          this.inInlineTicks = 0;
          this.atLineStart = rest.endsWith('\n');
          this._emitPlain(rest);
          return;
        }
        const hold = Math.min(this.outsideBuf.length, this.inInlineTicks + 1);
        const safe = this.outsideBuf.length - hold;
        if (safe > 0) {
          const piece = this.outsideBuf.slice(0, safe);
          this.outsideBuf = this.outsideBuf.slice(safe);
          this.atLineStart = piece.endsWith('\n');
          this._emitPlain(piece);
        }
        return;
      }

      if (this.atLineStart) {
        if (/^ {0,3}>/.test(this.outsideBuf)) {
          this.inBlockquoteLine = true;
          continue;
        }
        const mLead = this.outsideBuf.match(/^ {0,3}(`{1,}|~{1,})/);
        if (mLead) {
          const run = mLead[1];
          const ch = run[0];
          const nl = this.outsideBuf.indexOf('\n');
          if (run.length < 3 && mLead[0].length === this.outsideBuf.length && !isEof) return;
          if (run.length >= 3) {
            if (nl < 0 && !isEof && this.outsideBuf.length < this.maxPlainLineBytes) return;
            const lineWithNl = nl >= 0 ? this.outsideBuf.slice(0, nl + 1) : this.outsideBuf;
            const info = lineWithNl.slice(mLead[0].length).replace(/\r?\n$/, '');
            if (ch === '~' || !info.includes('`')) {
              this.outsideBuf = nl >= 0 ? this.outsideBuf.slice(nl + 1) : '';
              this.inFenceChar = ch;
              this.inFenceLen = run.length;
              this.atLineStart = nl >= 0;
              this._emitPlain(lineWithNl);
              continue;
            }
          }
        } else if (/^ {1,3}$/.test(this.outsideBuf) && !isEof) {
          return;
        }
      }

      const trigHit = jsFindEarliest(this.outsideBuf, JS_OPEN_TRIGGERS);
      const trigIdx = trigHit ? trigHit.index : -1;
      const tickIdx = this.outsideBuf.indexOf('`');
      const nlIdx = this.outsideBuf.indexOf('\n');

      let nextIdx = this.outsideBuf.length;
      let kind = 'none';
      if (trigIdx >= 0 && trigIdx < nextIdx) { nextIdx = trigIdx; kind = 'trigger'; }
      if (tickIdx >= 0 && tickIdx < nextIdx) { nextIdx = tickIdx; kind = 'tick'; }
      if (nlIdx >= 0 && nlIdx < nextIdx) { nextIdx = nlIdx; kind = 'nl'; }

      if (kind === 'trigger') {
        if (nextIdx > 0) {
          const before = this.outsideBuf.slice(0, nextIdx);
          this.outsideBuf = this.outsideBuf.slice(nextIdx);
          this.atLineStart = before.endsWith('\n');
          this._emitPlain(before);
        }
        const handoff = this.outsideBuf;
        this.outsideBuf = '';
        this.candidateBuf += handoff;
        this.candidatePrevChar = this.prevOutsideChar;
        this.candidateLineHasProse = this.lineHasProse;
        this.state = 'InspectCandidate';
        this._drainCandidate(isEof);
        return;
      }

      if (kind === 'tick') {
        if (nextIdx > 0) {
          const before = this.outsideBuf.slice(0, nextIdx);
          this.outsideBuf = this.outsideBuf.slice(nextIdx);
          this.atLineStart = before.endsWith('\n');
          this._emitPlain(before);
        }
        let run = 0;
        while (run < this.outsideBuf.length && this.outsideBuf[run] === '`') run++;
        if (run === this.outsideBuf.length && !isEof) return;
        const ticks = this.outsideBuf.slice(0, run);
        this.outsideBuf = this.outsideBuf.slice(run);
        this.inInlineTicks = run;
        this.atLineStart = false;
        this._emitPlain(ticks);
        continue;
      }

      if (kind === 'nl') {
        const line = this.outsideBuf.slice(0, nextIdx + 1);
        this.outsideBuf = this.outsideBuf.slice(nextIdx + 1);
        this.atLineStart = true;
        this._emitPlain(line);
        continue;
      }

      if (isEof) {
        const rest = this.outsideBuf;
        this.outsideBuf = '';
        this.atLineStart = rest.endsWith('\n');
        this._emitPlain(rest);
        return;
      }
      const hold = jsPartialOverlap(this.outsideBuf, JS_HOLD_OUTSIDE_MARKERS);
      const safe = this.outsideBuf.length - hold;
      if (safe > 0) {
        const piece = this.outsideBuf.slice(0, safe);
        this.outsideBuf = this.outsideBuf.slice(safe);
        this.atLineStart = false;
        this._emitPlain(piece);
      }
      return;
    }
  }

  _drainCandidate(isEof) {
    if (this.state !== 'InspectCandidate') return;
    const gt = this.candidateBuf.indexOf('>');
    const nl = this.candidateBuf.indexOf('\n');
    if (nl >= 0 && (gt < 0 || nl < gt)) {
      this._returnCandidateAsPlain(this.candidateBuf.length, isEof);
      return;
    }
    if (gt < 0) {
      if (Buffer.byteLength(this.candidateBuf, 'utf8') > this.maxTagBytes) {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:oversized_dsml_tag');
        return;
      }
      if (isEof) {
        if (this.candidateLineHasProse) {
          this._returnCandidateAsPlain(this.candidateBuf.length, true);
        } else {
          this._fail('INCOMPLETE_TOOL_CALL', 'INCOMPLETE_TOOL_ARGUMENT:truncated_dsml_tag');
        }
      }
      return;
    }
    if (gt + 1 > this.maxTagBytes) {
      this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:oversized_dsml_tag');
      return;
    }

    const closeQ = jsMatchingCloseQuote(this.candidatePrevChar);
    if (closeQ) {
      const afterGt = this.candidateBuf.slice(gt + 1);
      if (!afterGt && !isEof) return;
      if (afterGt.startsWith(closeQ)) {
        this._returnCandidateAsPlain(gt + 1 + closeQ.length, isEof);
        return;
      }
    }

    const tag = this.candidateBuf.slice(0, gt + 1);
    const parsed = jsStripDsmlPrefix(tag.slice(0, -1));
    if (!parsed) {
      this._returnCandidateAsPlain(gt + 1, isEof);
      return;
    }
    const [rawWord, afterWord] = jsSplitTagWord(parsed.rest);
    const word = rawWord.toLowerCase();

    if (!['function_calls', 'tool_calls', 'calls', 'invoke', 'parameter'].includes(word)) {
      if (this.candidateLineHasProse) {
        this._returnCandidateAsPlain(gt + 1, isEof);
      } else {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:unknown_dsml_tag');
      }
      return;
    }

    if (parsed.closing) {
      if (this.candidateLineHasProse) {
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      const trimmedSameLine = this.candidateBuf.slice(gt + 1).replace(/^[ \t\r]+/, '');
      if (!trimmedSameLine && !isEof) return;
      if (trimmedSameLine && !trimmedSameLine.startsWith('\n')) {
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:stray_closing_dsml_tag');
      return;
    }

    if (jsIsEnvelopeTag(word) && !afterWord.trim()) {
      if (!this.candidateLineHasProse) {
        const handoff = this.candidateBuf;
        this.candidateBuf = '';
        this.protoBuf += handoff;
        this.state = 'InEnvelope';
        this.envelopeTag = null;
        this.envelopeCallCount = 0;
        this.inBareInvoke = false;
        this._drainProtocol(isEof);
        return;
      }
      const nextNonWs = this.candidateBuf.slice(gt + 1).trimStart();
      if (!nextNonWs) {
        if (isEof) this._returnCandidateAsPlain(gt + 1, true);
        return;
      }
      if (jsStartsWithAnyTrigger(nextNonWs)) {
        const handoff = this.candidateBuf;
        this.candidateBuf = '';
        this.protoBuf += handoff;
        this.state = 'InEnvelope';
        this.envelopeTag = null;
        this.envelopeCallCount = 0;
        this.inBareInvoke = false;
        this._drainProtocol(isEof);
        return;
      }
      if (jsIsPrefixOfAnyTrigger(nextNonWs) && !isEof) return;
      this._returnCandidateAsPlain(gt + 1, isEof);
      return;
    }

    if (word === 'invoke') {
      const afterTrim = afterWord.trim();
      if (!afterTrim) {
        if (this.candidateLineHasProse) {
          this._returnCandidateAsPlain(gt + 1, isEof);
          return;
        }
        const nextNonWs = this.candidateBuf.slice(gt + 1).trimStart();
        if (!nextNonWs && !isEof) return;
        if (jsStartsWithAnyTrigger(nextNonWs)) {
          this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:missing_dsml_invoke_name');
          return;
        }
        if (jsIsPrefixOfAnyTrigger(nextNonWs) && !isEof) return;
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      if (!/^\s/.test(afterWord)) {
        if (this.candidateLineHasProse) this._returnCandidateAsPlain(gt + 1, isEof);
        else this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_invoke_tag');
        return;
      }
      const attrRes = jsParseAttrsStrict(afterWord);
      if (!attrRes.ok) {
        if (this.candidateLineHasProse) this._returnCandidateAsPlain(gt + 1, isEof);
        else this._fail('TOOL_PROTOCOL_MISMATCH', `UNSUPPORTED_TOOL_SYNTAX:${attrRes.reason}`);
        return;
      }
      let toolName = null;
      for (const [k, v] of attrRes.attrs) {
        if (k !== 'name') {
          this._fail('TOOL_PROTOCOL_MISMATCH', `UNSUPPORTED_TOOL_SYNTAX:unknown_dsml_invoke_attr:${k}`);
          return;
        }
        toolName = v;
      }
      if (toolName === null) {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:missing_dsml_invoke_name');
        return;
      }
      if (jsIsPlaceholderName(toolName)) {
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      const nextNonWs = this.candidateBuf.slice(gt + 1).trimStart();
      if (!nextNonWs) {
        if (isEof) {
          if (this.candidateLineHasProse) this._returnCandidateAsPlain(gt + 1, true);
          else this._fail('INCOMPLETE_TOOL_CALL', `INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_invoke:${toolName}`);
        }
        return;
      }
      if (jsIsPrefixOfAnyTrigger(nextNonWs) && !jsStartsWithAnyTrigger(nextNonWs) && !isEof) return;
      if (!jsStartsWithAnyTrigger(nextNonWs)) {
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      if (!this.allowBareInvoke) {
        this._fail('TOOL_PROTOCOL_MISMATCH', 'MISSING_CALLS_ENVELOPE');
        return;
      }
      const restAfterTag = this.candidateBuf.slice(gt + 1);
      this.candidateBuf = '';
      const idx = this.nextToolIndex++;
      this.activeToolIndex = idx;
      this.activeToolName = toolName;
      this.activeArgsStarted = false;
      this.seenParams.clear();
      this.inBareInvoke = true;
      this.usedBareInvoke = true;
      this.protoBuf += restAfterTag;
      this.state = 'InInvoke';
      this._events.push({type: 'tool_start', index: idx, name: toolName});
      this._drainProtocol(isEof);
      return;
    }

    if (word === 'parameter') {
      const afterTrim = afterWord.trim();
      if (!afterTrim) {
        this._returnCandidateAsPlain(gt + 1, isEof);
        return;
      }
      if (/^\s/.test(afterWord)) {
        const attrRes = jsParseAttrsStrict(afterWord);
        if (attrRes.ok) {
          const pair = attrRes.attrs.find(([k]) => k === 'name');
          const pname = pair ? pair[1] : '';
          if (jsIsPlaceholderName(pname)) {
            this._returnCandidateAsPlain(gt + 1, isEof);
            return;
          }
          this._fail('TOOL_PROTOCOL_MISMATCH', `ORPHAN_PARAMETER:${pname}`);
          return;
        }
      }
      if (this.candidateLineHasProse) this._returnCandidateAsPlain(gt + 1, isEof);
      else this._fail('TOOL_PROTOCOL_MISMATCH', 'ORPHAN_PARAMETER:malformed');
      return;
    }

    if (this.candidateLineHasProse) this._returnCandidateAsPlain(gt + 1, isEof);
    else this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_tag');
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
      this.outsideBuf += text;
      this._drainOutside(false);
    } else if (this.state === 'InspectCandidate') {
      this.candidateBuf += text;
      this._drainCandidate(false);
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
    if (this.state === 'Outside') this._drainOutside(true);
    if (this.state === 'InspectCandidate') this._drainCandidate(true);
    if (this.state !== 'Outside' && this.state !== 'InspectCandidate' && this.state !== 'Failed') {
      this._drainProtocol(true);
    }
    if (this.state === 'Failed') return this._events;

    if (!cleanStop) {
      if (this.state !== 'Outside' || this.pendingCloses.length > 0 || this.totalCallsCompleted > 0) {
        this._fail('INCOMPLETE_TOOL_CALL', `INCOMPLETE_TOOL_ARGUMENT:aborted_or_non_stop_finish:${this.state}`);
      }
      return this._events;
    }

    if (this.state === 'Outside') {
      for (const item of this.pendingCloses) {
        this._events.push({type: 'deferred_close', index: item.index, name: item.name, closing: item.closing});
      }
      this.pendingCloses.length = 0;
    } else if (this.state === 'InspectCandidate') {
      const rest = this.candidateBuf;
      this.candidateBuf = '';
      this.state = 'Outside';
      this._emitPlain(rest);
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
        this._fail('TOOL_PROTOCOL_MISMATCH', 'UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_envelope_tail');
      } else {
        this._fail('INCOMPLETE_TOOL_CALL', `INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_${this.envelopeTag || 'calls'}`);
      }
    } else if (this.state === 'InInvoke') {
      this._fail('INCOMPLETE_TOOL_CALL', `INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_invoke:${this.activeToolName || 'unknown'}`);
    } else if (this.state === 'InParamString' || this.state === 'InParamNonString') {
      this._fail('INCOMPLETE_TOOL_CALL', `INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_parameter:${this.activeParamName || 'unknown'}`);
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
            if (tail) {
              this.outsideBuf += tail;
              this._drainOutside(isEof);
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
          this.totalCallsCompleted++;
          this.protoBuf = this.protoBuf.slice(gt + 1);
          this._events.push({type: 'invoke_ready', index: idx, name, closing});
          if (this.deferredClose) {
            this.pendingCloses.push({index: idx, name, closing});
          } else {
            this._events.push({type: 'deferred_close', index: idx, name, closing});
          }
          if (this.inBareInvoke) {
            this.inBareInvoke = false;
            const tail = this.protoBuf;
            this.protoBuf = '';
            this.state = 'Outside';
            if (tail) {
              this.outsideBuf += tail;
              this._drainOutside(isEof);
            }
            return;
          }
          this.envelopeCallCount++;
          this.state = 'InEnvelope';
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
  constructor({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose, allowBareInvoke = true}) {
    this._wasm = getWasmExports();
    const flags = (allowOmittedOuterClose ? 1 : 0) | (deferredClose ? 2 : 0) | (allowBareInvoke ? 4 : 0);
    this._handle = this._wasm.tx_new(
      Math.max(1024, maxNonStringBytes >>> 0),
      Math.max(256, maxTagBytes >>> 0),
      flags,
    );
    this._disposed = false;
    this._lastUsedBareInvoke = false;
  }

  get peakBufferedBytes() {
    if (this._disposed) return this._lastPeak ?? 0;
    return this._wasm.tx_peak_buf(this._handle);
  }

  get usedBareInvoke() {
    if (this._disposed) return this._lastUsedBareInvoke;
    return typeof this._wasm.tx_used_bare_invoke === 'function'
      ? this._wasm.tx_used_bare_invoke(this._handle) === 1
      : false;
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
    this._lastUsedBareInvoke = this.usedBareInvoke;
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
  allowBareInvoke = true,
  deferredClose = true,
  mintId = null,
} = {}) {
  const effectiveEngine = engine === 'js' ? 'js' : 'rust_wasm';
  const low = effectiveEngine === 'rust_wasm'
    ? new RustWasmLowLevelTranscoder({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose, allowBareInvoke})
    : new JsLowLevelTranscoder({maxNonStringBytes, maxTagBytes, allowOmittedOuterClose, deferredClose, allowBareInvoke});

  const makeId = mintId || (() => `call_${randomUUID().replace(/-/g, '').slice(0, 24)}`);
  const callsByIndex = new Map(); // index -> { id, name, argsChunks, seenParams, closed }
  let failed = false;
  let failure = null;
  let enteredProtocol = false;
  let totalEmittedArgBytes = 0;
  let deferredClosesEmitted = 0;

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
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', 'AMBIGUOUS_TOOL_INTENT:tool_choice_none_violation');
          break;
        }
        if (parallelToolCalls === false && callsByIndex.size >= 1) {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', `AMBIGUOUS_TOOL_INTENT:parallel_tool_calls_forbidden:got_${callsByIndex.size + 1}`);
          break;
        }
        if (toolMap && !toolMap.has(ev.name)) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `UNKNOWN_TOOL:${ev.name}`);
          break;
        }
        if (toolChoice?.mode === 'named' && toolChoice.name && ev.name !== toolChoice.name) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `TOOL_SCHEMA_INVALID:tool_choice_name_mismatch:expected_${toolChoice.name}:got_${ev.name}`);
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
          recordError(out, 'TOOL_SCHEMA_INVALID', `TOOL_SCHEMA_INVALID:invalid_json_parameter:${ev.paramName}:${coerced.reason}`);
          break;
        }
        const serialized = JSON.stringify(coerced.value);
        rec.argsChunks.push(serialized);
        totalEmittedArgBytes += Buffer.byteLength(serialized, 'utf8');
        out.push({type: 'tool_args', index: ev.index, arguments: serialized});
      } else if (ev.type === 'invoke_ready') {
        const rec = callsByIndex.get(ev.index);
        if (!rec) continue;
        const candidateJson = rec.argsChunks.join('') + ev.closing;
        let parsedArgs;
        try {
          parsedArgs = JSON.parse(candidateJson);
        } catch {
          recordError(out, 'TOOL_SCHEMA_INVALID', `TOOL_SCHEMA_INVALID:invalid_assembled_json:${rec.name}`);
          break;
        }
        const check = validateToolCallLight(rec.name, parsedArgs, toolMap);
        if (!check.ok) {
          recordError(out, 'TOOL_SCHEMA_INVALID', `TOOL_SCHEMA_INVALID:${check.reason}`);
          break;
        }
      } else if (ev.type === 'deferred_close') {
        const rec = callsByIndex.get(ev.index);
        if (!rec || rec.closed) continue;
        rec.argsChunks.push(ev.closing);
        totalEmittedArgBytes += Buffer.byteLength(ev.closing, 'utf8');
        rec.closed = true;
        deferredClosesEmitted++;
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
    get usedBareInvoke() {
      return low.usedBareInvoke;
    },
    get deferredClosesEmitted() {
      return deferredClosesEmitted;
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
      if (cleanStop && callsByIndex.size === 0 && !rawEnd.some(e => e.type === 'error')) {
        if (toolChoice?.mode === 'required') {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', 'AMBIGUOUS_TOOL_INTENT:tool_choice_required_missing');
          return out;
        }
        if (toolChoice?.mode === 'named' && toolChoice.name) {
          recordError(out, 'TOOL_PROTOCOL_MISMATCH', `AMBIGUOUS_TOOL_INTENT:tool_choice_named_missing:${toolChoice.name}`);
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
