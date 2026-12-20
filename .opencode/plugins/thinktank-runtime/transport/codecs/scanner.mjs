// Unified Protocol-First / Markdown-Outside-Only incremental scanner (P2.3).
//
// Shared by BOTH live streaming (`response.mjs`) and complete parsing (`codecs/dsml.mjs`,
// `codecs/sentinel.mjs`) so single-byte, random-chunk, and full-event inputs are
// mathematically guaranteed to split plain text vs protocol regions identically.
//
// Invariants:
// - Markdown code fences (``` / ~~~) and inline backticks (`...`) are recognized ONLY
//   while OUTSIDE protocol blocks.
// - The instant an un-fenced protocol trigger appears, the scanner switches to IN_PROTOCOL
//   and hands all subsequent text verbatim to protocol parsing (NEVER running Markdown
//   splitting on Write/Edit/Shell/Subagent parameter bodies!).
// - Bounded line buffer (`maxPlainLineBytes`) ensures an endless no-newline plain-text
//   stream flushes safely without unbounded memory growth (zero cumulative output cap).

export const DEFAULT_MAX_PLAIN_LINE_BYTES = 64 * 1024; // 64 KiB flush cap for runaway no-newline lines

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

export class OutsideProtocolScanner {
  constructor({triggers, onPlainText, onProtocolChunk, maxPlainLineBytes = DEFAULT_MAX_PLAIN_LINE_BYTES}) {
    this.triggers = Array.isArray(triggers) ? triggers : [];
    this.onPlainText = onPlainText;
    this.onProtocolChunk = onProtocolChunk;
    this.maxPlainLineBytes = Math.max(1024, maxPlainLineBytes);

    this.mode = 'OUTSIDE'; // 'OUTSIDE' | 'IN_PROTOCOL'
    this._buf = '';
    this._atLineStart = true;
    this._inFenceChar = null; // '`' | '~'
    this._inFenceLen = 0;
    this._inInlineTicks = 0;
    this._holdMarkers = [...this.triggers, '```', '~~~'];
  }

  get inProtocol() {
    return this.mode === 'IN_PROTOCOL';
  }

  push(chunk) {
    if (!chunk) return;
    if (this.mode === 'IN_PROTOCOL') {
      this.onProtocolChunk(chunk);
      return;
    }
    this._buf += chunk;
    this._drain(false);
  }

  flush() {
    if (this.mode === 'IN_PROTOCOL') return;
    this._drain(true);
  }

