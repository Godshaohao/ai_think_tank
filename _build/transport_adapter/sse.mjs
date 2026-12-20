// Strict bounded UTF-8 SSE line/event parser and chunk serializer (P2.3).
// Enforces maxEventBytes on incomplete lines/events so a runaway no-newline chunk cannot OOM.

export const DEFAULT_MAX_SSE_EVENT_BYTES = 4 * 1024 * 1024; // 4 MiB per SSE event

export class IncrementalSSEParser {
  constructor({maxEventBytes = DEFAULT_MAX_SSE_EVENT_BYTES} = {}) {
    this._decoder = new TextDecoder('utf-8', {fatal: false});
    this._lineBuf = '';
    this._dataLines = [];
    this._pendingEventBytes = 0;
    this.maxEventBytes = Math.max(4096, maxEventBytes);
    this.overflowed = false;
  }

  _consumeLine(rawLine, outEvents) {
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (line === '') {
      if (this._dataLines.length > 0) {
        outEvents.push(this._dataLines.join('\n'));
        this._dataLines = [];
        this._pendingEventBytes = 0;
      }
      return;
    }
    if (line.startsWith(':')) return;
    if (line.startsWith('data:')) {
      let val = line.slice(5);
      if (val.startsWith(' ')) val = val.slice(1);
      this._pendingEventBytes += Buffer.byteLength(val, 'utf8');
      if (this._pendingEventBytes > this.maxEventBytes) {
        this.overflowed = true;
        this._dataLines = [];
        return;
      }
      this._dataLines.push(val);
    }
  }

  push(uint8Chunk) {
    if (this.overflowed) return [];
    const text = typeof uint8Chunk === 'string'
      ? uint8Chunk
      : this._decoder.decode(uint8Chunk, {stream: true});
    const outEvents = [];
    this._lineBuf += text;
    if (Buffer.byteLength(this._lineBuf, 'utf8') + this._pendingEventBytes > this.maxEventBytes) {
      this.overflowed = true;
      this._lineBuf = '';
      this._dataLines = [];
      return [];
    }
    let nlIdx;
    while ((nlIdx = this._lineBuf.indexOf('\n')) >= 0) {
      const line = this._lineBuf.slice(0, nlIdx);
      this._lineBuf = this._lineBuf.slice(nlIdx + 1);
      this._consumeLine(line, outEvents);
      if (this.overflowed) return [];
    }
    return outEvents;
  }

  flush() {
    if (this.overflowed) return {events: [], hadUnterminatedLine: true, overflowed: true};
    const outEvents = [];
    const rest = this._decoder.decode();
    if (rest) this._lineBuf += rest;
    const hadUnterminatedLine = this._lineBuf.trim().length > 0;
    if (this._lineBuf.length > 0) {
      this._consumeLine(this._lineBuf, outEvents);
      this._lineBuf = '';
    }
    if (this._dataLines.length > 0) {
      outEvents.push(this._dataLines.join('\n'));
      this._dataLines = [];
    }
    this._pendingEventBytes = 0;
    return {events: outEvents, hadUnterminatedLine, overflowed: this.overflowed};
  }
}

export function formatSSEChunk({id, created, model, delta, finishReason = null, usage = null}) {
  const payload = {
    id,
    object: 'chat.completion.chunk',
    created,
    model,
    choices: [{index: 0, delta, finish_reason: finishReason}],
  };
  if (usage !== null && usage !== undefined) {
    payload.usage = usage;
  }
  return `data: ${JSON.stringify(payload)}\n\n`;
}

export function formatSSEUsageOnly({id, created, model, usage}) {
  return `data: ${JSON.stringify({
    id,
    object: 'chat.completion.chunk',
    created,
    model,
    choices: [],
    usage,
  })}\n\n`;
}