  _drain(isEof) {
    while (this._buf.length > 0 && this.mode === 'OUTSIDE') {
      // 1. Inside Markdown fenced code block (``` or ~~~) -> plain text until matching closing fence.
      if (this._inFenceChar !== null) {
        const nl = this._buf.indexOf('\n');
        if (nl < 0) {
          if (isEof || this._buf.length >= this.maxPlainLineBytes) {
            // Bounded line flush: never hold unbounded no-newline line inside a fence.
            const safeLen = isEof ? this._buf.length : this._buf.length - 16;
            if (safeLen > 0) {
              this.onPlainText(this._buf.slice(0, safeLen));
              this._buf = this._buf.slice(safeLen);
              this._atLineStart = false;
            }
          }
          break;
        }
        const lineWithNl = this._buf.slice(0, nl + 1);
        this._buf = this._buf.slice(nl + 1);
        if (this._atLineStart) {
          const trimmed = lineWithNl.replace(/\r?\n$/, '').replace(/^ {0,3}/, '');
          if (
            trimmed.length >= this._inFenceLen
            && trimmed.startsWith(this._inFenceChar.repeat(this._inFenceLen))
            && new RegExp(`^\\${this._inFenceChar}+\\s*$`).test(trimmed)
          ) {
            this._inFenceChar = null;
            this._inFenceLen = 0;
          }
        }
        this._atLineStart = true;
        this.onPlainText(lineWithNl);
        continue;
      }

      // 2. Inside inline backtick code span (`...` or ``...``) -> plain text until closing backticks.
      if (this._inInlineTicks > 0) {
        const delim = '`'.repeat(this._inInlineTicks);
        let search = 0;
        let closeIdx = -1;
        while (search < this._buf.length) {
          const hit = this._buf.indexOf(delim, search);
          if (hit < 0) break;
          const beforeOk = hit === 0 || this._buf[hit - 1] !== '`';
          const afterPos = hit + delim.length;
          if (afterPos >= this._buf.length && !isEof) {
            // Need 1 more char to be sure next char isn't also a backtick.
            break;
          }
          const afterOk = afterPos >= this._buf.length || this._buf[afterPos] !== '`';
          if (beforeOk && afterOk) {
            closeIdx = afterPos;
            break;
          }
          search = hit + 1;
        }
        if (closeIdx > 0) {
          const piece = this._buf.slice(0, closeIdx);
          this._buf = this._buf.slice(closeIdx);
          this._inInlineTicks = 0;
          this._atLineStart = piece.endsWith('\n');
          this.onPlainText(piece);
          continue;
        }
        if (isEof) {
          this.onPlainText(this._buf);
          this._buf = '';
          this._inInlineTicks = 0;
          break;
        }
        const hold = Math.min(this._buf.length, this._inInlineTicks + 1);
        const safe = this._buf.length - hold;
        if (safe > 0) {
          const piece = this._buf.slice(0, safe);
          this._buf = this._buf.slice(safe);
          this._atLineStart = piece.endsWith('\n');
          this.onPlainText(piece);
        }
        break;
      }

      // 3. Normal prose outside fences and inline code: check line-start fence opening first.
      if (this._atLineStart) {
        const mLead = this._buf.match(/^ {0,3}(`{1,}|~{1,})/);
        if (mLead) {
          const run = mLead[1];
          const ch = run[0];
          const nl = this._buf.indexOf('\n');
          if (run.length < 3 && mLead[0].length === this._buf.length && !isEof) {
            break;
          }
          if (run.length >= 3) {
            if (nl < 0 && !isEof && this._buf.length < this.maxPlainLineBytes) {
              break;
            }
            const lineWithNl = nl >= 0 ? this._buf.slice(0, nl + 1) : this._buf;
            const info = lineWithNl.slice(mLead[0].length).replace(/\r?\n$/, '');
            if (ch === '~' || !info.includes('`')) {
              this._buf = nl >= 0 ? this._buf.slice(nl + 1) : '';
              this._inFenceChar = ch;
              this._inFenceLen = run.length;
              this._atLineStart = nl >= 0;
              this.onPlainText(lineWithNl);
              continue;
            }
          }
        } else if (/^ {1,3}$/.test(this._buf) && !isEof) {
          break;
        }
      }

      // 4. Find earliest un-fenced protocol trigger, backtick, or newline.
      const trigIdx = findEarliestTrigger(this._buf, this.triggers);
      const tickIdx = this._buf.indexOf('`');
      const nlIdx = this._buf.indexOf('\n');

      let nextIdx = this._buf.length;
      let kind = 'none';
      if (trigIdx >= 0 && trigIdx < nextIdx) { nextIdx = trigIdx; kind = 'trigger'; }
      if (tickIdx >= 0 && tickIdx < nextIdx) { nextIdx = tickIdx; kind = 'tick'; }
      if (nlIdx >= 0 && nlIdx < nextIdx) { nextIdx = nlIdx; kind = 'nl'; }

      if (kind === 'trigger') {
        if (nextIdx > 0) {
          this.onPlainText(this._buf.slice(0, nextIdx));
          this._buf = this._buf.slice(nextIdx);
        }
        this.mode = 'IN_PROTOCOL';
        const rest = this._buf;
        this._buf = '';
        this.onProtocolChunk(rest);
        break;
      }

      if (kind === 'nl') {
        const piece = this._buf.slice(0, nlIdx + 1);
        this._buf = this._buf.slice(nlIdx + 1);
        this._atLineStart = true;
        this.onPlainText(piece);
        continue;
      }

      if (kind === 'tick') {
        if (tickIdx > 0) {
          this.onPlainText(this._buf.slice(0, tickIdx));
          this._buf = this._buf.slice(tickIdx);
          this._atLineStart = false;
        }
        let endTicks = 0;
        while (endTicks < this._buf.length && this._buf[endTicks] === '`') endTicks++;
        if (endTicks === this._buf.length && !isEof) break;
        const ticks = this._buf.slice(0, endTicks);
        this._buf = this._buf.slice(endTicks);
        this._inInlineTicks = endTicks;
        this._atLineStart = false;
        this.onPlainText(ticks);
        continue;
      }

      // No trigger, newline, or backtick: flush all except potential trigger prefix holdback.
      if (isEof) {
        this.onPlainText(this._buf);
        this._buf = '';
        break;
      }
      const hold = maxPartialPrefixHold(this._buf, this._holdMarkers);
      const flushLen = this._buf.length - hold;
      if (flushLen > 0) {
        this.onPlainText(this._buf.slice(0, flushLen));
        this._buf = this._buf.slice(flushLen);
        this._atLineStart = false;
      }
      break;
    }
  }
}

export function splitOutsideAndProtocol(fullText, triggers) {
  const plainParts = [];
  const protoParts = [];
  const scanner = new OutsideProtocolScanner({
    triggers,
    onPlainText: s => plainParts.push(s),
    onProtocolChunk: s => protoParts.push(s),
  });
  scanner.push(fullText);
  scanner.flush();
  return {
    plainBefore: plainParts.join(''),
    protocolTail: protoParts.join(''),
    enteredProtocol: scanner.inProtocol,
  };
}
